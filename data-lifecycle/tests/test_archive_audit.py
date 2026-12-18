import csv
import gzip
import io
import json
import sys
import tempfile
import unittest
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from botocore.exceptions import ClientError, EndpointConnectionError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import stage4_process_puts_deletes as stage4
from archive_audit import ArchiveAuditReport, ISSUE_FIELDS, verify_archive_candidate
from generate_puts_deletes import find_no_backup_prefixes, load_inventories, write_archive_audit_candidates
from stage4_keys import archive_audit_exclusion_uri

STAMP = datetime(2026, 12, 1, tzinfo=timezone.utc)


def head(size=8, stamp=STAMP, etag='one'):
    return {'ContentLength': size, 'LastModified': stamp, 'ETag': etag}


def s3_error(code, message='test'):
    return ClientError({'Error': {'Code': code, 'Message': message}}, 'HeadObject')


class SelectCandidates(unittest.TestCase):
    def test_prefix_payloads_get_backup_coverage_without_cleanup_eligibility(self):
        from generate_puts_deletes import main as compare
        from stage4_keys import load_put_keys

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config = root / 'policy.yaml'
            config.write_text(
                'deletion:\n  s3_expire_days: 730\n  cold_storage_expire_days: 1825\n  notification_days: 60\n'
            )
            source = root / 'online.csv'
            source.write_text(
                '2023-09-22T00:21:26Z,fixture/covered/,2658\n'
                '2023-09-22T00:21:26Z,fixture/missing/,2658\n'
                '2023-09-22T00:21:26Z,fixture/placeholder/,0\n'
            )
            archive = root / 'glacier.csv'
            archive.write_text(
                'archive,fixture/covered/,2658,2026-02-20T09:42:58Z,DEEP_ARCHIVE\n'
                'archive,fixture/archive-only/,300,2012-01-01T00:00:00Z,DEEP_ARCHIVE\n'
            )
            puts, candidates = root / 'puts.txt', root / 'candidates.csv'
            summary = root / 'comparison-summary.json'
            deletes, cleanup = root / 'deletes.txt', root / 'cleanup-window.csv'
            compare(
                config, source, archive, puts, deletes, root / 'badkeys.tsv',
                root / 'notifications.csv', cleanup, root / 'cleanup-summary.csv',
                root / 'cleanup-slack.txt', comparison_summary_output=summary,
                progress_interval_seconds=0, archive_audit_candidates=candidates,
            )
            self.assertEqual(load_put_keys(puts), ['fixture/missing/'])
            with candidates.open(newline='') as stream:
                self.assertEqual(list(csv.DictReader(stream)), [
                    {'bucket_key': 'fixture/covered/', 'source_key_issue': ''},
                ])
            self.assertEqual(deletes.read_text(), '')
            with cleanup.open(newline='') as stream:
                self.assertEqual(list(csv.DictReader(stream)), [])
            counts = json.loads(summary.read_text())
            self.assertEqual(counts['eligible_local_distinct_objects'], 2)
            self.assertEqual(counts['glacier_distinct_objects'], 2)
            self.assertEqual(counts['pending_data_put_distinct_objects'], 1)

    def test_ambiguous_source_spellings_are_reported_without_queuing_copies(self):
        from generate_puts_deletes import main as compare

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config = root / 'policy.yaml'
            config.write_text(
                'deletion:\n  s3_expire_days: 730\n  cold_storage_expire_days: 1825\n  notification_days: 60\n'
            )
            source = root / 'online.csv'
            source.write_text(
                '2026-12-01T00:00:00Z,fixture/raw/s3:/sample.nwb,42\n'
                '2026-12-01T00:00:00Z,fixture/raw/s3://sample.nwb,64\n'
                '2026-12-01T00:00:00Z,fixture/raw/file-with-trailing-space ,42\n'
                '2026-12-01T00:00:00Z,fixture/raw/new.nwb,42\n'
            )
            archive = root / 'glacier.csv'
            archive.write_text('archive,fixture/elsewhere,8,2026-12-02T00:00:00Z,DEEP_ARCHIVE\n')
            puts, candidates = root / 'puts.txt', root / 'candidates.csv'
            compare(
                config, source, archive, puts, root / 'deletes.txt', root / 'badkeys.tsv',
                root / 'notifications.csv', root / 'cleanup-window.csv', root / 'cleanup-summary.csv',
                root / 'cleanup-slack.txt', progress_interval_seconds=0, archive_audit_candidates=candidates,
            )
            self.assertEqual(puts.read_text().splitlines(), ['fixture/raw/new.nwb'])
            issues, summary = root / 'issues.csv', root / 'summary.json'
            unexpected_head = self.fail
            with ArchiveAuditReport(issues, summary) as audit:
                audit.verify_candidates(
                    candidates, {'fixture/raw/new.nwb'}, unexpected_head, unexpected_head,
                    workers=2, pending_limit=2,
                )
            with issues.open(newline='') as stream:
                findings = {row['bucket_key']: row['reason'] for row in csv.DictReader(stream)}
            self.assertEqual(findings, {
                'fixture/raw/s3://sample.nwb': 'source_key_ambiguous',
                'fixture/raw/file-with-trailing-space': 'source_key_unverifiable',
            })
            self.assertEqual(json.loads(summary.read_text())['status'], 'failed')

    def test_unsafe_raw_spellings_are_reported_even_with_matching_archive_and_enrollment(self):
        from generate_puts_deletes import main as compare
        from source_generation_plan import file_sha256, load_generation_plan
        from source_inventory_snapshot import IDENTITY_COLUMNS

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config = root / 'policy.yaml'
            config.write_text(
                'backup:\n  include_paths: ["s3://fixture/"]\n'
                'deletion:\n  s3_expire_days: 730\n  cold_storage_expire_days: 1825\n  notification_days: 60\n'
            )
            raw_keys = sorted((
                'fixture/raw/in\rternal.nwb', 'fixture/raw/unarch\rived.nwb',
                'fixture/raw/colli\rsion.nwb', 'fixture/raw/collision.nwb',
                'fixture/raw/line\nbreak.nwb', 'fixture/raw/new.nwb',
                'fixture/raw/．/dot.nwb', 'fixture/raw/s3:/valid.nwb',
                'fixture/skip/NOBACKUP', 'fixture/skip/unsafe\rname.nwb',
                'fixture/ignored/unsafe\rname.nwb',
            ))
            source = root / 'online.csv'
            identities = root / 'source-identities.csv.gz'
            rows = [(STAMP.isoformat(), key, 0 if key.endswith('/NOBACKUP') else 42) for key in raw_keys]
            with source.open('w', encoding='utf-8', newline='') as stream:
                csv.writer(stream).writerows(rows)
            with gzip.open(identities, 'wt', encoding='utf-8', newline='') as stream:
                writer = csv.writer(stream)
                writer.writerow(IDENTITY_COLUMNS)
                writer.writerows((*row, '"etag"') for row in rows)
            archive = root / 'glacier.csv'
            archive.write_text(
                f'archive,fixture/raw/internal.nwb,42,{STAMP.isoformat()},DEEP_ARCHIVE\n'
                f'archive,fixture/raw/./dot.nwb,42,{STAMP.isoformat()},DEEP_ARCHIVE\n'
                f'archive,fixture/raw/s3://valid.nwb,42,{STAMP.isoformat()},DEEP_ARCHIVE\n'
            )
            expected = {
                'fixture/raw/internal.nwb': 'source_key_unverifiable',
                'fixture/raw/unarchived.nwb': 'source_key_unverifiable',
                'fixture/raw/collision.nwb': 'source_key_ambiguous',
                'fixture/raw/line\nbreak.nwb': 'source_key_unverifiable',
            }
            for enrolled in (False, True):
                with self.subTest(enrolled=enrolled):
                    puts, candidates = root / 'puts.txt', root / 'candidates.csv'
                    generation = {} if not enrolled else {
                        'source_identities': identities, 'generation_baseline': identities,
                        'generation_baseline_sha256': file_sha256(identities),
                        'generation_plan': root / 'generation-plan.csv',
                    }
                    compare(
                        config, source, archive, puts, root / 'deletes.txt', root / 'badkeys.tsv',
                        root / 'notifications.csv', root / 'cleanup-window.csv', root / 'cleanup-summary.csv',
                        root / 'cleanup-slack.txt', comparison_summary_output=root / 'comparison-summary.json',
                        progress_interval_seconds=0, archive_audit_candidates=candidates,
                        archive_audit_exclude=('s3://fixture/ignored/',), **generation,
                    )
                    self.assertEqual(puts.read_text().splitlines(), ['fixture/raw/new.nwb'])
                    with candidates.open(newline='') as stream:
                        self.assertEqual(
                            {row['bucket_key']: row['source_key_issue'] for row in csv.DictReader(stream)},
                            expected,
                        )
                    if enrolled:
                        self.assertEqual(load_generation_plan(root / 'generation-plan.csv'), {})
                    issues = root / 'issues.csv'
                    summary = root / 'summary.json'
                    with ArchiveAuditReport(issues, summary) as audit:
                        audit.verify_candidates(candidates, {'fixture/raw/new.nwb'}, self.fail, self.fail,
                                                workers=2, pending_limit=2)
                    with issues.open(newline='') as stream:
                        self.assertEqual({row['bucket_key']: row['reason'] for row in csv.DictReader(stream)},
                                         expected)
                    self.assertEqual(json.loads(summary.read_text())['status'], 'failed')

            # The legacy comparison without an archive audit still uses its
            # established normalized PUT list; the new findings are audit-only.
            compare(
                config, source, archive, puts, root / 'deletes.txt', root / 'badkeys.tsv',
                root / 'notifications.csv', root / 'cleanup-window.csv', root / 'cleanup-summary.csv',
                root / 'cleanup-slack.txt', progress_interval_seconds=0,
            )
            self.assertIn('fixture/raw/unarchived.nwb', puts.read_text().splitlines())

    def test_raw_shared_key_candidates_include_equal_size_old_archives(self):
        source = io.StringIO(
            '2026-12-01T00:00:02Z,bucket/ephys/a/metadata.json,8\n'
            '2026-12-01T00:00:01Z,bucket/ephys/a/_uploader/history.json,10\n'
            '2026-12-01T00:00:00Z,bucket/ephys/a/raw.h5,90\n'
            '2026-12-01T00:00:01.123Z,bucket/ephys/a/subsecond,8\n'
            '2026-12-01T00:00:01Z,bucket/ephys/a/．/key%name,8\n'
            '2026-12-01T00:00:03Z,bucket/ephys/a/DATA_LIFECYCLE_RETENTION,0\n'
            '2026-12-01T00:00:00Z,bucket/ephys/b/raw.h5,10\n'
            '2026-12-01T00:00:00Z,bucket/ephys/b/NOBACKUP,0\n'
            '2026-12-01T00:00:00Z,bucket/ephys/c/not-archived,9\n'
            '2026-12-01T00:00:00Z,bucket/ephys/c/bad\x01key,9\n'
        )
        glacier = io.StringIO(
            'archive,bucket/ephys/a/metadata.json,8,2026-12-01T00:00:01Z,STANDARD\n'
            'archive,bucket/ephys/a/_uploader/history.json,9,2026-12-01T00:00:02Z,DEEP_ARCHIVE\n'
            'archive,bucket/ephys/a/raw.h5,90,2026-12-01T00:00:01Z,DEEP_ARCHIVE\n'
            'archive,bucket/ephys/a/subsecond,8,2026-12-01T00:00:01Z,STANDARD\n'
            'archive,bucket/ephys/a/./key%25name,6,2026-12-01T00:00:03Z,STANDARD\n'
            'archive,bucket/ephys/a/DATA_LIFECYCLE_RETENTION,0,2026-12-01T00:00:00Z,STANDARD\n'
            'archive,bucket/ephys/b/raw.h5,9,2026-12-01T00:00:01Z,STANDARD\n'
            'archive,bucket/archive-only/bad%01key,9,2026-12-01T00:00:00Z,STANDARD\n'
        )
        bad_source_keys = []
        local, archive, _ = load_inventories(source, glacier, audit_bad_source_keys=bad_source_keys)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'candidates.csv'
            write_archive_audit_candidates(path, local, archive, find_no_backup_prefixes(local), bad_source_keys)
            with path.open(newline='') as handle:
                keys = [row['bucket_key'] for row in csv.DictReader(handle)]
        self.assertEqual(keys, [
            'bucket/ephys/a/metadata.json', 'bucket/ephys/a/_uploader/history.json',
            'bucket/ephys/a/./key%name', 'bucket/ephys/c/bad\x01key',
        ])

    def test_generated_state_exclusions_leave_other_objects_in_the_audit(self):
        keys = [
            'bucket/services/lifecycle/inventory/current.csv',
            'bucket/services/lifecycle/inventory-copy/current.csv',
            'bucket/services/lifecycle/latest-backup-state.json',
            'bucket/services/lifecycle/latest-backup-state.json.old',
            'bucket/services/lifecycle/runs/real-run/latest-backup-state.json',
        ]
        source = io.StringIO(''.join(f'2026-12-01T00:00:01Z,{key},8\n' for key in keys))
        glacier = io.StringIO(''.join(f'archive,{key},7,2026-12-01T00:00:02Z,STANDARD\n' for key in keys))
        local, archive, _ = load_inventories(source, glacier)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'candidates.csv'
            write_archive_audit_candidates(path, local, archive, [], [], excluded_uris=[
                's3://bucket/services/lifecycle/inventory/',
                's3://bucket/services/lifecycle/latest-backup-state.json',
            ])
            with path.open(newline='') as handle:
                self.assertEqual([row['bucket_key'] for row in csv.DictReader(handle)], [keys[1], *keys[3:]])

    def test_rejects_noncanonical_exclusion_paths(self):
        for uri in ('bucket/prefix/', 's3://bucket', 's3:///key', 's3://bucket/prefix/．/key'):
            with self.subTest(uri=uri), self.assertRaises(ValueError):
                archive_audit_exclusion_uri(uri)



