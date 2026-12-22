from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import csv
import gzip
import json
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import sys
import tempfile
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from botocore.exceptions import ReadTimeoutError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from archive_audit import ArchiveAuditReport
from archive_generations import (
    PART_SIZE, PREFIX, VerificationError, catalog_location, generation_plan_digest, read_recovery_catalog,
)
from source_generation_plan import GENERATION_PLAN_FIELDS, SourceIdentity, file_sha256
from stage4_generation_protection import COVERAGE_FIELDS, GenerationProtection, check_source_projection, validate_generation_plan
from stage4_keys import ArchiveAuditExclusions
from stage4_process_puts_deletes import ActivityLogger, ProgressStats, process_files, retry_generation_io
from tests.test_archive_generation_coverage import ListedCatalog
from tests.test_archive_generations import (
    A, B, BUCKET, HOT_BUCKET, MULTIPART, SOURCE, STAMP, Archive, Online, failure, full_checksum,
)


class GenerationArchive(ListedCatalog):
    def __init__(self):
        super().__init__(BUCKET, PREFIX)

    def guard_destination(self, request):
        if request['Bucket'] == BUCKET and request['Key'] == SOURCE:
            return
        return super().guard_destination(request)

    def head_object(self, **request):
        return {**super().head_object(**request), 'LastModified': STAMP}


class SourceWithCatalog(Online):
    def __init__(self, data):
        super().__init__(data)
        self.catalog = ListedCatalog()
        self.sources = {SOURCE: self}

    def fixture_source(self, request):
        bucket_key = f"{request['Bucket']}/{request['Key']}"
        if bucket_key not in self.sources:
            raise failure(404, 'HeadObject')
        source = self.sources[bucket_key]
        bucket, key = SOURCE.split('/', 1)
        return source, {**request, 'Bucket': bucket, 'Key': key}

    def head_object(self, **request):
        if request['Bucket'] == HOT_BUCKET:
            return self.catalog.head_object(**request)
        source, request = self.fixture_source(request)
        return Online.head_object(source, **request)

    def get_object(self, **request):
        if request['Bucket'] == HOT_BUCKET:
            return self.catalog.get_object(**request)
        source, request = self.fixture_source(request)
        return Online.get_object(source, **request)

    def put_object(self, **request):
        return self.catalog.put_object(**request)

    def list_objects_v2(self, **request):
        self.assert_catalog_bucket(request['Bucket'])
        return self.catalog.list_objects_v2(**request)

    @staticmethod
    def assert_catalog_bucket(bucket):
        if bucket != HOT_BUCKET:
            raise AssertionError('Expected only the live catalog bucket during receipt discovery')


def object_writes(archive):
    return [key for key in archive.writes if key == SOURCE or key.startswith(f'{PREFIX}/objects/')]


