from hashlib import sha256
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from archive_generation_coverage import iter_committed_generations
from archive_generations import Generation, HOT_PREFIX, VerificationError, catalog_location, encode
from source_inventory_identity import InvalidListing
from tests.test_archive_generations import A, B, BUCKET, HOT_BUCKET, STAMP, Archive, Online, check


class ListedCatalog(Archive):
    def __init__(self):
        super().__init__(HOT_BUCKET, HOT_PREFIX)
        self.pages = None

    def list_objects_v2(self, **request):
        check('ListObjectsV2', request)
        if self.pages is not None:
            return next(self.pages)
        prefix = request['Prefix']
        keys = sorted(key for key in self.objects if key.startswith(prefix))
        return self.page(prefix, keys)

    def page(self, prefix, keys, *, next_token=None, token=None):
        response = {
            'Name': HOT_BUCKET, 'Prefix': quote(prefix, safe=''), 'EncodingType': 'url', 'MaxKeys': 1000,
            'IsTruncated': next_token is not None, 'KeyCount': len(keys),
            'Contents': [
                {'Key': quote(key, safe=''), 'Size': len(self.objects[key][0]), 'ETag': '"opaque"',
                 'LastModified': STAMP}
                for key in keys
            ],
        }
        if token is not None:
            response['ContinuationToken'] = token
        if next_token is not None:
            response['NextContinuationToken'] = next_token
        return response


