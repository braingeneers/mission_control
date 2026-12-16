from datetime import datetime, timezone
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from botocore.exceptions import ClientError
from botocore.session import get_session
from botocore.validate import validate_parameters

from src import archive_generation_cli
from src.archive_generations import (
    Generation, HOT_PREFIX, MIN_PART_SIZE, PREFIX, VerificationError, base64_digest,
    catalog_location, encode, read_recovery_catalog, request_deep_archive_restore, restore_generation, restore_state,
    seal_recovery_batch,
)


S3 = get_session().get_service_model('s3')
STAMP = datetime(2026, 12, 12, tzinfo=timezone.utc)
BUCKET = 'isolated-archive-fixture'
HOT_BUCKET = 'isolated-catalog-fixture'
RESTORE_READY = 'ongoing-request="false", expiry-date="Thu, 17 Dec 2026 01:00:00 GMT"'
SOURCE = 'fixture/metadata?versionId=literal '
A = 'f5d6a46e-5f90-4456-b2ef-63b9b1352707'
B = 'b68d4717-cf64-46b3-a3f4-4dd1eb3706bf'
MULTIPART = b'a' * MIN_PART_SIZE + b'xyz'


def check(operation, request):
    validate_parameters(request, S3.operation_model(operation).input_shape)


def failure(code, operation, reason=None):
    return ClientError({'Error': {'Code': reason or str(code)}, 'ResponseMetadata': {'HTTPStatusCode': code}},
                       operation)


def full_checksum(data):
    return base64_digest(sha256(data).digest())


class Online:
    def __init__(self, data):
        self.after_get = None
        self.gets = 0
        self.truncate = False
        self.replace(data)

    def replace(self, data):
        self.data = data
        self.metadata = {'ContentLength': len(data), 'LastModified': STAMP,
                         'ETag': f'"{sha256(data).hexdigest()}"'}

    def head_object(self, **request):
        check('HeadObject', request)
        if request != {'Bucket': 'fixture', 'Key': SOURCE.split('/', 1)[1]}:
            raise failure(404, 'HeadObject')
        return self.metadata.copy()

    def get_object(self, **request):
        check('GetObject', request)
        matching = {'Bucket': 'fixture', 'Key': SOURCE.split('/', 1)[1], 'IfMatch': self.metadata['ETag']}
        if request != matching:
            raise failure(412, 'GetObject')
        self.gets += 1
        result = {**self.metadata, 'Body': BytesIO(self.data[:-1] if self.truncate else self.data)}
        if self.after_get is not None:
            self.after_get()
        return result

    def generation(self):
        return Generation.observed(SOURCE, self.metadata)


