import csv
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

STAMP = datetime(2026, 12, 1, tzinfo=timezone.utc)


def head(size=8, stamp=STAMP, etag='one'):
    return {'ContentLength': size, 'LastModified': stamp, 'ETag': etag}


def s3_error(code, message='test'):
    return ClientError({'Error': {'Code': code, 'Message': message}}, 'HeadObject')


class SelectCandidates(unittest.TestCase):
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
                archive[key] = head()
                if key == 'bucket/changing':
                    source[key] = head(etag='new')
                return 8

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
                    {'bucket/changing': 'uploaded', 'bucket/upload': 'uploaded', 'bucket/lagged': 'already_present_skipped'},
                )


if __name__ == '__main__':
    unittest.main()