class VerifyArchive(unittest.TestCase):
    def test_classifies_live_results_and_never_uses_cross_provider_etag(self):
        cases = [
            (head(etag='different'), None),
            (head(stamp=STAMP - timedelta(seconds=1)), 'archive_older'),
            (head(size=9), 'size_mismatch'),
            (s3_error('403'), 'archive_unreadable'),
            (s3_error('404'), 'archive_missing'),
            (EndpointConnectionError(endpoint_url='https://unreachable.invalid'), 'archive_unreadable'),
            ({'ContentLength': 8}, 'archive_unreadable'),
        ]
        for archive, expected in cases:
            def get_archive(_):
                if isinstance(archive, Exception):
                    raise archive
                return archive

            with self.subTest(expected=expected):
                result = verify_archive_candidate('bucket/data', lambda _: head(), get_archive)
                self.assertEqual(result['reason'], expected)

    def test_rechecks_source_before_reporting_a_live_mismatch(self):
        source = iter([head(), head(etag='new')])
        result = verify_archive_candidate('bucket/data', lambda _: next(source), lambda _: head(size=1))
        self.assertEqual(result['reason'], 'source_changed')


class RunWorker(unittest.TestCase):
    def test_clean_report_has_headers_and_zero_issues(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            candidates = root / 'candidates.csv'
            issues = root / 'issues.csv'
            summary = root / 'summary.json'
            candidates.write_text('bucket_key\nbucket/verified\n')
            with ArchiveAuditReport(issues, summary) as report:
                report.verify_candidates(
                    candidates, set(), lambda _: head(), lambda _: head(etag='remote'),
                    workers=1, pending_limit=1,
                )
            self.assertEqual(issues.read_text(), ','.join(ISSUE_FIELDS) + '\n')
            result = json.loads(summary.read_text())
            self.assertEqual(result['status'], 'passed')
            self.assertEqual(result['issue_count'], 0)
            self.assertEqual(result['checks_without_issues'], 1)

    def test_publishes_issue_count_and_keeps_existing_activity_and_exit(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            candidates = root / 'candidates.csv'
            issues = root / 'issues.csv'
            summary = root / 'summary.json'
            (root / 'puts.txt').write_text('bucket/lagged\nbucket/upload\nbucket/changing\nbucket/failed\nbucket/forbidden\n')
            candidates.write_text('bucket_key\nbucket/mismatch\nbucket/mismatch\nbucket/disappeared\nbucket/lagged\n')
            argv = [
                'stage4', '--workers', '1', '--retries', '0', '--progress-interval-seconds', '0',
                '--archive-audit-candidates', str(candidates),
                '--archive-audit-issues', str(issues), '--archive-audit-summary', str(summary),
            ]
            archive = {'bucket/lagged': head(etag='remote'), 'bucket/mismatch': head(size=10)}
            source = {'bucket/changing': head()}
            writes = Counter()

            def archive_head(_bucket, key, s3_client=None):
                if key == 'bucket/forbidden':
                    raise s3_error('403', 'Denied while reading incident 404')
                if key not in archive:
                    raise s3_error('404')
                return archive[key]

            def source_head(key, _client=None):
                if key == 'bucket/disappeared':
                    raise s3_error('404')
                return source.get(key, head())

            def stream(source_url, destination_url, **kwargs):
                key = destination_url.removeprefix('s3://archive/')
                writes[key] += 1
                if key == 'bucket/failed':
                    raise EndpointConnectionError(endpoint_url='https://unreachable.invalid')
                if key == 'bucket/changing':
                    source[key] = head(etag='new')
                    # Exercise the actual callback in the transfer primitive, before closing the writer.
                    kwargs.update(
                        source_opener=lambda *_: io.BytesIO(b'abcdefgh'),
                        destination_opener=lambda *_, **_kw: io.BytesIO(),
                    )
                    return actual_stream(source_url, destination_url, **kwargs)
                archive[key] = head()
                return 8

            actual_stream = stage4.stream_upload
            with (
                patch.object(sys, 'argv', argv),
                patch.dict('os.environ', {'STAGE4_AWS_REGION': 'us-west-2'}),
                patch.object(stage4, 'LOCAL_SCRATCH_DIR', temp),
                patch.object(stage4, 'GLACIER_BUCKET', 'archive'),
                patch.object(stage4, 'head_object_exists', side_effect=archive_head),
                patch.object(stage4, 'audit_head_source', side_effect=source_head),
                patch.object(stage4, 'get_s3_client', return_value=object()),
                patch.object(stage4, 'stream_upload', side_effect=stream),
                self.assertRaises(SystemExit) as exit_status,
            ):
                stage4.main()

            self.assertEqual(exit_status.exception.code, 0)
            self.assertEqual(writes, {'bucket/upload': 1, 'bucket/changing': 1, 'bucket/failed': 1})
            with issues.open(newline='') as handle:
                rows = {row['bucket_key']: row['reason'] for row in csv.DictReader(handle)}
            self.assertEqual(rows, {
                'bucket/changing': 'source_changed', 'bucket/failed': 'upload_failed',
                'bucket/forbidden': 'archive_unreadable', 'bucket/mismatch': 'size_mismatch',
                'bucket/disappeared': 'source_missing',
            })
            result = json.loads(summary.read_text())
            self.assertEqual(result['status'], 'failed')
            self.assertEqual(result['issue_count'], len(rows))
            self.assertEqual(result['candidate_objects_checked'], 2)
            self.assertEqual(result['put_objects_checked'], 5)
            with (root / 'activity.log').open(newline='') as handle:
                self.assertEqual(
                    {row['BucketKey']: row['Result'] for row in csv.DictReader(handle)},
                    {'bucket/upload': 'uploaded', 'bucket/lagged': 'already_present_skipped'},
                )

    def test_excluded_state_still_runs_ordinary_puts_and_reports_transfer_failures(self):
        prefix = 'bucket/services/lifecycle/'
        exact = prefix + 'latest-backup-state.json'
        seen = prefix + 'inventory/existing.csv'
        fresh = prefix + 'inventory/new.csv'
        failed = prefix + 'inventory/failed.csv'
        lookalike = exact + '.old'
        run_artifact = prefix + 'runs/real-run/backup-verification.json'
        source_heads = Counter()
        writes = Counter()
        archive = {seen: head(size=2), lookalike: head(size=2), run_artifact: head(size=2)}

        def source_head(key, _client=None):
            source_heads[key] += 1
            return head()

        def archive_head(_bucket, key, s3_client=None):
            if key not in archive:
                raise s3_error('404')
            return archive[key]

        def stream(_source_url, destination_url, **_kwargs):
            key = destination_url.removeprefix('s3://archive/')
            writes[key] += 1
            if key == failed:
                raise EndpointConnectionError(endpoint_url='https://unreachable.invalid')
            return 8

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            candidates = root / 'candidates.csv'
            issues = root / 'issues.csv'
            summary = root / 'summary.json'
            (root / 'puts.txt').write_text('\n'.join([seen, fresh, failed]) + '\n')
            candidates.write_text('\n'.join(['bucket_key', exact, lookalike, run_artifact]) + '\n')
            exclusions = [f's3://{prefix}inventory/', f's3://{exact}']
            argv = [
                'stage4', '--workers', '1', '--retries', '0', '--progress-interval-seconds', '0',
                '--archive-audit-candidates', str(candidates),
                '--archive-audit-issues', str(issues), '--archive-audit-summary', str(summary),
                '--archive-audit-exclude', exclusions[0], '--archive-audit-exclude', exclusions[1],
            ]
            with (
                patch.object(sys, 'argv', argv),
                patch.dict('os.environ', {'STAGE4_AWS_REGION': 'us-west-2'}),
                patch.object(stage4, 'LOCAL_SCRATCH_DIR', temp),
                patch.object(stage4, 'GLACIER_BUCKET', 'archive'),
                patch.object(stage4, 'head_object_exists', side_effect=archive_head),
                patch.object(stage4, 'audit_head_source', side_effect=source_head),
                patch.object(stage4, 'get_s3_client', return_value=object()),
                patch.object(stage4, 'stream_upload', side_effect=stream),
                self.assertRaises(SystemExit) as exit_status,
            ):
                stage4.main()

            self.assertEqual(exit_status.exception.code, 0)
            self.assertEqual(dict(writes), {fresh: 1, failed: 1})
            self.assertEqual(set(source_heads), {lookalike, run_artifact, fresh, failed})
            with issues.open(newline='') as handle:
                self.assertEqual(
                    {row['bucket_key']: row['reason'] for row in csv.DictReader(handle)},
                    {lookalike: 'size_mismatch', run_artifact: 'size_mismatch', failed: 'upload_failed'},
                )
            result = json.loads(summary.read_text())
            self.assertEqual(result['excluded_generated_state_uris'], exclusions)
            self.assertEqual(result['excluded_put_failure_count'], 1)
            self.assertEqual(result['candidate_objects_checked'], 2)
            self.assertEqual(result['put_objects_checked'], 0)
            self.assertEqual(result['issue_count'], 3)
            with (root / 'activity.log').open(newline='') as handle:
                self.assertEqual(
                    {row['BucketKey']: row['Result'] for row in csv.DictReader(handle)},
                    {fresh: 'uploaded', seen: 'already_present_skipped'},
                )

    def test_failed_retention_marker_causes_audit_failure(self):
        key = 'bucket/ephys/dataset/DATA_LIFECYCLE_RETENTION'
        failed = {
            'status': 'failed', 'error': OSError('marker write failed'), 'bytes_copied': 0,
            'destination_key': key, 'resolved_source_key': key,
        }
        with tempfile.TemporaryDirectory() as temp:
            issues = Path(temp) / 'issues.csv'
            summary = Path(temp) / 'summary.json'
            with (
                ArchiveAuditReport(issues, summary) as audit,
                patch.object(stage4, 'copy_file', return_value=failed),
            ):
                stage4.process_files([key], 'archive', 1, 1, 0, 1, 1, 0, 0, None, audit)
            with issues.open(newline='') as handle:
                rows = [(row['bucket_key'], row['reason']) for row in csv.DictReader(handle)]
            self.assertEqual(rows, [(key, 'upload_failed')])
            outcome = json.loads(summary.read_text())
            self.assertEqual(outcome['status'], 'failed')
            self.assertEqual(outcome['control_put_failure_count'], 1)
            self.assertEqual(outcome['put_objects_checked'], 0)
            self.assertEqual(outcome['checks_without_issues'], 0)


if __name__ == '__main__':
    unittest.main()
