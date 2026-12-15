import csv
from hashlib import sha256
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from archive_generations import PREFIX, VerificationError
from source_generation_plan import GENERATION_PLAN_FIELDS, SourceIdentity, file_sha256
from stage4_generation_protection import COVERAGE_FIELDS, GenerationProtection, validate_generation_plan
from stage4_keys import ArchiveAuditExclusions
from tests.test_archive_generation_coverage import ListedCatalog
from tests.test_archive_generations import (
    A, B, BUCKET, HOT_BUCKET, SOURCE, STAMP, Archive, Online, failure, full_checksum,
)


class GenerationArchive(Archive):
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

    def worker(self, run_id=A):
        return GenerationProtection(self.source, self.archive, archive_bucket=BUCKET, catalog_bucket=HOT_BUCKET,
                                    run_id=run_id, wanted=set(self.source.sources))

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

    def test_committed_live_receipt_without_aws_witness_fails_coverage(self):
        self.protect(self.worker(), self.plan('new'), {SOURCE}, 1)
        cold_receipt = next(key for key in self.archive.objects if '/receipts/' in key)
        del self.archive.objects[cold_receipt]
        with self.assertRaisesRegex(VerificationError, 'missing after commit'):
            self.worker(B)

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

    def write_plan(self, key):
        with self.path.open('w', encoding='utf-8', newline='') as stream:
            writer = csv.writer(stream)
            writer.writerow(GENERATION_PLAN_FIELDS)
            writer.writerow((key, STAMP.isoformat(), 11, '"opaque"', 'changed'))
        self.summary = {'generation_plan': {'sha256': file_sha256(self.path), 'rows': 1, 'bytes': 11},
                        'eligible_local_distinct_objects': 4}

    def validate(self, *, puts=(), candidates=(SOURCE.rstrip(),), excluded=()):
        return validate_generation_plan(self.path, self.summary, set(puts), set(candidates),
                                        exclusions=ArchiveAuditExclusions(excluded))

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