class Archive:
    def __init__(self, bucket=BUCKET, prefix=PREFIX):
        self.bucket = bucket
        self.prefix = prefix
        self.objects = {}
        self.uploads = {}
        self.writes = []
        self.next_upload = 0
        self.lose_completion = False
        self.failed_writes = set()
        self.bad_part_receipt = False
        self.race_winner = None
        self.commit_conflict = False
        self.deny_head = False
        self.restore_requests = []
        self.restore_race = False

    def store(self, key, data, *, metadata=None, checksum=None, checksum_type='FULL_OBJECT',
              storage_class='STANDARD'):
        self.objects[key] = (data, {'ContentLength': len(data), 'ChecksumType': checksum_type,
                                    'ChecksumSHA256': checksum or full_checksum(data), 'Metadata': metadata or {},
                                    'StorageClass': storage_class})

    def head_object(self, **request):
        check('HeadObject', request)
        if request.get('ChecksumMode') != 'ENABLED' or request['Bucket'] != self.bucket:
            raise AssertionError('Archive HEADs must request checksums in the test bucket')
        key = request['Key']
        if self.deny_head:
            raise failure(403, 'HeadObject', 'AccessDenied')
        if key not in self.objects:
            raise failure(404, 'HeadObject')
        return self.objects[key][1].copy()

    def get_object(self, **request):
        check('GetObject', request)
        key = request['Key']
        if request['Bucket'] != self.bucket or key not in self.objects:
            raise failure(404, 'GetObject')
        payload, metadata = self.objects[key]
        if metadata['StorageClass'] == 'DEEP_ARCHIVE' and metadata.get('Restore') != RESTORE_READY:
            raise failure(403, 'GetObject', 'InvalidObjectState')
        return {'Body': BytesIO(payload), 'ContentLength': len(payload)}

    def put_object(self, **request):
        check('PutObject', request)
        key, data = request['Key'], request['Body']
        self.guard_write(request)
        if key in self.objects:
            raise failure(412, 'PutObject')
        if key in self.failed_writes:
            raise failure(503, 'PutObject')
        if request['ChecksumSHA256'] != full_checksum(data):
            raise failure(400, 'PutObject', 'BadDigest')
        self.store(key, data, metadata=request['Metadata'], storage_class=request.get('StorageClass', 'STANDARD'))
        self.writes.append(key)
        return {'ChecksumSHA256': request['ChecksumSHA256']}

    def guard_destination(self, request):
        if request['Bucket'] != self.bucket or not request['Key'].startswith(self.prefix + '/'):
            raise AssertionError('Attempted write outside the test namespace')

    def guard_write(self, request):
        self.guard_destination(request)
        if request.get('IfNoneMatch') != '*':
            raise AssertionError('Missing create-only precondition')

    def create_multipart_upload(self, **request):
        check('CreateMultipartUpload', request)
        self.guard_destination(request)
        if (request['ChecksumAlgorithm'], request['ChecksumType']) != ('SHA256', 'COMPOSITE'):
            raise AssertionError('Multipart uploads must use composite SHA-256')
        self.next_upload += 1
        upload_id = str(self.next_upload)
        self.uploads[upload_id] = (request, {})
        return {'UploadId': upload_id}

    def upload_part(self, **request):
        check('UploadPart', request)
        self.guard_destination(request)
        body, number = request['Body'], request['PartNumber']
        if not body.seekable() or body.tell() != 0:
            raise AssertionError('Multipart body must be a fresh, seekable stream')
        data = body.read()
        checksum = full_checksum(data)
        if checksum != request['ChecksumSHA256']:
            raise failure(400, 'UploadPart', 'BadDigest')
        response = {'ChecksumSHA256': checksum, 'ETag': f'"part-{number}"'}
        self.uploads[request['UploadId']][1][number] = (data, response.copy())
        if self.bad_part_receipt:
            response['ChecksumSHA256'] = 'incorrect'
        return response

    def complete_multipart_upload(self, **request):
        check('CompleteMultipartUpload', request)
        self.guard_write(request)
        key, upload_id = request['Key'], request['UploadId']
        creation, parts = self.uploads[upload_id]
        ordered = request['MultipartUpload']['Parts']
        if self.commit_conflict:
            self.commit_conflict = False
            raise failure(409, 'CompleteMultipartUpload', 'ConditionalRequestConflict')
        if self.race_winner is not None:
            self.store(key, self.race_winner, metadata=creation['Metadata'],
                       checksum=self.composite([self.race_winner[:MIN_PART_SIZE], self.race_winner[MIN_PART_SIZE:]]),
                       checksum_type='COMPOSITE', storage_class=creation['StorageClass'])
            self.race_winner = None
        if key in self.objects:
            raise failure(412, 'CompleteMultipartUpload')
        if ordered != [dict(receipt, PartNumber=n) for n, (_, receipt) in sorted(parts.items())]:
            raise failure(400, 'CompleteMultipartUpload', 'InvalidPart')
        payload = [data for _, (data, _) in sorted(parts.items())]
        combined = b''.join(payload)
        if len(combined) != request['MpuObjectSize']:
            raise failure(400, 'CompleteMultipartUpload', 'InvalidRequest')
        checksum = self.composite(payload)
        self.store(key, combined, metadata=creation['Metadata'], checksum=checksum, checksum_type='COMPOSITE', storage_class=creation['StorageClass'])
        del self.uploads[upload_id]
        self.writes.append(key)
        if self.lose_completion:
            self.lose_completion = False
            raise failure(503, 'CompleteMultipartUpload')
        return {'ChecksumSHA256': checksum}

    @staticmethod
    def composite(parts):
        per_part = b''.join(sha256(data).digest() for data in parts)
        return f'{full_checksum(per_part)}-{len(parts)}'

    def abort_multipart_upload(self, **request):
        check('AbortMultipartUpload', request)
        self.guard_destination(request)
        if request['UploadId'] not in self.uploads:
            raise failure(404, 'AbortMultipartUpload', 'NoSuchUpload')
        del self.uploads[request['UploadId']]


    def restore_object(self, **request):
        check('RestoreObject', request)
        if request['Bucket'] != self.bucket:
            raise AssertionError('Restore request addressed a foreign bucket')
        self.restore_requests.append(request)
        self.objects[request['Key']][1]['Restore'] = 'ongoing-request="true"'
        if self.restore_race:
            raise failure(409, 'RestoreObject', 'RestoreAlreadyInProgress')
        return {'ResponseMetadata': {'HTTPStatusCode': 202}}


