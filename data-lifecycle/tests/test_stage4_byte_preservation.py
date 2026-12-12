"""Exercise the real smart_open compression layer with in-memory S3 transport."""

import builtins
import gzip
import io
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from botocore.exceptions import ClientError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from stage4_process_puts_deletes import ProgressStats, copy_file, stream_upload


class TestBackupBytes(unittest.TestCase):
    def test_stream_preserves_stored_bytes_without_compression_codecs(self):
        plain = b'hello world'
        # A valid single-segment Zstandard frame containing one raw block.
        zstd = bytes.fromhex('28b52ffd200b590000') + plain
        gzip_bytes = gzip.compress(plain * 100, mtime=123)
        cases = [
            ('object.bin', 'object.bin', plain),
            ('object.zst', 'object.zst', zstd),
            ('object.npz.zst', 'object.npz.zst', zstd),
            ('object.gz', 'object.gz', gzip_bytes),
            ('object.gz', 'object.bin', gzip_bytes),
            ('object.bin', 'object.gz', plain),
            ('object.bin', 'object.zst', plain),
        ]
        real_import = builtins.__import__

        def no_optional_codec(name, *args, **kwargs):
            if name.split('.')[0] in {'backports', 'zstandard', 'compression'}:
                raise ModuleNotFoundError('Optional compression codecs are unavailable')
            return real_import(name, *args, **kwargs)

        for source_name, destination_name, payload in cases:
            with self.subTest(source=source_name, destination=destination_name):
                source_client, destination_client = object(), object()
                captured = []
                progress = []

                class Destination(io.BytesIO):
                    def close(self):
                        if not self.closed:
                            captured.append(self.getvalue())
                        super().close()

                def s3_transport(bucket, key, mode, **options):
                    if mode == 'rb':
                        self.assertEqual((bucket, key), ('source', source_name))
                        self.assertIs(options['client'], source_client)
                        return io.BytesIO(payload)
                    self.assertEqual(mode, 'wb')
                    self.assertEqual((bucket, key), ('backup', f'source/{destination_name}'))
                    self.assertIs(options['client'], destination_client)
                    self.assertTrue(options['multipart_upload'])
                    self.assertEqual(options['min_part_size'], 64 * 1024 * 1024)
                    return Destination()

                with patch('smart_open.s3.open', side_effect=s3_transport), patch(
                    'stage4_process_puts_deletes.get_source_s3_client', return_value=source_client,
                ), patch('builtins.__import__', side_effect=no_optional_codec):
                    copied = stream_upload(
                        f's3://source/{source_name}',
                        f's3://backup/source/{destination_name}',
                        s3_client=destination_client,
                        copy_chunk_bytes=7,
                        progress_callback=progress.append,
                    )
                self.assertEqual(captured, [payload])
                self.assertEqual(copied, len(payload))
                self.assertEqual(sum(progress), len(payload))
                self.assertTrue(all(0 < size <= 7 for size in progress))


STAMP = datetime(2026, 12, 1, tzinfo=timezone.utc)


def s3_failure(operation, code, status):
    return ClientError({'Error': {'Code': code}, 'ResponseMetadata': {'HTTPStatusCode': status}}, operation)


class Source:
    def __init__(self, data, **head):
        self.data = data
        self.head = {'ContentLength': len(data), 'LastModified': STAMP, 'ETag': '"source"', **head}
        self.gets = []
        self.heads = []

    def head_object(self, **kwargs):
        self.heads.append(kwargs)
        return dict(self.head)

    def get_object(self, **kwargs):
        self.gets.append(kwargs)
        return {
            'Body': io.BytesIO(self.data), 'ContentLength': len(self.data),
            'ResponseMetadata': {'RetryAttempts': 0, 'HTTPStatusCode': 200},
        }


class Archive:
    def __init__(self):
        self.objects = {}
        self.parts = {}
        self.starts = []
        self.finishes = []
        self.aborts = []
        self.race_winner = None
        self.conflict_once = False

    def head_object(self, *, Bucket, Key):
        if Key not in self.objects:
            raise s3_failure('HeadObject', 'NoSuchKey', 404)
        return {'ContentLength': len(self.objects[Key]), 'LastModified': STAMP, 'ETag': '"archive"'}

    def create_multipart_upload(self, **kwargs):
        self.starts.append(kwargs)
        upload_id = str(len(self.starts))
        self.parts[upload_id] = {}
        return {'UploadId': upload_id}

    def upload_part(self, *, Bucket, Key, UploadId, PartNumber, Body):
        self.parts[UploadId][PartNumber] = Body.read()
        return {'ETag': 'part-etag'}

    def write_object(self, operation, key, body, condition, **options):
        self.finishes.append((operation, condition, options))
        if self.conflict_once:
            self.conflict_once = False
            raise s3_failure(operation, 'ConditionalRequestConflict', 409)
        if self.race_winner is not None:
            self.objects[key] = self.race_winner
            self.race_winner = None
        if key in self.objects and condition == '*':
            raise s3_failure(operation, 'PreconditionFailed', 412)
        self.objects[key] = body

    def complete_multipart_upload(self, *, Bucket, Key, UploadId, MultipartUpload, IfNoneMatch=None, MpuObjectSize=None):
        data = b''.join(part for _, part in sorted(self.parts[UploadId].items()))
        self.write_object('CompleteMultipartUpload', Key, data, IfNoneMatch, MpuObjectSize=MpuObjectSize)
        del self.parts[UploadId]
        return {}

    def put_object(self, *, Bucket, Key, Body, IfNoneMatch=None):
        self.write_object('PutObject', Key, Body, IfNoneMatch)
        return {}

    def abort_multipart_upload(self, *, Bucket, Key, UploadId):
        self.aborts.append(UploadId)
        if UploadId not in self.parts:
            raise s3_failure('AbortMultipartUpload', 'NoSuchUpload', 404)
        del self.parts[UploadId]
        return {}


