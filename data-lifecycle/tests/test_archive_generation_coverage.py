from hashlib import sha256
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock
from urllib.parse import quote

from botocore.exceptions import ClientError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from archive_generation_coverage import iter_committed_generations
from archive_generations import Generation, HOT_PREFIX, PREFIX, VerificationError, catalog_location, encode, put_ceph_document
from source_inventory_identity import InvalidListing
from tests.test_archive_generations import A, B, BUCKET, HOT_BUCKET, STAMP, Archive, Online, check, failure


class ListedCatalog(Archive):
    def __init__(self, bucket=HOT_BUCKET, prefix=HOT_PREFIX):
        super().__init__(bucket, prefix)
        self.pages = None

    def list_objects_v2(self, **request):
        check('ListObjectsV2', request)
        if request['Bucket'] != self.bucket or request['Prefix'] != f'{self.prefix}/receipts/':
            raise AssertionError('Expected the configured receipt prefix')
        if self.pages is not None:
            return next(self.pages)
        prefix = request['Prefix']
        keys = sorted(key for key in self.objects if key.startswith(prefix))
        return self.page(prefix, keys)

    def page(self, prefix, keys, *, next_token=None, token=None):
        response = {
            'Name': self.bucket, 'Prefix': quote(prefix, safe=''), 'EncodingType': 'url', 'MaxKeys': 1000,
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
        self.cold = ListedCatalog(BUCKET, PREFIX)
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

    def read(self, *, on_missing_live_receipt=None):
        return iter_committed_generations(
            self.cold, self.hot, archive_bucket=BUCKET, catalog_bucket=HOT_BUCKET,
            on_missing_live_receipt=on_missing_live_receipt,
        )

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
        del self.cold.objects[self.cold_receipt]
        self.assertEqual(list(self.read()), [])

    def test_empty_live_list_recovers_cold_receipt_without_writes_or_cold_get(self):
        del self.hot.objects[self.hot_receipt]
        writes = tuple(self.hot.writes), tuple(self.cold.writes)
        self.cold.get_object = Mock(side_effect=AssertionError('Cold bodies are not read'))
        records = list(self.read())
        self.assertEqual([record.receipt_sha256 for record in records], [self.receipt['sha256']])
        self.assertEqual([record.archive_key for record in records], [self.generation.archive_key])
        self.assertEqual((tuple(self.hot.writes), tuple(self.cold.writes)), writes)
        self.cold.get_object.assert_not_called()

    def test_recovery_hook_can_conditionally_restore_exact_live_receipt(self):
        original, _ = self.hot.objects.pop(self.hot_receipt)
        hook = Mock(side_effect=lambda location, payload, digest: put_ceph_document(
            self.hot, location, payload, plan_digest=digest, max_bytes=16 * 2**10,
        ))
        recovered = list(self.read(on_missing_live_receipt=hook))
        hook.assert_called_once_with(self.receipt['hot_receipt'], original, json.loads(original)['plan_sha256'])
        self.assertEqual(self.hot.objects[self.hot_receipt][0], original)
        self.assertEqual(list(self.read(on_missing_live_receipt=hook)), recovered)
        self.assertEqual(hook.call_count, 1)

    def test_missing_live_catalog_for_existing_cold_receipt_requires_recovery(self):
        del self.hot.objects[self.hot_receipt]
        del self.hot.objects[self.hot_catalog]
        hook = Mock()
        with self.assertRaisesRegex(VerificationError, 'Cold recovery required'):
            list(self.read(on_missing_live_receipt=hook))
        hook.assert_not_called()

    def test_recovery_rejects_bad_cold_receipt_witness_before_hook(self):
        del self.hot.objects[self.hot_receipt]
        _, headers = self.cold.objects[self.cold_receipt]
        initial = dict(headers)
        for field, value, reason in (
            ('ChecksumSHA256', None, 'Archive SHA-256 differs'),
            ('ContentLength', 1, 'Archive object length differs'),
            ('Metadata', {'plan-sha256': '0' * 64}, 'disagree with the sealed plan'),
        ):
            with self.subTest(field=field):
                headers.update(initial)
                headers[field] = value
                hook = Mock()
                with self.assertRaisesRegex(VerificationError, reason):
                    list(self.read(on_missing_live_receipt=hook))
                hook.assert_not_called()

    def test_cold_receipt_disappearing_after_listing_is_not_accepted(self):
        del self.hot.objects[self.hot_receipt]
        prefix = f'{PREFIX}/receipts/'
        self.cold.pages = iter([self.cold.page(prefix, [self.cold_receipt])])
        del self.cold.objects[self.cold_receipt]
        hook = Mock()
        with self.assertRaisesRegex(VerificationError, 'missing after commit'):
            list(self.read(on_missing_live_receipt=hook))
        hook.assert_not_called()

    def test_unavailable_cold_listing_cannot_produce_coverage(self):
        self.cold.list_objects_v2 = Mock(side_effect=failure(403, 'ListObjectsV2', 'AccessDenied'))
        self.hot.get_object = Mock(side_effect=AssertionError('No document reads before both listings'))
        with self.assertRaises(ClientError):
            list(self.read())
        self.hot.get_object.assert_not_called()

    def test_forged_live_receipt_has_no_cold_witness(self):
        del self.cold.objects[self.cold_receipt]
        with self.assertRaisesRegex(VerificationError, 'Live receipt has no matching AWS receipt'):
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
        with self.assertRaisesRegex(VerificationError, 'Unexpected receipt path'):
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
        self.hot.get_object = Mock(side_effect=AssertionError('No document reads before complete listings'))
        with self.assertRaisesRegex(InvalidListing, 'duplicated or out of order'):
            next(self.read())
        self.hot.get_object.assert_not_called()

    def test_truncated_receipt_enumeration_fails(self):
        page = self.hot.page(f'{HOT_PREFIX}/receipts/', [self.hot_receipt])
        page['IsTruncated'] = True
        self.hot.pages = iter([page])
        with self.assertRaisesRegex(InvalidListing, 'pagination state'):
            list(self.read())


if __name__ == '__main__':
    unittest.main()