class CephCatalog(Archive):
    def __init__(self):
        super().__init__(HOT_BUCKET, HOT_PREFIX)
        self.read_conflicts = {}
        self.reads = []
        self.put_conflicts = 0

    def put_object(self, **request):
        if 'StorageClass' in request:
            raise AssertionError('Ceph catalog requests must omit the AWS storage class')
        try:
            response = super().put_object(**request)
        except ClientError as error:
            if error.response['ResponseMetadata']['HTTPStatusCode'] == 412:
                self.put_conflicts += 1
            raise
        response.pop('ChecksumSHA256')
        return response

    def head_object(self, **request):
        metadata = super().head_object(**request)
        metadata.pop('ChecksumSHA256')
        metadata.pop('ChecksumType')
        return metadata

    def get_object(self, **request):
        self.reads.append(request['Key'])
        original = super().get_object(**request)
        if request['Key'] not in self.read_conflicts:
            return original
        original['Body'].close()
        altered = self.read_conflicts[request['Key']]
        return {'Body': BytesIO(altered), 'ContentLength': len(altered)}



class ArchiveGenerationsTest(unittest.TestCase):
    def setUp(self):
        self.online = Online(b'new bytes')
        self.archive = Archive()
        self.archive.store(SOURCE, b'canonical archive bytes')
        self.hot = CephCatalog()

    def seal(self, generations=None, *, batch=A, max_bytes=20 * 2**20, max_objects=1, catalog_bucket=HOT_BUCKET):
        return seal_recovery_batch(
            self.online, self.archive, self.hot, archive_bucket=BUCKET, catalog_bucket=catalog_bucket,
            batch_id=batch, generations=generations if generations is not None else [self.online.generation()],
            max_bytes=max_bytes, max_objects=max_objects, part_size=MIN_PART_SIZE, storage_class='DEEP_ARCHIVE',
        )

    def catalog(self, receipt=None, *, batch=A, cold=False):
        return read_recovery_catalog(
            self.archive, self.hot, archive_bucket=BUCKET, catalog_bucket=HOT_BUCKET,
            batch_id=batch, receipt_sha256=receipt['sha256'] if receipt else None, cold=cold,
        )

    def cold_ready(self, key):
        self.archive.objects[key][1]['Restore'] = RESTORE_READY

    def restored_bytes(self, generation, entry):
        output = BytesIO()
        restore_generation(self.archive, BUCKET, generation, entry, output)
        return output.getvalue()

    def assert_no_receipts(self):
        self.assertFalse(any('/receipts/' in key for key in self.archive.objects))
        self.assertFalse(any('/receipts/' in key for key in self.hot.objects))

    def test_same_size_same_second_replacements_use_independent_immutable_keys(self):
        first = self.online.generation()
        receipt_a = self.seal([first])
        self.online.replace(b'NEW BYTES')
        second = self.online.generation()
        receipt_b = self.seal([second], batch=B)
        self.assertNotEqual(first.archive_key, second.archive_key)
        self.assertEqual(self.archive.objects[SOURCE][0], b'canonical archive bytes')
        for generation, receipt, batch, payload in (
            (first, receipt_a, A, b'new bytes'), (second, receipt_b, B, b'NEW BYTES'),
        ):
            self.cold_ready(generation.archive_key)
            selected, entry = self.catalog(receipt, batch=batch)[SOURCE]
            self.assertEqual(selected, generation)
            self.assertEqual(self.restored_bytes(selected, entry), payload)

    def test_empty_object_uses_create_only_put_and_restores(self):
        self.online.replace(b'')
        generation = self.online.generation()
        receipt = self.seal()
        self.cold_ready(generation.archive_key)
        self.assertEqual(self.restored_bytes(*self.catalog(receipt)[SOURCE]), b'')
        self.assertEqual(self.archive.next_upload, 0)

    def test_short_multipart_stream_aborts_before_commit(self):
        self.online.replace(MULTIPART)
        self.online.truncate = True
        with self.assertRaises(VerificationError):
            self.seal()
        self.assertEqual(set(self.archive.objects), {SOURCE})
        self.assertFalse(self.archive.uploads)
        self.assert_no_receipts()

    def test_changed_source_rejects_new_and_existing_objects(self):
        for already_exists in (False, True):
            with self.subTest(already_exists=already_exists):
                self.setUp()
                self.online.replace(MULTIPART)
                generation = self.online.generation()
                if already_exists:
                    checksum = self.archive.composite([MULTIPART[:MIN_PART_SIZE], MULTIPART[MIN_PART_SIZE:]])
                    self.archive.store(
                        generation.archive_key, MULTIPART, metadata={'source-generation': generation.identity},
                        checksum=checksum, checksum_type='COMPOSITE', storage_class='DEEP_ARCHIVE',
                    )
                self.online.after_get = lambda: self.online.replace(b'changed')
                with self.assertRaisesRegex(VerificationError, 'Source changed'):
                    self.seal([generation])
                self.assertFalse(self.archive.uploads)
                self.assertFalse(self.archive.writes)
                self.assert_no_receipts()

    def test_lost_multipart_completion_retry_verifies_existing_bytes(self):
        self.online.replace(MULTIPART)
        generation = self.online.generation()
        self.archive.lose_completion = True
        with self.assertRaises(ClientError):
            self.seal([generation])
        self.assertEqual(self.archive.writes, [generation.archive_key])
        self.assertFalse(self.archive.uploads)
        self.assert_no_receipts()
        receipt = self.seal([generation])
        self.assertEqual(self.archive.writes, [
            generation.archive_key, catalog_location(BUCKET, A, cold=True)['Key'], receipt['cold_receipt']['Key'],
        ])
        self.assertEqual(self.archive.next_upload, 1)
        self.assertEqual(self.seal([generation]), receipt)

    def test_concurrent_multipart_winner_requires_identical_bytes(self):
        for winning_bytes in (MULTIPART, b'w' * len(MULTIPART)):
            with self.subTest(winner_matches=winning_bytes == MULTIPART):
                self.setUp()
                self.online.replace(MULTIPART)
                generation = self.online.generation()
                self.archive.race_winner = winning_bytes
                if winning_bytes == MULTIPART:
                    receipt = self.seal()
                    self.cold_ready(generation.archive_key)
                    self.assertEqual(self.restored_bytes(*self.catalog(receipt)[SOURCE]), MULTIPART)
                else:
                    with self.assertRaisesRegex(VerificationError, 'Archive SHA-256 differs'):
                        self.seal()
                    self.assertFalse(self.archive.writes)
                    self.assert_no_receipts()
                self.assertFalse(self.archive.uploads)

    def test_multipart_conflict_aborts_and_retry_starts_fresh(self):
        self.online.replace(MULTIPART)
        self.archive.commit_conflict = True
        with self.assertRaises(ClientError) as error:
            self.seal()
        self.assertEqual(error.exception.response['ResponseMetadata']['HTTPStatusCode'], 409)
        self.assertFalse(self.archive.uploads)
        self.seal()
        self.assertEqual(self.archive.next_upload, 2)

    def test_bad_part_checksum_aborts_upload(self):
        self.online.replace(MULTIPART)
        self.archive.bad_part_receipt = True
        with self.assertRaisesRegex(VerificationError, 'part checksum'):
            self.seal()
        self.assertFalse(self.archive.writes)
        self.assertFalse(self.archive.uploads)
        self.assert_no_receipts()

    def test_partial_batch_cannot_publish_a_catalog_or_receipt(self):
        generation = self.online.generation()
        missing = replace(generation, source_key='fixture/z-missing')
        with self.assertRaises(ClientError):
            self.seal([generation, missing], max_objects=2)
        self.assertEqual(self.archive.writes, [generation.archive_key])
        self.assertFalse(self.hot.writes)
        self.assert_no_receipts()

    def test_head_denial_is_not_missing_object(self):
        for client in (self.hot, self.archive):
            with self.subTest(client=client.bucket):
                client.deny_head = True
                with self.assertRaises(ClientError) as error:
                    self.seal()
                self.assertEqual(error.exception.response['ResponseMetadata']['HTTPStatusCode'], 403)
                self.assertFalse(self.archive.writes)
                self.assertFalse(self.hot.writes)
                client.deny_head = False

    def test_bounds_bucket_isolation_and_reserved_source_fail_before_writes(self):
        self.online.replace(b'ab')
        generation = self.online.generation()
        for generations, options, reason in (
            ([generation], {'max_bytes': 1}, 'approved object or byte bound'),
            ([generation], {'max_objects': 0}, 'approved object or byte bound'),
            ([generation], {'catalog_bucket': BUCKET}, 'separate archive and live catalog buckets'),
            ([replace(generation, source_key=f'fixture/{PREFIX}/objects/key')], {}, 'safe literal'),
        ):
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(VerificationError, reason):
                    self.seal(generations, **options)
                self.assertFalse(self.archive.writes)
                self.assertFalse(self.hot.writes)

    def test_retry_after_unwritten_hot_catalog_keeps_existing_object_and_rejects_another_plan(self):
        generation = self.online.generation()
        self.hot.failed_writes.add(catalog_location(HOT_BUCKET, A)['Key'])
        with self.assertRaises(ClientError):
            self.seal()
        self.assertEqual(self.archive.writes, [generation.archive_key])
        self.assert_no_receipts()
        self.hot.failed_writes.clear()
        receipt = self.seal()
        self.cold_ready(generation.archive_key)
        self.assertEqual(self.restored_bytes(*self.catalog(receipt)[SOURCE]), self.online.data)
        self.online.replace(b'another version')
        with self.assertRaisesRegex(VerificationError, 'Batch ID is already sealed'):
            self.seal()
        self.assertEqual(self.archive.writes.count(generation.archive_key), 1)

    def test_retry_reprocesses_source_when_only_ceph_catalog_is_staged(self):
        generation = self.online.generation()
        hot_catalog = catalog_location(HOT_BUCKET, A)['Key']
        cold_catalog = catalog_location(BUCKET, A, cold=True)['Key']
        self.archive.failed_writes.add(cold_catalog)
        with self.assertRaises(ClientError):
            self.seal()
        self.assertEqual(self.hot.writes, [hot_catalog])
        self.assertEqual(self.archive.writes, [generation.archive_key])
        self.assert_no_receipts()
        self.assertEqual(self.online.gets, 1)
        self.archive.failed_writes.clear()
        with patch.object(self.online, 'head_object', side_effect=failure(503, 'HeadObject', 'Unavailable')):
            with self.assertRaises(ClientError) as error:
                self.seal([generation])
        self.assertEqual(error.exception.response['Error']['Code'], 'Unavailable')
        self.assert_no_receipts()
        receipt = self.seal([generation])
        self.assertEqual(self.online.gets, 2)
        self.assertEqual(self.hot.put_conflicts, 1)
        self.assertEqual(self.catalog(receipt)[SOURCE][0], generation)
        self.assertEqual(self.archive.writes.count(generation.archive_key), 1)
        self.assertEqual(self.archive.objects[cold_catalog][1]['StorageClass'], 'DEEP_ARCHIVE')
        self.assertEqual(self.hot.objects[hot_catalog][1]['StorageClass'], 'STANDARD')

    def test_ceph_catalog_byte_readback_mismatch_stops_publication(self):
        hot_catalog = catalog_location(HOT_BUCKET, A)['Key']
        self.hot.read_conflicts[hot_catalog] = b'untrustworthy catalog'
        with self.assertRaisesRegex(VerificationError, 'Existing Ceph document differs'):
            self.seal()
        self.assertEqual(self.hot.reads, [hot_catalog])
        self.assertEqual(self.archive.writes, [self.online.generation().archive_key])
        self.assert_no_receipts()

    def test_ceph_412_with_different_catalog_stops_before_cold_catalog_write(self):
        hot_catalog = catalog_location(HOT_BUCKET, A)['Key']
        cold_catalog = catalog_location(BUCKET, A, cold=True)['Key']
        self.archive.failed_writes.add(cold_catalog)
        with self.assertRaises(ClientError):
            self.seal()
        self.archive.failed_writes.clear()
        original, metadata = self.hot.objects[hot_catalog]
        self.hot.objects[hot_catalog] = (b'x' * len(original), metadata)
        with self.assertRaisesRegex(VerificationError, 'Existing Ceph document differs'):
            self.seal()
        self.assertEqual(self.hot.put_conflicts, 1)
        self.assertNotIn(cold_catalog, self.archive.objects)
        self.assert_no_receipts()

    def test_verified_aws_catalog_detects_altered_ceph_bytes_before_receipts(self):
        generation = self.online.generation()
        hot_catalog = catalog_location(HOT_BUCKET, A)['Key']
        cold_receipt = catalog_location(BUCKET, A, cold=True, receipt=True)['Key']
        self.archive.failed_writes.add(cold_receipt)
        with self.assertRaises(ClientError):
            self.seal()
        self.archive.failed_writes.clear()
        original, metadata = self.hot.objects[hot_catalog]
        self.hot.objects[hot_catalog] = (b'x' * len(original), metadata)
        self.online = None
        with self.assertRaisesRegex(VerificationError, 'Archive SHA-256 differs'):
            self.seal([generation])
        self.assert_no_receipts()

    def test_resume_rechecks_archive_generation_before_releasing_receipt(self):
        generation = self.online.generation()
        cold_receipt = catalog_location(BUCKET, A, cold=True, receipt=True)['Key']
        self.archive.failed_writes.add(cold_receipt)
        with self.assertRaises(ClientError):
            self.seal()
        self.archive.failed_writes.clear()
        self.archive.objects[generation.archive_key][1]['Metadata']['source-generation'] = 'different generation'
        self.online = None
        with self.assertRaisesRegex(VerificationError, 'different source generation'):
            self.seal([generation])
        self.assert_no_receipts()

    def test_failed_last_receipt_write_can_resume_from_verified_existing_documents(self):
        generation = self.online.generation()
        hot_receipt = catalog_location(HOT_BUCKET, A, receipt=True)['Key']
        cold_receipt = catalog_location(BUCKET, A, cold=True, receipt=True)['Key']
        self.hot.failed_writes.add(hot_receipt)
        with self.assertRaises(ClientError):
            self.seal()
        self.assertNotIn(hot_receipt, self.hot.objects)
        self.assertIn(cold_receipt, self.archive.objects)
        self.hot.failed_writes.clear()
        self.online = None
        receipt = self.seal([generation])
        self.assertEqual(self.archive.writes.count(cold_receipt), 1)
        self.assertEqual(self.catalog(receipt)[SOURCE][0], generation)

    def test_missing_hot_catalog_with_cold_evidence_requires_recovery(self):
        generation = self.online.generation()
        self.seal()
        del self.hot.objects[catalog_location(HOT_BUCKET, A)['Key']]
        with self.assertRaisesRegex(VerificationError, 'hot catalog recovery'):
            self.seal([generation])

    def test_tampered_receipt_or_catalog_fails_digest_validation(self):
        receipt = self.seal()
        for key in (receipt['hot_receipt']['Key'], catalog_location(HOT_BUCKET, A)['Key']):
            with self.subTest(document=key):
                original, metadata = self.hot.objects[key]
                decoded = json.loads(original)
                decoded['irrelevant_field'] = 'changed'
                changed = encode(decoded)
                self.hot.objects[key] = (changed, dict(metadata, ContentLength=len(changed)))
                with self.assertRaisesRegex(VerificationError, 'pinned digest'):
                    self.catalog(receipt)
                self.hot.objects[key] = (original, metadata)

    def test_digest_pinned_receipt_cannot_redirect_catalog_lookup(self):
        receipt = self.seal()
        key = receipt['hot_receipt']['Key']
        original, metadata = self.hot.objects[key]
        changed = json.loads(original)
        changed['hot_catalog']['Key'] = 'unrelated-catalog.json'
        payload = encode(changed)
        self.hot.objects[key] = (payload, dict(metadata, ContentLength=len(payload)))
        with self.assertRaisesRegex(VerificationError, 'outside the expected archive batch'):
            self.catalog(dict(receipt, sha256=sha256(payload).hexdigest()))

    def test_cold_only_catalog_restore_requires_receipt_catalog_and_data(self):
        generation = self.online.generation()
        original = self.online.data
        receipt = self.seal()
        self.online = None
        self.hot = None
        cold_catalog = catalog_location(BUCKET, A, cold=True)['Key']
        for key in (receipt['cold_receipt']['Key'], cold_catalog):
            with self.assertRaises(ClientError) as error:
                self.catalog(receipt, cold=True)
            self.assertEqual(error.exception.response['Error']['Code'], 'InvalidObjectState')
            self.cold_ready(key)
        match = self.catalog(receipt, cold=True)[SOURCE]
        with self.assertRaisesRegex(VerificationError, 'restore is not ready'):
            self.restored_bytes(*match)
        self.cold_ready(generation.archive_key)
        self.assertEqual(self.restored_bytes(*match), original)
        _, metadata = self.archive.objects[generation.archive_key]
        self.archive.objects[generation.archive_key] = (b'x' * len(original), metadata)
        with self.assertRaisesRegex(VerificationError, 'Restored bytes do not match'):
            self.restored_bytes(*match)

    def test_cold_catalog_bootstraps_from_verified_provider_sha(self):
        generation = self.online.generation()
        receipt = self.seal()
        self.online = None
        self.hot = None
        cold_catalog = catalog_location(BUCKET, A, cold=True)['Key']
        cold_receipt = receipt['cold_receipt']['Key']
        for key in (cold_receipt, cold_catalog):
            self.cold_ready(key)
        self.assertEqual(self.catalog(cold=True)[SOURCE][0], generation)
        original, metadata = self.archive.objects[cold_receipt]
        self.archive.objects[cold_receipt] = (b'x' * len(original), metadata)
        with self.assertRaisesRegex(VerificationError, 'Archive SHA-256 differs'):
            self.catalog(cold=True)
        self.archive.objects[cold_receipt] = (original, dict(metadata, ChecksumType='COMPOSITE'))
        with self.assertRaisesRegex(VerificationError, 'Archive checksum type differs'):
            self.catalog(cold=True)

    def test_exact_restore_releases_only_the_verified_bytes_to_a_new_file(self):
        generation = self.online.generation()
        receipt = self.seal()
        for key in (receipt['cold_receipt']['Key'], catalog_location(BUCKET, A, cold=True)['Key'],
                    generation.archive_key):
            self.cold_ready(key)
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'recovered'
            args = SimpleNamespace(archive_bucket=BUCKET, catalog_bucket=HOT_BUCKET, batch_id=A,
                                   receipt_sha256=None, source_key=SOURCE, output=output)
            self.assertEqual(archive_generation_cli.object_locations(self.archive, args),
                             {generation.identity: {'Bucket': BUCKET, 'Key': generation.archive_key}})
            original, metadata = self.archive.objects[generation.archive_key]
            self.archive.objects[generation.archive_key] = b'x' * len(original), metadata
            with self.assertRaisesRegex(archive_generation_cli.VerificationError, 'Restored bytes do not match'):
                archive_generation_cli.verify_restores(self.archive, args)
            self.assertEqual(list(output.parent.iterdir()), [])
            self.archive.objects[generation.archive_key] = original, metadata
            archive_generation_cli.verify_restores(self.archive, args)
            self.assertEqual(output.read_bytes(), original)
            with self.assertRaises(FileExistsError):
                archive_generation_cli.verify_restores(self.archive, args)
            self.assertEqual(list(output.parent.iterdir()), [output])
            args.source_key = SOURCE.rstrip()
            with self.assertRaisesRegex(archive_generation_cli.VerificationError, 'Exact source key is absent'):
                archive_generation_cli.verify_restores(self.archive, args)
            self.assertEqual(output.read_bytes(), original)

    def test_live_catalog_requires_an_independently_pinned_receipt_digest(self):
        self.seal()
        with self.assertRaisesRegex(VerificationError, 'Live recovery receipt requires'):
            self.catalog()

    def test_deep_archive_restore_requests_exact_provider_shape_and_is_idempotent(self):
        generation = self.online.generation()
        self.seal()
        location = {'Bucket': BUCKET, 'Key': generation.archive_key}
        self.assertEqual(request_deep_archive_restore(self.archive, location), 'pending')
        self.assertEqual(self.archive.restore_requests, [
            dict(location, RestoreRequest={'Days': 1, 'GlacierJobParameters': {'Tier': 'Standard'}}),
        ])
        self.assertEqual(request_deep_archive_restore(self.archive, location), 'pending')
        self.cold_ready(generation.archive_key)
        self.assertEqual(request_deep_archive_restore(self.archive, location), 'ready')
        self.assertEqual(len(self.archive.restore_requests), 1)

    def test_concurrent_standard_restore_is_pending(self):
        generation = self.online.generation()
        self.seal()
        self.archive.restore_race = True
        location = {'Bucket': BUCKET, 'Key': generation.archive_key}
        self.assertEqual(request_deep_archive_restore(self.archive, location), 'pending')
        self.assertEqual(request_deep_archive_restore(self.archive, location), 'pending')
        self.assertEqual(len(self.archive.restore_requests), 1)

    def test_restore_state_rejects_unexpected_storage_and_status(self):
        with self.assertRaisesRegex(VerificationError, 'has not reached'):
            restore_state({'StorageClass': 'STANDARD'})
        with self.assertRaisesRegex(VerificationError, 'Unexpected Deep Archive'):
            restore_state({'StorageClass': 'DEEP_ARCHIVE', 'Restore': 'corrupt'})
        self.assertEqual(restore_state({'StorageClass': 'DEEP_ARCHIVE'}), 'cold')
        self.assertEqual(restore_state({'StorageClass': 'DEEP_ARCHIVE', 'Restore': 'ongoing-request="true"'}), 'pending')
        self.assertEqual(restore_state({'StorageClass': 'DEEP_ARCHIVE', 'Restore': RESTORE_READY}), 'ready')


if __name__ == '__main__':
    unittest.main()