class TestCreateOnlyTransfer(unittest.TestCase):
    def copy(self, source, archive, key='data.gz', *, retries=0, archive_audit=True):
        return copy_file(
            f'source/{key}', 'archive', retries, 1, 1, ProgressStats(1),
            source_s3_client=source, s3_client=archive, archive_audit=archive_audit,
            sleep_func=lambda _: None,
        )

    def test_upload_pins_source_preserves_literal_key_and_checks_completion_length(self):
        key = '/data.gz?versionId=literal'
        source = Source(b'unchanged', VersionId='source-version')
        archive = Archive()
        result = self.copy(source, archive, key)
        self.assertEqual(result['status'], 'uploaded')
        self.assertIsNone(result['archive_audit']['reason'])
        self.assertEqual(archive.objects, {f'source/{key}': b'unchanged'})
        self.assertEqual(archive.finishes, [('CompleteMultipartUpload', '*', {'MpuObjectSize': 9})])
        self.assertEqual([head['Key'] for head in source.heads], [key] * 3)
        self.assertTrue(source.gets)
        for get in source.gets:
            self.assertEqual((get['Key'], get['IfMatch'], get['VersionId']), (key, '"source"', 'source-version'))

    def test_wrong_length_never_completes_or_creates_an_empty_object(self):
        for data in (b'', b'short', b'longer than expected'):
            with self.subTest(data=data):
                source = Source(data, ContentLength=8)
                archive = Archive()
                result = self.copy(source, archive)
                self.assertEqual(result['status'], 'failed')
                self.assertEqual(result['archive_audit']['reason'], 'upload_failed')
                self.assertEqual(archive.finishes, [])
                self.assertEqual(archive.objects, {})
                self.assertEqual(archive.parts, {})
                self.assertEqual(archive.aborts, ['1'])

    def test_source_mutation_aborts_even_with_matching_transferred_size(self):
        source = Source(b'initial')
        original_get = source.get_object

        def changed(**kwargs):
            response = original_get(**kwargs)
            source.head['ETag'] = '"new"'
            return response

        source.get_object = changed
        archive = Archive()
        result = self.copy(source, archive)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['archive_audit']['reason'], 'source_changed')
        self.assertEqual(archive.finishes, [])
        self.assertEqual(archive.aborts, ['1'])

    def test_source_precondition_failure_never_initiates_destination_write(self):
        source = Source(b'initial')

        def changed(**_kwargs):
            raise s3_failure('GetObject', 'PreconditionFailed', 412)

        source.get_object = changed
        archive = Archive()
        result = self.copy(source, archive)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['archive_audit']['reason'], 'source_changed')
        self.assertEqual(archive.starts, [])

    def test_source_null_version_without_etag_is_not_stable_evidence(self):
        source = Source(b'data', VersionId='null', ETag=None)
        archive = Archive()
        result = self.copy(source, archive)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['archive_audit']['reason'], 'source_unreadable')
        self.assertEqual(source.gets, [])
        self.assertEqual(archive.starts, [])

    def test_412_never_replaces_a_concurrent_object_for_multipart_or_zero_length(self):
        for data, operation, condition in (
            (b'', 'PutObject', {}),
            (b'new', 'CompleteMultipartUpload', {'MpuObjectSize': 3}),
        ):
            with self.subTest(operation=operation):
                source = Source(data)
                archive = Archive()
                archive.race_winner = b'concurrent copy'
                result = self.copy(source, archive)
                self.assertEqual(result['status'], 'skipped_existing')
                self.assertEqual(result['archive_audit']['reason'], 'size_mismatch')
                self.assertEqual(archive.finishes, [(operation, '*', condition)])
                self.assertEqual(archive.objects, {'source/data.gz': b'concurrent copy'})
                self.assertEqual(archive.parts, {})

    def test_412_verifies_a_compatible_concurrent_object(self):
        source, archive = Source(b'data'), Archive()
        archive.race_winner = b'data'
        result = self.copy(source, archive)
        self.assertEqual(result['status'], 'skipped_existing')
        self.assertIsNone(result['archive_audit']['reason'])
        self.assertEqual(archive.aborts, ['1'])

    def test_409_discards_upload_and_retries_with_a_new_multipart_id(self):
        source, archive = Source(b'data'), Archive()
        archive.conflict_once = True
        result = self.copy(source, archive, retries=1)
        self.assertEqual(result['status'], 'uploaded')
        self.assertEqual(len(archive.starts), 2)
        self.assertEqual(archive.aborts, ['1'])
        self.assertEqual(archive.parts, {})
        self.assertEqual(archive.objects, {'source/data.gz': b'data'})

    def test_retention_marker_renewal_keeps_its_intentional_overwrite(self):
        source, archive = Source(b''), Archive()
        key = 'dataset/DATA_LIFECYCLE_RETENTION'
        archive.objects[f'source/{key}'] = b''
        result = self.copy(source, archive, key)
        self.assertEqual(result['status'], 'uploaded')
        self.assertEqual(archive.finishes, [('PutObject', None, {})])
        self.assertEqual(archive.objects, {f'source/{key}': b''})


if __name__ == '__main__':
    unittest.main()