class GenerationProtectionTest(unittest.TestCase):
    def setUp(self):
        self.source = SourceWithCatalog(b'first bytes')
        self.archive = GenerationArchive()

    def worker(self, run_id=A, **options):
        return GenerationProtection(self.source, self.archive, archive_bucket=BUCKET, catalog_bucket=HOT_BUCKET,
                                    run_id=run_id, wanted=set(self.source.sources), **options)

    def plan(self, change, *keys):
        result = {}
        for key in keys or (SOURCE,):
            item = self.source.sources[key].generation()
            result[key] = change, SourceIdentity(key, item.last_modified, item.size, item.etag)
        return result

    def protect(self, worker, plan, puts, workers=1, *, eligible_count=8, max_upload_fraction=1):
        return worker.protect(plan, puts, workers, eligible_count=eligible_count,
                              max_upload_fraction=max_upload_fraction)

    def coverage(self, worker):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'coverage.csv'
            manifest = worker.write_coverage(path)
            with path.open(encoding='utf-8', newline='') as stream:
                reader = csv.DictReader(stream)
                rows = list(reader)
                self.assertEqual(tuple(reader.fieldnames), COVERAGE_FIELDS)
            self.assertEqual(manifest, {'rows': len(rows), 'sha256': file_sha256(path)})
        return rows

    def assert_no_receipts(self):
        for client in (self.source.catalog, self.archive):
            self.assertFalse(any('/receipts/' in key for key in client.objects))

    def test_first_key_uses_create_only_canonical_then_retries_from_verified_proof(self):
        plan = self.plan('new')
        result = self.protect(self.worker(), plan, {SOURCE}, workers=1)
        self.assertIsNone(result[SOURCE]['reason'])
        self.assertEqual(object_writes(self.archive), [SOURCE])
        self.assertEqual(self.archive.objects[SOURCE][0], self.source.data)
        self.assertEqual(self.archive.objects[SOURCE][1]['ChecksumSHA256'], full_checksum(self.source.data))

        gets = self.source.gets
        writes = list(self.archive.writes)
        self.archive.head_object = Mock(wraps=self.archive.head_object)
        result = self.protect(self.worker(B), plan, {SOURCE}, workers=1)
        self.assertIsNone(result[SOURCE]['reason'])
        self.assertEqual(result[SOURCE]['archive_size'], len(self.source.data))
        self.assertEqual(self.archive.writes, writes)
        self.assertEqual(self.source.gets, gets)
        self.archive.head_object.assert_any_call(Bucket=BUCKET, Key=SOURCE, ChecksumMode='ENABLED')

    def test_same_size_replacement_gets_new_key_and_keeps_canonical_bytes(self):
        original = self.source.data
        self.assertIsNone(self.protect(self.worker(), self.plan('new'), {SOURCE}, 1)[SOURCE]['reason'])
        old_generation = self.source.generation()
        self.source.replace(b'later bytes')
        new_generation = self.source.generation()
        self.assertEqual(new_generation.size, old_generation.size)
        self.assertEqual(new_generation.last_modified, old_generation.last_modified)
        self.assertNotEqual(new_generation.etag, old_generation.etag)
        result = self.protect(self.worker(B), self.plan('changed'), {SOURCE}, 1)
        self.assertIsNone(result[SOURCE]['reason'])
        self.assertEqual(object_writes(self.archive), [SOURCE, new_generation.archive_key])
        self.assertEqual(self.archive.objects[SOURCE][0], original)
        self.assertEqual(self.archive.objects[new_generation.archive_key][0], self.source.data)

    def test_new_plan_with_legacy_canonical_object_does_not_overwrite_it(self):
        self.archive.store(SOURCE, b'legacy object')
        result = self.protect(self.worker(), self.plan('new'), {SOURCE}, 1)
        self.assertIsNone(result[SOURCE]['reason'])
        self.assertEqual(self.archive.objects[SOURCE][0], b'legacy object')
        self.assertEqual(object_writes(self.archive), [self.source.generation().archive_key])

    def test_same_size_change_after_inventory_refuses_unreviewed_generation(self):
        plan = self.plan('new')
        self.source.replace(b'later bytes')
        result = self.protect(self.worker(), plan, {SOURCE}, 1)
        self.assertEqual(result[SOURCE]['reason'], 'source_changed')
        self.assertEqual(self.source.gets, 0)
        self.assertEqual(self.archive.writes, [])

    def test_same_size_change_during_conditional_read_leaves_no_receipt(self):
        self.source.after_get = lambda: self.source.replace(b'later bytes')
        result = self.protect(self.worker(), self.plan('new'), {SOURCE}, 1)
        self.assertIsNotNone(result[SOURCE]['reason'])
        self.assertEqual(self.archive.writes, [])
        self.assert_no_receipts()

    def three_sources(self):
        first, last = 'fixture/a', 'fixture/z'
        self.source.sources.update({first: Online(b'first'), last: Online(MULTIPART)})
        keys = (first, SOURCE, last)
        plan = self.plan('repair', *keys)
        plan.update(self.plan('new', SOURCE))
        return keys, plan

    def test_source_change_at_any_position_seals_only_exact_successful_subset(self):
        for position in range(3):
            with self.subTest(position=position):
                self.setUp()
                keys, plan = self.three_sources()
                bad = keys[position]
                changing = self.source.sources[bad]
                changing.after_get = lambda: changing.replace(b'replacement')
                stats = ProgressStats(total_files=3)
                worker = self.worker(stats=stats)
                outcomes = self.protect(worker, plan, {SOURCE})
                self.assertEqual(set(outcomes), set(keys))
                self.assertEqual(outcomes[bad]['reason'], 'source_changed')
                self.assertEqual(stats.snapshot()['failure_count'], 1)
                self.assertEqual(stats.snapshot()['completed'], 3)
                good = set(keys) - {bad}
                self.assertTrue(all(outcomes[k]['reason'] is None for k in good))
                self.assertEqual([self.source.sources[k].gets for k in keys], [1, 1, 1])
                self.assertEqual(len(object_writes(self.archive)), 2)
                self.assertFalse(self.archive.uploads)
                rows = self.coverage(worker)
                self.assertEqual({r['bucket_key'] for r in rows}, good)
                batch_id, = {r['batch_id'] for r in rows}
                receipt, = {r['receipt_sha256'] for r in rows}
                entries = read_recovery_catalog(
                    self.archive, self.source, archive_bucket=BUCKET, catalog_bucket=HOT_BUCKET,
                    batch_id=batch_id, receipt_sha256=receipt,
                )
                self.assertEqual(set(entries), good)
                ids = {k: generation.identity for k, (generation, _) in entries.items()}
                canonical = good & {SOURCE}
                catalog = json.loads(self.source.catalog.objects[catalog_location(HOT_BUCKET, batch_id)['Key']][0])
                self.assertEqual(catalog.get('canonical_source_keys', []), sorted(canonical))
                self.assertEqual(catalog['plan_sha256'], generation_plan_digest(PART_SIZE, ids, canonical))
                for k, (generation, entry) in entries.items():
                    self.assertTrue(plan[k][1].matches_generation(generation))
                    self.assertEqual(entry['archive_key'], k if k in canonical else generation.archive_key)
                    self.assertEqual(entry['full_sha256'], sha256(self.source.sources[k].data).hexdigest())
                # A fresh reader checks both receipt stores. A retry must skip these exact copies.
                retry = self.worker(B)
                self.assertEqual(set(retry.proofs), good)
                self.protect(retry, plan, {SOURCE})
                self.assertEqual([self.source.sources[k].gets for k in keys], [1, 1, 1])
                self.assertEqual(len(object_writes(self.archive)), 2)

    def test_mixed_attempt_fails_audit_and_retry_only_captures_unsealed_member(self):
        keys, plan = self.three_sources()
        first, middle, last = keys
        self.source.sources[first].truncate = True
        worker = self.worker()
        outcomes = self.protect(worker, plan, {middle})
        with tempfile.TemporaryDirectory() as temp:
            issues, summary = Path(temp) / 'issues.csv', Path(temp) / 'summary.json'
            activity = Path(temp) / 'activity.csv'
            with (ArchiveAuditReport(issues, summary) as audit,
                  closing(ActivityLogger(activity, STAMP.isoformat())) as logger):
                process_files(keys, BUCKET, 2, 2, 0, 1, 1, 0, 0, logger, audit, generation_check=outcomes.get)
            with activity.open(newline='') as handle:
                self.assertEqual({row['BucketKey'] for row in csv.DictReader(handle)}, {middle, last})
            report = json.loads(summary.read_text())
            self.assertEqual(report['status'], 'failed')
            self.assertEqual(report['issues_by_reason'], {'upload_failed': 1})
            self.assertEqual(report['checks_without_issues'], 2)
            with issues.open(newline='') as handle:
                self.assertEqual([r['bucket_key'] for r in csv.DictReader(handle)], [first])

        original = self.coverage(worker)
        self.assertEqual({r['bucket_key'] for r in original}, {middle, last})
        self.source.sources[first].truncate = False
        retry = self.worker()
        self.assertTrue(all(r['reason'] is None for r in self.protect(retry, plan, {middle}).values()))
        self.assertEqual([self.source.sources[k].gets for k in keys], [2, 1, 1])
        self.assertEqual(len(object_writes(self.archive)), 3)
        rows = self.coverage(retry)
        self.assertEqual([r for r in rows if r['bucket_key'] != first], original)
        self.assertEqual(len({r['batch_id'] for r in rows}), 2)

        # The same survivors as a standalone batch yield the same receipt.
        self.setUp()
        self.three_sources()
        standalone = self.worker()
        self.protect(standalone, {k: plan[k] for k in (middle, last)}, {middle})
        self.assertEqual(self.coverage(standalone), original)

    def test_skipped_source_recheck_error_cannot_abort_verified_neighbors(self):
        (first, middle, last), plan = self.three_sources()
        get_head = self.source.head_object

        def fail_late_head(**req):
            if req['Key'] == 'a' and self.source.sources[first].gets:
                raise OSError('source HEAD interrupted')
            return get_head(**req)

        self.source.sources[first].truncate = True
        self.source.head_object = fail_late_head
        worker = self.worker()
        result = self.protect(worker, plan, {middle})
        self.assertEqual(result[first]['reason'], 'source_unreadable')
        self.assertEqual({r['bucket_key'] for r in self.coverage(worker)}, {middle, last})

    def test_failed_neighbor_preserves_historical_proof_after_later_source_change(self):
        (first, canonical, last), plan = self.three_sources()
        before = self.source.sources[first].data

        def change_both():
            self.source.sources[first].replace(b'new first')
            self.source.replace(b'new middle')

        self.source.after_get = change_both
        worker = self.worker()
        result = self.protect(worker, plan, {canonical})
        self.assertEqual(result[first]['reason'], 'source_changed')
        self.assertEqual(result[canonical]['reason'], 'source_changed')
        self.assertIsNone(result[last]['reason'])
        self.assertEqual(set(worker.proofs), {first, last})
        self.assertEqual(worker.audit(first)['reason'], 'source_changed')
        self.assertEqual([r['bucket_key'] for r in self.coverage(worker)], [last])
        reader = self.worker(B)
        self.assertEqual(set(reader.proofs), {first, last})
        proof, = reader.proofs[first].values()
        self.assertTrue(plan[first][1].matches_generation(proof.generation))
        self.assertEqual(proof.full_sha256, sha256(before).hexdigest())
        self.assertEqual(self.archive.objects[proof.archive_key][0], before)
        self.assertEqual(reader.audit(first)['reason'], 'source_changed')
        self.assertEqual(self.source.sources[first].gets, 1)
        self.assertEqual(self.coverage(reader), [])

    def test_multiple_individual_errors_and_no_success_publish_no_catalog(self):
        keys, plan = self.three_sources()
        self.source.sources[keys[0]].truncate = True
        self.archive.failed_writes.add(SOURCE)
        self.archive.bad_part_receipt = True
        worker = self.worker()
        result = self.protect(worker, plan, {SOURCE})
        self.assertEqual([result[k]['reason'] for k in keys], ['upload_failed'] * 3)
        self.assertEqual([self.source.sources[k].gets for k in keys], [1, 1, 1])
        self.assertFalse(self.archive.uploads)
        self.assertFalse(self.archive.objects)
        self.assertFalse(self.source.catalog.objects)
        self.assertEqual(self.coverage(worker), [])

    def test_subset_publication_and_readback_errors_keep_failed_member_separate(self):
        for step in ('catalog', 'readback'):
            with self.subTest(step=step):
                self.setUp()
                (first, middle, last), plan = self.three_sources()
                self.source.after_get = lambda: self.source.replace(b'other')
                worker = self.worker()
                fault = (patch.object(self.source.catalog, 'put_object', side_effect=OSError('catalog failed'))
                         if step == 'catalog' else
                         patch('stage4_generation_protection.read_recovery_catalog',
                               side_effect=VerificationError('receipt failed')))
                with fault:
                    result = self.protect(worker, plan, {middle})
                self.assertEqual(result[middle]['reason'], 'source_changed')
                self.assertEqual([result[k]['reason'] for k in (first, last)], ['upload_failed'] * 2)
                self.assertEqual(self.coverage(worker), [])
                if step == 'catalog':
                    self.assert_no_receipts()
                # Recover a staged copy only by re-verifying it, or use a committed receipt.
                retry = self.worker()
                outcomes = self.protect(retry, plan, {middle})
                self.assertEqual(outcomes[middle]['reason'], 'source_changed')
                self.assertEqual({r['bucket_key'] for r in self.coverage(retry)}, {first, last})
                self.assertEqual(len(object_writes(self.archive)), 2)
                self.assertEqual(self.source.sources[first].gets, 2 if step == 'catalog' else 1)

    def test_known_key_with_unprotected_current_etag_never_falls_back(self):
        self.protect(self.worker(), self.plan('new'), {SOURCE}, 1)
        self.source.replace(b'later bytes')
        writes = list(self.archive.writes)
        self.assertEqual(self.worker(B).audit(SOURCE)['reason'], 'source_changed')
        self.assertEqual(self.archive.writes, writes)

    def test_other_writer_winning_canonical_create_preserves_their_object(self):
        original_put = self.archive.put_object

        def race(**request):
            if request['Key'] == SOURCE:
                self.archive.guard_write(request)
                self.archive.store(SOURCE, b'other bytes')
                raise failure(412, 'PutObject', 'PreconditionFailed')
            return original_put(**request)

        self.archive.put_object = race
        result = self.protect(self.worker(), self.plan('new'), {SOURCE}, 1)
        self.assertEqual(result[SOURCE]['reason'], 'upload_failed')
        self.assertEqual(self.archive.objects[SOURCE][0], b'other bytes')
        self.assert_no_receipts()

    def test_same_size_source_change_after_sealing_is_still_reported(self):
        original_put = self.source.catalog.put_object
        generation = self.source.generation()

        def mutate_after_commit(**request):
            result = original_put(**request)
            if '/receipts/' in request['Key']:
                self.source.replace(b'later bytes')
            return result

        self.source.catalog.put_object = mutate_after_commit
        result = self.protect(self.worker(), self.plan('new'), {SOURCE}, 1)
        self.assertEqual(result[SOURCE]['reason'], 'source_changed')
        self.assertEqual(self.archive.objects[SOURCE][0], b'first bytes')
        self.assertNotEqual(self.source.generation().etag, generation.etag)

    def test_successfully_copied_object_needs_completed_live_and_cold_receipt(self):
        self.source.catalog.put_object = Mock(side_effect=OSError('simulated live catalog publish failure'))
        result = self.protect(self.worker(), self.plan('new'), {SOURCE}, 1)
        self.assertEqual(result[SOURCE]['reason'], 'upload_failed')
        self.assertEqual(object_writes(self.archive), [SOURCE])
        self.assert_no_receipts()

    def test_existing_copy_without_receipt_is_reverified_and_sealed_before_pass(self):
        observed = self.source.generation()
        self.archive.store(SOURCE, self.source.data, metadata={'source-generation': observed.identity})
        self.assertIsNone(self.worker().audit(SOURCE))
        result = self.protect(self.worker(), self.plan('new'), {SOURCE}, 1)
        self.assertIsNone(result[SOURCE]['reason'])
        self.assertEqual(self.source.gets, 1)
        self.assertEqual(object_writes(self.archive), [])
        self.assertTrue(any('/receipts/' in key for key in self.source.catalog.objects))
        self.assertTrue(any('/receipts/' in key for key in self.archive.objects))

    def test_canonical_copy_visible_in_inventory_is_reused_after_interruption(self):
        plan = self.plan('new')
        with patch.object(self.source.catalog, 'put_object', side_effect=OSError('catalog interrupted')):
            result = self.protect(self.worker(), plan, {SOURCE})
        self.assertEqual(result[SOURCE]['reason'], 'upload_failed')
        self.assertEqual(object_writes(self.archive), [SOURCE])

        result = self.protect(self.worker(B), plan, set())
        self.assertIsNone(result[SOURCE]['reason'])
        self.assertEqual(object_writes(self.archive), [SOURCE])

    def test_cold_receipt_repairs_interrupted_live_receipt_without_copying_again(self):
        plan = self.plan('new')
        put = self.source.catalog.put_object

        def fail_receipt(**request):
            if '/receipts/' in request['Key']:
                raise OSError('receipt interrupted')
            return put(**request)

        with patch.object(self.source.catalog, 'put_object', side_effect=fail_receipt):
            result = self.protect(self.worker(), plan, {SOURCE})
        self.assertEqual(result[SOURCE]['reason'], 'upload_failed')
        gets = self.source.gets

        result = self.protect(self.worker(B), plan, set())
        self.assertIsNone(result[SOURCE]['reason'])
        self.assertEqual(self.source.gets, gets)
        self.assertEqual(object_writes(self.archive), [SOURCE])
        self.assertTrue(any('/receipts/' in key for key in self.source.catalog.objects))

    def test_committed_live_receipt_without_aws_witness_fails_coverage(self):
        self.protect(self.worker(), self.plan('new'), {SOURCE}, 1)
        cold_receipt = next(key for key in self.archive.objects if '/receipts/' in key)
        del self.archive.objects[cold_receipt]
        with self.assertRaisesRegex(VerificationError, 'Live receipt has no matching AWS receipt'):
            self.worker(B)

    @patch('stage4_process_puts_deletes.time.sleep')
    def test_retry_reopens_one_transient_source_stream(self, sleep):
        args = SimpleNamespace(retries=1, retry_base_seconds=1, retry_max_seconds=2)
        stats = ProgressStats(total_files=1)
        original_get = self.source.get_object
        stream = BytesIO(self.source.data)
        stream.read = Mock(side_effect=ReadTimeoutError(endpoint_url='https://test.invalid'))

        def transient_get(**request):
            response = original_get(**request)
            if self.source.gets == 1:
                response['Body'].close()
                response['Body'] = stream
            return response

        self.source.get_object = transient_get
        worker = self.worker(stats=stats, retry=lambda *a, **kw: retry_generation_io(args, stats, *a, **kw))
        result = self.protect(worker, self.plan('new'), {SOURCE})
        self.assertIsNone(result[SOURCE]['reason'])
        self.assertTrue(stream.closed)
        self.assertEqual(self.source.gets, 2)
        self.assertEqual(object_writes(self.archive), [SOURCE])
        self.assertEqual(stats.snapshot()['stream_bytes'], len(self.source.data))
        sleep.assert_called_once()

    @patch('stage4_process_puts_deletes.time.sleep')
    def test_retry_does_not_reopen_source_with_precondition_failure(self, sleep):
        args = SimpleNamespace(retries=3, retry_base_seconds=1, retry_max_seconds=2)
        stats = ProgressStats(total_files=1)
        worker = self.worker(stats=stats, retry=lambda *a, **kw: retry_generation_io(args, stats, *a, **kw))
        self.source.get_object = Mock(side_effect=failure(412, 'GetObject', 'PreconditionFailed'))
        result = self.protect(worker, self.plan('new'), {SOURCE})
        self.assertEqual(result[SOURCE]['reason'], 'upload_failed')
        self.source.get_object.assert_called_once()
        sleep.assert_not_called()
        self.assert_no_receipts()

    def test_matching_receipt_with_missing_or_corrupt_archive_fails(self):
        self.protect(self.worker(), self.plan('new'), {SOURCE}, 1)
        original = self.archive.objects[SOURCE]
        for reason in ('archive_missing', 'archive_unreadable'):
            with self.subTest(reason=reason):
                if reason == 'archive_missing':
                    del self.archive.objects[SOURCE]
                else:
                    self.archive.store(SOURCE, b'later bytes', metadata=original[1]['Metadata'])
                worker = self.worker(B)
                result = self.protect(worker, self.plan('new'), {SOURCE}, 1)
                self.assertEqual(result[SOURCE]['reason'], reason)
                self.assertEqual(worker.audit(SOURCE)['reason'], reason)
                self.assertEqual(object_writes(self.archive), [SOURCE])

    def test_verified_receipts_do_not_consume_current_upload_fraction(self):
        keys = ('fixture/additional-a', 'fixture/additional-b', 'fixture/additional-c')
        self.source.sources.update({key: Online(key.encode()) for key in keys})
        plan = self.plan('changed', *keys)
        initial = self.protect(self.worker(), plan, set())
        self.assertTrue(all(row['reason'] is None for row in initial.values()))
        writes = list(self.archive.writes), list(self.source.catalog.writes)
        gets = {key: self.source.sources[key].gets for key in keys}
        worker = self.worker(B)
        result = self.protect(worker, plan, set(), eligible_count=len(keys), max_upload_fraction=0)
        self.assertTrue(all(row['reason'] is None for row in result.values()))
        self.assertEqual((self.archive.writes, self.source.catalog.writes), writes)
        self.assertEqual({key: self.source.sources[key].gets for key in keys}, gets)
        self.assertEqual([row['bucket_key'] for row in self.coverage(worker)], list(keys))

    def test_guard_counts_pending_union_and_rejects_before_either_provider_writes(self):
        puts = {'fixture/unrelated-put', 'fixture/DATA_LIFECYCLE_RETENTION'}
        with self.assertRaisesRegex(VerificationError, 'upload-fraction guard'):
            self.protect(self.worker(), self.plan('changed'), puts, eligible_count=4, max_upload_fraction=0.49)
        self.assertEqual(self.archive.writes, [])
        self.assertEqual(self.source.catalog.writes, [])
        self.assertEqual(self.source.gets, 0)
        result = self.protect(self.worker(), self.plan('changed'), puts, eligible_count=4, max_upload_fraction=0.5)
        self.assertIsNone(result[SOURCE]['reason'])

    def test_parallel_preflight_bounds_work_and_preserves_pending_order_before_guard(self):
        keys = tuple(f'fixture/preflight-{index}' for index in range(7))
        self.source.sources.update({key: Online(key.encode()) for key in keys})
        plan = self.plan('changed', *keys)
        # One key was blocked at projection; one is absent at live HEAD.
        blocked = {keys[-1]: {'reason': 'source_changed'}}
        del self.source.sources[keys[-2]]
        worker = self.worker()
        first, second = keys[:2]
        second_checked = Event()
        checked = []
        limits = []
        real_preflight = worker.preflight

        def reverse_first_two(planned, **kwargs):
            key, _ = planned
            if key == first and not second_checked.wait(timeout=5):
                self.fail('Preflight did not run the second key concurrently')
            result = real_preflight(planned, **kwargs)
            checked.append(key)
            if key == second:
                second_checked.set()
            return result

        class TrackingExecutor(ThreadPoolExecutor):
            def map(self, fn, iterable):
                items = list(iterable)
                limits.append(len(items))
                return super().map(fn, items)

        with (patch('stage4_generation_protection.ThreadPoolExecutor', TrackingExecutor),
              patch.object(worker, 'preflight', side_effect=reverse_first_two)):
            with self.assertRaisesRegex(VerificationError, 'upload-fraction guard'):
                worker.protect(plan, set(), 2, eligible_count=len(keys), max_upload_fraction=0.5,
                               blocked=blocked, max_pending_tasks=3)
            self.assertEqual(limits, [3, 3])
            self.assertEqual(set(checked), set(keys[:-1]))
            self.assertLess(checked.index(second), checked.index(first))
            self.assertEqual(self.archive.writes, [])
            self.assertEqual(self.source.catalog.writes, [])

            limits.clear()
            second_checked.clear()
            checked.clear()
            with patch.object(worker, 'capture_batch', wraps=worker.capture_batch) as capture:
                outcomes = worker.protect(plan, set(), 2, eligible_count=len(keys), max_upload_fraction=1,
                                          blocked=blocked, max_pending_tasks=3)
            self.assertEqual(limits, [3, 3, 1])
            self.assertEqual(list(outcomes), [keys[-1], keys[-2], *keys[:-2]])
            self.assertEqual(outcomes[keys[-1]]['reason'], 'source_changed')
            self.assertEqual(outcomes[keys[-2]]['reason'], 'source_missing')
            self.assertTrue(all(outcomes[key]['reason'] is None for key in keys[:-2]))
            batch, = capture.call_args.args
            self.assertEqual([generation.source_key for generation, _, _ in batch], list(keys[:-2]))

    def test_verified_receipt_already_in_ordinary_put_plan_does_not_count_as_write(self):
        pending = 'fixture/pending'
        self.source.sources[pending] = Online(b'new physical copy')
        self.protect(self.worker(), self.plan('changed'), set())
        prior_writes = object_writes(self.archive)
        worker = self.worker(B)
        result = self.protect(worker, self.plan('changed', SOURCE, pending), {SOURCE},
                              eligible_count=2, max_upload_fraction=0.5)
        self.assertIsNone(result[SOURCE]['reason'])
        self.assertIsNone(result[pending]['reason'])
        self.assertEqual(len(object_writes(self.archive)), len(prior_writes) + 1)
        self.assertEqual({row['bucket_key'] for row in self.coverage(worker)}, {SOURCE, pending})

    def test_coverage_pins_current_generation_receipt_and_excludes_failed_keys(self):
        bad, missing = 'fixture/bad', 'fixture/missing'
        self.source.sources.update({bad: Online(b'same size A'), missing: Online(b'missing archive')})
        keys = (SOURCE, bad, missing)
        self.protect(self.worker(), self.plan('changed', *keys), set())
        previous = self.source.generation()
        self.source.replace(b'later bytes')
        worker = self.worker(B)
        result = self.protect(worker, self.plan('changed'), set())
        self.assertIsNone(result[SOURCE]['reason'])
        self.assertIsNone(worker.audit(bad)['reason'])
        self.assertIsNone(worker.audit(missing)['reason'])
        self.assertEqual({row['bucket_key'] for row in self.coverage(worker)}, set(keys))
        self.source.sources[bad].replace(b'same size B')
        missing_proof = next(iter(worker.proofs[missing].values()))
        del self.archive.objects[missing_proof.archive_key]
        self.assertEqual(worker.audit(bad)['reason'], 'source_changed')
        self.assertEqual(worker.audit(missing)['reason'], 'archive_missing')

        generation = self.source.generation()
        rows = self.coverage(worker)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row['bucket_key'], SOURCE)
        self.assertEqual(row['source_size'], str(generation.size))
        self.assertEqual(row['source_last_modified'], generation.last_modified)
        self.assertEqual(row['source_etag'], generation.etag)
        self.assertEqual(row['source_generation'], generation.identity)
        self.assertEqual(row['archive_key'], generation.archive_key)
        self.assertNotEqual(row['archive_key'], previous.archive_key)
        self.assertEqual(row['full_sha256'], sha256(self.source.data).hexdigest())
        self.assertEqual(row['checksum_sha256'], full_checksum(self.source.data))
        self.assertEqual(row['checksum_type'], 'FULL_OBJECT')
        receipt_path = next(key for key in self.source.catalog.objects
                            if key.endswith(f"/receipts/{row['batch_id']}.json"))
        self.assertEqual(row['receipt_sha256'], sha256(self.source.catalog.objects[receipt_path][0]).hexdigest())


class GenerationPlanValidationTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'plan.csv'
        self.write_plan(SOURCE.rstrip())

    def write_plan(self, key, change="changed"):
        with self.path.open('w', encoding='utf-8', newline='') as stream:
            writer = csv.writer(stream)
            writer.writerow(GENERATION_PLAN_FIELDS)
            writer.writerow((key, STAMP.isoformat(), 11, '"opaque"', change))
        self.summary = {'generation_plan': {'sha256': file_sha256(self.path), 'rows': 1, 'bytes': 11},
                        'eligible_local_distinct_objects': 4}

    def validate(self, *, puts=(), candidates=(SOURCE.rstrip(),), excluded=(), repairs=()):
        return validate_generation_plan(self.path, self.summary, set(puts), set(candidates),
                                        exclusions=ArchiveAuditExclusions(excluded), source_prefixes=("fixture/",),
                                        repairs=repairs)

    def test_plan_matches_exact_validated_source_authority(self):
        plan = self.validate()
        key = SOURCE.rstrip()
        self.assertEqual(plan[key], ('changed', SourceIdentity(key, STAMP.isoformat(), 11, '"opaque"')))

    def test_digest_mismatch_fails_before_use(self):
        self.summary['generation_plan']['sha256'] = '0' * 64
        with self.assertRaisesRegex(VerificationError, 'SHA-256'):
            self.validate()

    def test_count_or_byte_mismatch_fails_even_with_matching_plan_digest(self):
        for field in ('rows', 'bytes'):
            with self.subTest(field=field):
                counters = self.summary['generation_plan']
                correct = counters[field]
                counters[field] = correct + 1
                try:
                    with self.assertRaisesRegex(VerificationError, 'counts disagree'):
                        self.validate()
                finally:
                    counters[field] = correct

    def test_source_outside_put_and_candidate_plan_fails(self):
        with self.assertRaisesRegex(VerificationError, 'outside the validated backup plan'):
            self.validate(puts={'fixture/other-put'}, candidates={'fixture/other-candidate'})

    def test_union_membership_does_not_allow_control_unsafe_or_excluded_keys(self):
        for key, excluded in (
            ('fixture/DATA_LIFECYCLE_RETENTION', ()),
            ('fixture/NOBACKUP', ()),
            ('fixture/visible-\u240d-control', ()),
            (SOURCE, ()),
            ('fixture/private/nested', ('s3://fixture/private/',)),
        ):
            with self.subTest(key=key):
                self.write_plan(key)
                with self.assertRaisesRegex(VerificationError, 'unsafe, control or excluded'):
                    self.validate(puts={key}, candidates=(), excluded=excluded)


    def test_comparison_membership_does_not_authorize_another_bucket(self):
        key = 'another-bucket/personal/file'
        self.write_plan(key, change='repair')
        approved = SourceIdentity(key, STAMP.isoformat(), 11, '"opaque"')
        with self.assertRaisesRegex(VerificationError, 'outside the configured source roots'):
            self.validate(candidates=(key,), repairs=(approved,))

    def test_comparison_digest_alone_does_not_authorize_a_reviewed_repair(self):
        key = SOURCE.rstrip()
        self.write_plan(key, change='repair')
        with self.assertRaisesRegex(VerificationError, 'independently reviewed'):
            self.validate()
        approved = SourceIdentity(key, STAMP.isoformat(), 11, '"opaque"')
        self.assertEqual(self.validate(repairs=(approved,)), {key: ('repair', approved)})

    def test_repair_source_snapshot_blocks_absent_or_different_approved_identities(self):
        current = self.path.with_name('current.csv.gz')
        a = SourceIdentity('fixture/a', STAMP.isoformat(), 11, '"a"')
        b = SourceIdentity('fixture/b', STAMP.isoformat(), 22, '"b"')
        c = SourceIdentity('fixture/c', STAMP.isoformat(), 33, '"c"')
        with gzip.open(current, 'wt', encoding='utf-8', newline='') as stream:
            writer = csv.writer(stream)
            writer.writerow(('LastModified', 'BucketKey', 'Size', 'ETag'))
            writer.writerow((a.last_modified, a.key, a.size, a.etag))
            writer.writerow((c.last_modified, c.key, c.size, '"replacement"'))
        with self.assertRaisesRegex(VerificationError, 'differs from the comparison'):
            check_source_projection(current, '0' * 64, (a, b, c))
        blocked = check_source_projection(current, file_sha256(current), (a, b, c))
        self.assertEqual({key: result['reason'] for key, result in blocked.items()},
                         {b.key: 'source_missing', c.key: 'source_changed'})