class CoverageCatalogTest(unittest.TestCase):
    def setUp(self):
        # Use production sealing to build pilot-format copies. The ensuing
        # coverage read has only read operations available to it.
        from src.archive_generations import seal_recovery_batch

        self.online = Online(b'pilot generation')
        self.hot = ListedCatalog()
        self.cold = Archive()
        self.generation = self.online.generation()
        self.receipt = seal_recovery_batch(
            self.online, self.cold, self.hot, archive_bucket=BUCKET, catalog_bucket=HOT_BUCKET,
            batch_id=A, generations=[self.generation], max_objects=1, max_bytes=100,
            storage_class='DEEP_ARCHIVE',
        )
        self.hot_receipt = self.receipt['hot_receipt']['Key']
        self.cold_receipt = self.receipt['cold_receipt']['Key']
        self.hot_catalog = catalog_location(HOT_BUCKET, A)['Key']
        self.cold_catalog = catalog_location(BUCKET, A, cold=True)['Key']

    def read(self):
        return iter_committed_generations(self.cold, self.hot, archive_bucket=BUCKET, catalog_bucket=HOT_BUCKET)

    def forge_mirrored_document(self, hot_key, cold_key, doc, *, plan_digest=None):
        payload = encode(doc)
        for client, key in ((self.hot, hot_key), (self.cold, cold_key)):
            _, headers = client.objects[key]
            metadata = headers['Metadata'] if plan_digest is None else {'plan-sha256': plan_digest}
            client.store(key, payload, metadata=metadata, storage_class=headers['StorageClass'])

    def forge_sealed_catalog(self, catalog):
        receipt = json.loads(self.hot.objects[self.hot_receipt][0])
        receipt.update(plan_sha256=catalog['plan_sha256'], catalog_sha256=sha256(encode(catalog)).hexdigest())
        self.forge_mirrored_document(self.hot_receipt, self.cold_receipt, receipt, plan_digest=catalog['plan_sha256'])
        self.forge_mirrored_document(self.hot_catalog, self.cold_catalog, catalog, plan_digest=catalog['plan_sha256'])

    def test_reads_pilot_format_without_aws_get_restore_or_data_head(self):
        self.cold.get_object = Mock(side_effect=AssertionError('Cold bodies are not read'))
        self.cold.head_object = Mock(wraps=self.cold.head_object)
        records = list(self.read())
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record.generation.identity, self.generation.identity)
        self.assertEqual(record.receipt_sha256, self.receipt['sha256'])
        self.assertEqual(record.archive_key, self.generation.archive_key)
        self.assertEqual(record.full_sha256, sha256(self.online.data).hexdigest())
        self.assertEqual(record.batch_id, A)
        self.assertEqual([call.kwargs['Key'] for call in self.cold.head_object.mock_calls],
                         [self.cold_receipt, self.cold_catalog])
        self.cold.get_object.assert_not_called()

    def test_uncommitted_live_catalog_has_no_coverage(self):
        del self.hot.objects[self.hot_receipt]
        self.assertEqual(list(self.read()), [])

    def test_forged_live_receipt_has_no_cold_witness(self):
        del self.cold.objects[self.cold_receipt]
        with self.assertRaisesRegex(VerificationError, 'missing after commit'):
            list(self.read())

    def test_same_size_live_receipt_change_fails_native_sha(self):
        payload, headers = self.hot.objects[self.hot_receipt]
        self.hot.objects[self.hot_receipt] = payload.replace(b'catalog', b'catelog', 1), headers
        with self.assertRaisesRegex(VerificationError, 'Archive SHA-256 differs'):
            list(self.read())

    def test_missing_cold_catalog_fails_even_with_a_sealed_receipt(self):
        del self.cold.objects[self.cold_catalog]
        with self.assertRaisesRegex(VerificationError, 'missing after commit'):
            list(self.read())

    def test_conflicting_cold_catalog_size_fails(self):
        self.cold.objects[self.cold_catalog][1]['ContentLength'] += 1
        with self.assertRaisesRegex(VerificationError, 'Archive object length differs'):
            list(self.read())

    def test_foreign_receipt_path_fails_before_body_reads(self):
        name = f'{HOT_PREFIX}/receipts/nested/{A}.json'
        self.hot.objects[name] = self.hot.objects.pop(self.hot_receipt)
        self.hot.get_object = Mock(side_effect=AssertionError('Foreign body must not be fetched'))
        with self.assertRaisesRegex(VerificationError, 'Unexpected live receipt path'):
            list(self.read())
        self.hot.get_object.assert_not_called()

    def test_forged_catalog_location_fails_even_if_receipt_has_matching_cold_bytes(self):
        doc = json.loads(self.hot.objects[self.hot_receipt][0])
        doc['hot_catalog'] = catalog_location(HOT_BUCKET, B)
        self.forge_mirrored_document(self.hot_receipt, self.cold_receipt, doc)
        with self.assertRaisesRegex(VerificationError, 'outside the expected archive batch'):
            list(self.read())

    def test_cold_catalog_native_checksum_required(self):
        del self.cold.objects[self.cold_catalog][1]['ChecksumSHA256']
        with self.assertRaisesRegex(VerificationError, 'Archive SHA-256 differs'):
            list(self.read())

    def test_catalog_cannot_be_admitted_if_pinned_digest_differs(self):
        doc = json.loads(self.hot.objects[self.hot_receipt][0])
        doc['catalog_sha256'] = '0' * 64
        self.forge_mirrored_document(self.hot_receipt, self.cold_receipt, doc)
        with self.assertRaisesRegex(VerificationError, 'pinned digest'):
            list(self.read())

    def test_matching_mirrors_with_duplicate_entries_do_not_establish_coverage(self):
        catalog = json.loads(self.hot.objects[self.hot_catalog][0])
        catalog['entries'] *= 2
        self.forge_sealed_catalog(catalog)
        with self.assertRaisesRegex(VerificationError, 'duplicate or incorrect object mapping'):
            list(self.read())

    def test_opaque_identity_and_utc_timestamp_shape_are_checked(self):
        original = self.hot.objects[self.hot_catalog][0]
        for field, value, reason in [
            ('etag', 'missing-quotes', 'source ETag'),
            ('last_modified', '2026-01-01T00:00:00', 'source timestamp'),
            ('version_id', 'null', 'source version'),
        ]:
            with self.subTest(field=field):
                catalog = json.loads(original)
                entry = catalog['entries'][0]
                entry['source'][field] = value
                generation = Generation(**entry['source'])
                entry['archive_key'] = generation.archive_key
                catalog['plan_sha256'] = sha256(encode({
                    'part_size': catalog['part_size'],
                    'generations': {generation.source_key: generation.identity},
                })).hexdigest()
                self.forge_sealed_catalog(catalog)
                with self.assertRaisesRegex(VerificationError, reason):
                    list(self.read())

    def test_duplicate_receipt_after_first_page_is_not_a_complete_index(self):
        prefix = f'{HOT_PREFIX}/receipts/'
        self.hot.pages = iter([
            self.hot.page(prefix, [self.hot_receipt], next_token='next'),
            self.hot.page(prefix, [self.hot_receipt], token='next'),
        ])
        records = self.read()
        self.assertEqual(next(records).batch_id, A)
        with self.assertRaisesRegex(InvalidListing, 'duplicated or out of order'):
            list(records)

    def test_truncated_receipt_enumeration_fails(self):
        page = self.hot.page(f'{HOT_PREFIX}/receipts/', [self.hot_receipt])
        page['IsTruncated'] = True
        self.hot.pages = iter([page])
        with self.assertRaisesRegex(InvalidListing, 'pagination state'):
            list(self.read())


if __name__ == '__main__':
    unittest.main()
