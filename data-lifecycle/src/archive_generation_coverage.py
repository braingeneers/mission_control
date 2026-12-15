"""Read generation coverage from live receipts independently pinned by AWS."""

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from uuid import UUID

from archive_generations import (
    Generation, HOT_PREFIX, MAX_CATALOG_BYTES, MAX_RECEIPT_BYTES, VerificationError,
    base64_digest, catalog_location, encode, generation_plan_digest, head, read_document,
    require, sha256, verify_archive, verify_catalog,
)
from source_inventory_identity import OPAQUE_ETAG, list_inventory


@dataclass(frozen=True)
class CoverageRecord:
    batch_id: str
    receipt_sha256: str
    generation: Generation
    archive_key: str
    full_sha256: str
    checksum_sha256: str
    checksum_type: str


def read_sealed_document(hot, archive, hot_location, cold_location, max_bytes):
    payload = read_document(hot, hot_location, max_bytes)
    digest = sha256(payload)
    metadata = head(archive, cold_location)
    verify_archive(metadata, len(payload), base64_digest(bytes.fromhex(digest)), 'FULL_OBJECT')
    try:
        document = json.loads(payload)
        require(isinstance(document, dict) and encode(document) == payload,
                'Expected a canonical recovery document')
    except (UnicodeError, json.JSONDecodeError) as error:
        raise VerificationError('Invalid recovery document JSON') from error
    return payload, document, digest, metadata


def receipt_batch_id(key, prefix):
    leaf = key.removeprefix(prefix)
    require(key.startswith(prefix) and leaf.endswith('.json'), 'Unexpected live receipt path')
    try:
        batch_id = str(UUID(leaf.removesuffix('.json')))
    except ValueError as error:
        raise VerificationError('Unexpected live receipt path') from error
    require(leaf == f'{batch_id}.json', 'Noncanonical live receipt path')
    return batch_id


def validate_generation(generation):
    modified = generation.last_modified
    require(isinstance(modified, str), 'Invalid catalog source timestamp')
    try:
        stamp = datetime.fromisoformat(modified)
        normalized = stamp.astimezone(timezone.utc).isoformat() if stamp.utcoffset() is not None else None
    except (ValueError, OverflowError) as error:
        raise VerificationError('Invalid catalog source timestamp') from error
    require(normalized == modified, 'Invalid catalog source timestamp')
    etag, version = generation.etag, generation.version_id
    require(etag is None or (isinstance(etag, str) and OPAQUE_ETAG.fullmatch(etag)),
            'Invalid catalog source ETag')
    require(version is None or (isinstance(version, str) and version.strip() not in ('', 'null')
                               and all(ord(character) >= 32 and ord(character) != 127 for character in version)),
            'Invalid catalog source version')


def iter_committed_generations(archive, hot, *, archive_bucket, catalog_bucket):
    """Yield verified records one batch at a time.

    Consume through EOF before publishing any derived index. A failed later
    listing page or batch invalidates the attempted index. A consumer merging
    batches must reconcile repeated generation identities by exact data proof.
    """
    require(archive_bucket != catalog_bucket, 'Expected separate archive and live catalog buckets')
    prefix = f'{HOT_PREFIX}/receipts/'
    for row in list_inventory(hot, bucket=catalog_bucket, prefix=prefix):
        batch_id = receipt_batch_id(row['Key'], prefix)
        hot_receipt = catalog_location(catalog_bucket, batch_id, receipt=True)
        cold_receipt = catalog_location(archive_bucket, batch_id, cold=True, receipt=True)
        payload, receipt, receipt_digest, receipt_head = read_sealed_document(
            hot, archive, hot_receipt, cold_receipt, MAX_RECEIPT_BYTES,
        )
        require(row['Size'] == len(payload), 'Live receipt size disagrees with the listing')
        hot_catalog = catalog_location(catalog_bucket, batch_id)
        cold_catalog = catalog_location(archive_bucket, batch_id, cold=True)
        require(type(receipt.get('schema_version')) is int and receipt['schema_version'] == 1
                and receipt.get('batch_id') == batch_id and receipt.get('archive_bucket') == archive_bucket
                and receipt.get('hot_catalog') == hot_catalog and receipt.get('cold_catalog') == cold_catalog,
                'Receipt points outside the expected archive batch')
        plan_digest = receipt.get('plan_sha256')
        payload, catalog, catalog_digest, catalog_head = read_sealed_document(
            hot, archive, hot_catalog, cold_catalog, MAX_CATALOG_BYTES,
        )
        require(catalog_digest == receipt.get('catalog_sha256'), 'Catalog SHA-256 differs from the pinned digest')
        require(type(catalog.get('schema_version')) is int, 'Invalid catalog schema')
        del catalog
        try:
            part_size, entries = verify_catalog(
                payload, archive_bucket=archive_bucket, batch_id=batch_id, plan_digest=plan_digest,
            )
        except VerificationError:
            raise
        except (KeyError, TypeError, AttributeError, UnicodeError) as error:
            raise VerificationError('Invalid catalog entry') from error
        expected_plan = generation_plan_digest(
            part_size,
            {key: generation.identity for key, (generation, _) in entries.items()},
            [key for key, (generation, entry) in entries.items() if entry['archive_key'] == generation.source_key],
        )
        require(plan_digest == expected_plan
                and all(metadata.get('Metadata', {}).get('plan-sha256') == expected_plan
                        for metadata in (receipt_head, catalog_head)),
                'Catalog entries disagree with the sealed plan')
        for generation, _ in entries.values():
            validate_generation(generation)
        for generation, entry in entries.values():
            yield CoverageRecord(
                batch_id, receipt_digest, generation, entry['archive_key'], entry['full_sha256'],
                entry['checksum_sha256'], entry['checksum_type'],
            )
