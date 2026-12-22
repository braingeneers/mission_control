"""Immutable source-generation transfers and independently recoverable catalogs."""

import base64
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
from io import BytesIO
import json
import re
from uuid import UUID

from botocore.exceptions import ClientError

from lifecycle_constants import ARCHIVE_GENERATION_CATALOG_KEY_PREFIX, ARCHIVE_GENERATIONS_PREFIX


PREFIX = f'{ARCHIVE_GENERATIONS_PREFIX}v1'
HOT_PREFIX = ARCHIVE_GENERATION_CATALOG_KEY_PREFIX.partition('/')[2] + 'v1'
MAX_CATALOG_BYTES = 32 * 2**20
MAX_RECEIPT_BYTES = 16 * 2**10
MAX_PARTS = 10_000
MAX_PART_SIZE = 5 * 2**30
SHA256 = re.compile(r'[a-f0-9]{64}')
MIN_PART_SIZE = 5 * 2**20
PART_SIZE = MIN_PART_SIZE


class VerificationError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise VerificationError(message)


class IncompleteCapture(VerificationError):
    """A capture callback skipped an object. The requested batch cannot be sealed."""

    def __init__(self, planned, entries):
        super().__init__('Not all planned objects were captured')
        self.captured = {g: entry for g, entry in zip(planned, entries, strict=True) if entry is not None}


def encode(document):
    return json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()


def sha256(payload):
    return hashlib.sha256(payload).hexdigest()


def base64_digest(digest):
    return base64.b64encode(digest).decode('ascii')


def condition_failed(error):
    return error.response.get('ResponseMetadata', {}).get('HTTPStatusCode') == 412


@dataclass(frozen=True)
class Generation:
    source_key: str
    size: int
    last_modified: str
    etag: str | None
    version_id: str | None

    @classmethod
    def observed(cls, source_key, response):
        size, modified = response.get('ContentLength'), response.get('LastModified')
        etag = response.get('ETag')
        version = response.get('VersionId')
        require(type(size) is int and size >= 0, 'Missing source size')
        require(isinstance(modified, datetime) and modified.utcoffset() is not None, 'Missing source time')
        etag = etag if isinstance(etag, str) and etag.strip() else None
        version = version if isinstance(version, str) and version.strip() not in ('', 'null') else None
        require(etag or version, 'Missing source generation identity')
        return cls(source_key, size, modified.astimezone(timezone.utc).isoformat(), etag, version)

    @property
    def source_location(self):
        bucket, _, key = self.source_key.partition('/')
        require(re.fullmatch(r'[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]', bucket) and key
                and not key.startswith(ARCHIVE_GENERATIONS_PREFIX)
                and not self.source_key.startswith(ARCHIVE_GENERATION_CATALOG_KEY_PREFIX)
                and not any(ord(character) < 32 or ord(character) == 127 for character in key),
                'Expected a safe literal source bucket and key')
        return {'Bucket': bucket, 'Key': key}

    @property
    def identity(self):
        return sha256(encode(asdict(self)))

    @property
    def archive_key(self):
        return f'{PREFIX}/objects/{sha256(self.source_key.encode())}/{self.identity}'


def head(client, location):
    try:
        return client.head_object(**location, ChecksumMode='ENABLED')
    except ClientError as error:
        if error.response.get('ResponseMetadata', {}).get('HTTPStatusCode') != 404:
            raise
        return None


def chunks(body, size, part_size, on_bytes=None):
    remaining = size
    while remaining:
        length = min(remaining, part_size)
        data = body.read(length)
        if not data or len(data) > length:
            raise VerificationError('Source stream ended early or exceeded its requested length')
        if len(data) < length:
            buffer = bytearray(data)
            while len(buffer) < length:
                rest = body.read(length - len(buffer))
                require(rest and len(rest) <= length - len(buffer), 'Invalid source stream length')
                buffer.extend(rest)
            data = bytes(buffer)
        remaining -= length
        if on_bytes is not None:
            on_bytes(length)
        yield data
    require(not body.read(1), 'Source stream exceeds its expected size')


def checksum_for_parts(digests):
    combined = hashlib.sha256(b''.join(digests)).digest()
    return f'{base64_digest(combined)}-{len(digests)}'


def verify_archive(metadata, size, digest, checksum_type, identity=None):
    require(metadata is not None, 'Archive object is missing after commit')
    require(metadata.get('ContentLength') == size, 'Archive object length differs')
    require(metadata.get('ChecksumType') == checksum_type, 'Archive checksum type differs')
    require(metadata.get('ChecksumSHA256') == digest, 'Archive SHA-256 differs')
    if identity is not None:
        require(metadata.get('Metadata', {}).get('source-generation') == identity,
                'Archive object is bound to a different source generation')


def confirm_source(online, generation):
    current = Generation.observed(generation.source_key, online.head_object(**generation.source_location))
    require(current == generation, 'Source changed during capture')


def put_generation(online, archive, archive_bucket, archive_key, generation, part_size, storage_class, *, on_bytes=None):
    confirm_source(online, generation)
    destination = {'Bucket': archive_bucket, 'Key': archive_key}
    part_size = transfer_part_size(part_size, generation.size)
    source_request = generation.source_location
    if generation.etag is not None:
        source_request['IfMatch'] = generation.etag
    if generation.version_id is not None:
        source_request['VersionId'] = generation.version_id

    response = online.get_object(**source_request)
    with closing(response['Body']) as stream:
        require(Generation.observed(generation.source_key, response) == generation,
                'Source GET did not return the planned generation')
        parts = chunks(stream, generation.size, part_size, on_bytes)
        existing = head(archive, destination)
        if generation.size <= part_size:
            data = next(parts, b'')
            # Exhaust the generator to check EOF before a single-request commit.
            require(next(parts, None) is None, 'Unexpected additional source data')
            digest = hashlib.sha256(data).digest()
            checksum = base64_digest(digest)
            checksum_type = 'FULL_OBJECT'
            confirm_source(online, generation)
            if existing is None:
                try:
                    archive.put_object(**destination, IfNoneMatch='*', Body=data, ChecksumSHA256=checksum,
                                       StorageClass=storage_class,
                                       Metadata={'source-generation': generation.identity})
                except ClientError as error:
                    if not condition_failed(error):
                        raise
        else:
            digest, checksum = multipart_generation(
                online, archive, destination, generation, parts, existing is not None, storage_class,
            )
            checksum_type = 'COMPOSITE'
    current = head(archive, destination)
    verify_archive(current, generation.size, checksum, checksum_type, generation.identity)
    return {'source': asdict(generation), 'archive_key': archive_key,
            'full_sha256': digest.hex(), 'checksum_sha256': checksum, 'checksum_type': checksum_type}


def multipart_generation(online, archive, destination, generation, parts, already_exists, storage_class):
    upload = None
    if not already_exists:
        upload = archive.create_multipart_upload(
            **destination, ChecksumAlgorithm='SHA256', ChecksumType='COMPOSITE', StorageClass=storage_class,
            Metadata={'source-generation': generation.identity},
        )['UploadId']
    completed = []
    digests = []
    full = hashlib.sha256()
    try:
        for number, data in enumerate(parts, 1):
            full.update(data)
            digest = hashlib.sha256(data).digest()
            digests.append(digest)
            if upload is not None:
                checksum = base64_digest(digest)
                # The established backup upload passes a seekable stream.
                # This preserves the signed checksum while the HTTP client
                # writes bounded chunks and can rewind the body for retries.
                with BytesIO(data) as part:
                    result = archive.upload_part(**destination, UploadId=upload, PartNumber=number,
                                                 ChecksumSHA256=checksum, Body=part)
                require(result.get('ChecksumSHA256') == checksum and result.get('ETag'),
                        'Archive part checksum differs')
                completed.append({'PartNumber': number, 'ETag': result['ETag'], 'ChecksumSHA256': checksum})
        confirm_source(online, generation)
        if upload is not None:
            try:
                archive.complete_multipart_upload(
                    **destination, UploadId=upload, IfNoneMatch='*', ChecksumType='COMPOSITE',
                    MpuObjectSize=generation.size, MultipartUpload={'Parts': completed},
                )
            except ClientError as error:
                if not condition_failed(error):
                    raise
            else:
                upload = None
    finally:
        if upload is not None:
            try:
                archive.abort_multipart_upload(**destination, UploadId=upload)
            except ClientError as error:
                if error.response.get('Error', {}).get('Code') != 'NoSuchUpload':
                    raise
    return full.digest(), checksum_for_parts(digests)


def digest_matches(payload, expected):
    require(isinstance(expected, str) and SHA256.fullmatch(expected) and sha256(payload) == expected,
            'SHA-256 differs from the pinned digest')


def read_document(client, location, max_bytes):
    response = client.get_object(**location)
    with closing(response['Body']) as stream:
        size = response.get('ContentLength')
        require(type(size) is int and 0 < size <= max_bytes, 'Unexpected document size')
        payload = b''.join(chunks(stream, size, 1024 * 1024))
    return payload


def put_document(client, location, payload, storage_class, *, plan_digest):
    checksum = base64_digest(hashlib.sha256(payload).digest())
    try:
        client.put_object(**location, IfNoneMatch='*', Body=payload, ChecksumSHA256=checksum,
                          StorageClass=storage_class, ContentType='application/json',
                          Metadata={'plan-sha256': plan_digest})
    except ClientError as error:
        if not condition_failed(error):
            raise
    metadata = head(client, location)
    verify_archive(metadata, len(payload), checksum, 'FULL_OBJECT')
    require(metadata.get('Metadata', {}).get('plan-sha256') == plan_digest,
            'Document belongs to a different repair plan')


def put_ceph_document(client, location, payload, *, plan_digest, max_bytes):
    checksum = base64_digest(hashlib.sha256(payload).digest())
    try:
        client.put_object(**location, IfNoneMatch='*', Body=payload, ChecksumSHA256=checksum,
                          ContentType='application/json', Metadata={'plan-sha256': plan_digest})
    except ClientError as error:
        if not condition_failed(error):
            raise
    # Ceph accepts the checksum request without returning a provider checksum.
    require(read_document(client, location, max_bytes) == payload,
            'Existing Ceph document differs from the sealed data')


def catalog_location(bucket, batch_id, *, cold=False, receipt=False):
    prefix = PREFIX if cold else HOT_PREFIX
    category = 'receipts' if receipt else 'catalog'
    return {'Bucket': bucket, 'Key': f'{prefix}/{category}/{UUID(batch_id)}.json'}


def transfer_part_size(minimum_part_size, size):
    # Round up to full MiB only when necessary to stay below AWS's part count.
    mib = 2**20
    return max(minimum_part_size, ((size + MAX_PARTS * mib - 1) // (MAX_PARTS * mib)) * mib)


def generation_plan_digest(part_size, identities, canonical_source_keys=()):
    plan = {'part_size': part_size, 'generations': identities}
    if canonical_source_keys:
        plan['canonical_source_keys'] = sorted(canonical_source_keys)
    return sha256(encode(plan))


def verify_catalog(payload, *, archive_bucket, batch_id, plan_digest):
    catalog = json.loads(payload)
    require(isinstance(catalog, dict) and catalog.get('schema_version') == 1 and catalog.get('batch_id') == batch_id
            and catalog.get('archive_bucket') == archive_bucket and catalog.get('plan_sha256') == plan_digest,
            'Catalog identifies a different batch, archive or plan')
    part_size = catalog.get('part_size')
    require(type(part_size) is int and MIN_PART_SIZE <= part_size <= MAX_PART_SIZE, 'Catalog has invalid part size')
    require(isinstance(plan_digest, str) and SHA256.fullmatch(plan_digest), 'Catalog has an invalid plan digest')
    require(isinstance(catalog.get('entries'), list) and catalog['entries'], 'Catalog has no entries')
    canonical_keys = catalog.get('canonical_source_keys', [])
    require(isinstance(canonical_keys, list) and all(isinstance(key, str) for key in canonical_keys)
            and canonical_keys == sorted(set(canonical_keys)), 'Catalog has invalid canonical key choices')
    canonical_keys = set(canonical_keys)
    entries = {}
    for entry in catalog['entries']:
        generation = Generation(**entry['source'])
        generation.source_location
        require(type(generation.size) is int and 0 <= generation.size <= MAX_PARTS * MAX_PART_SIZE
                and (generation.etag or generation.version_id), 'Catalog has invalid source generation')
        expected_key = generation.source_key if generation.source_key in canonical_keys else generation.archive_key
        require(generation.source_key not in entries and entry.get('archive_key') == expected_key,
                'Catalog has a duplicate or incorrect object mapping')
        digest = entry.get('full_sha256')
        require(isinstance(digest, str) and SHA256.fullmatch(digest), 'Catalog has no complete data digest')
        object_part_size = transfer_part_size(part_size, generation.size)
        if generation.size <= object_part_size:
            require(entry.get('checksum_type') == 'FULL_OBJECT'
                    and entry.get('checksum_sha256') == base64_digest(bytes.fromhex(digest)),
                    'Catalog has invalid full-object checksum')
        else:
            part_count = (generation.size + object_part_size - 1) // object_part_size
            checksum = entry.get('checksum_sha256')
            require(entry.get('checksum_type') == 'COMPOSITE' and isinstance(checksum, str)
                    and re.fullmatch(r'[A-Za-z0-9+/]{43}=-' + str(part_count), checksum),
                    'Catalog has invalid multipart checksum')
        entries[generation.source_key] = (generation, entry)
    require(canonical_keys <= entries.keys(), 'Catalog has unmatched canonical key choices')
    return part_size, entries


def verify_catalog_objects(archive, archive_bucket, entries):
    for generation, entry in entries.values():
        metadata = head(archive, {'Bucket': archive_bucket, 'Key': entry['archive_key']})
        verify_archive(metadata, generation.size, entry['checksum_sha256'], entry['checksum_type'], generation.identity)


def call_once(operation, *args, **kwargs):
    return operation(*args, **kwargs)


def seal_recovery_batch(online, archive, hot, *, archive_bucket, catalog_bucket, batch_id,
                        generations, max_bytes, max_objects, part_size=PART_SIZE, storage_class='STANDARD',
                        canonical_source_keys=(), capture=put_generation, retry=call_once):
    batch_id = str(UUID(batch_id))
    require(archive_bucket != catalog_bucket, 'Expected separate archive and live catalog buckets')
    require(storage_class in {'STANDARD', 'DEEP_ARCHIVE'}, 'Unsupported archive storage class')
    planned = sorted(generations, key=lambda generation: generation.source_key)
    require(0 < len(planned) <= max_objects and sum(item.size for item in planned) <= max_bytes,
            'Batch exceeds the approved object or byte bound')
    require(len({item.source_key for item in planned}) == len(planned), 'Multiple generations for one batch key')
    require(MIN_PART_SIZE <= part_size <= MAX_PART_SIZE and
            all(type(item.size) is int and 0 <= item.size <= MAX_PARTS * MAX_PART_SIZE for item in planned),
            'Unsupported multipart shape')
    for generation in planned:
        generation.source_location
    identities = {item.source_key: item.identity for item in planned}
    canonical_keys = frozenset(canonical_source_keys)
    require(canonical_keys <= identities.keys(), 'Canonical option does not identify a reviewed source')
    plan_digest = generation_plan_digest(part_size, identities, canonical_keys)
    hot_location = catalog_location(catalog_bucket, batch_id)
    cold_location = catalog_location(archive_bucket, batch_id, cold=True)
    hot_receipt = catalog_location(catalog_bucket, batch_id, receipt=True)
    cold_receipt = catalog_location(archive_bucket, batch_id, cold=True, receipt=True)

    previous = retry(head, hot, hot_location)
    cold_metadata = retry(head, archive, cold_location)
    if previous is not None:
        require(previous.get('Metadata', {}).get('plan-sha256') == plan_digest,
                'Batch ID is already sealed for a different source plan')
    else:
        require(cold_metadata is None and retry(head, hot, hot_receipt) is None and
                retry(head, archive, cold_receipt) is None, 'Prior batch evidence requires hot catalog recovery')
    if cold_metadata is not None:
        payload = retry(read_document, hot, hot_location, MAX_CATALOG_BYTES)
        verify_archive(cold_metadata, len(payload), base64_digest(hashlib.sha256(payload).digest()), 'FULL_OBJECT')
        require(cold_metadata.get('Metadata', {}).get('plan-sha256') == plan_digest,
                'Archive catalog belongs to a different repair plan')
    else:
        entries = []
        for item in planned:
            archive_key = item.source_key if item.source_key in canonical_keys else item.archive_key
            entries.append(capture(online, archive, archive_bucket, archive_key, item, part_size, storage_class))
        # Stage 4 can decline individual captures. Never publish fewer entries under
        # the original plan. Only a new exact plan may reuse the verified results.
        if any(entry is None for entry in entries):
            raise IncompleteCapture(planned, entries)
        catalog = {'schema_version': 1, 'batch_id': batch_id, 'archive_bucket': archive_bucket,
                   'part_size': part_size, 'plan_sha256': plan_digest, 'entries': entries}
        if canonical_keys:
            catalog['canonical_source_keys'] = sorted(canonical_keys)
        payload = encode(catalog)
    require(len(payload) <= MAX_CATALOG_BYTES, 'Catalog exceeds the supported size')
    actual_part_size, entries = verify_catalog(payload, archive_bucket=archive_bucket, batch_id=batch_id,
                                               plan_digest=plan_digest)
    require(actual_part_size == part_size and
            {item.source_key: item.identity for item, _ in entries.values()} == identities and
            {item.source_key for item, entry in entries.values() if entry['archive_key'] == item.source_key}
            == canonical_keys,
            'Catalog entries disagree with the reviewed plan')
    if cold_metadata is not None:
        retry(verify_catalog_objects, archive, archive_bucket, entries)
    retry(put_ceph_document, hot, hot_location, payload, plan_digest=plan_digest, max_bytes=MAX_CATALOG_BYTES)
    retry(put_document, archive, cold_location, payload, storage_class, plan_digest=plan_digest)

    receipt_payload = encode({'schema_version': 1, 'batch_id': batch_id, 'archive_bucket': archive_bucket,
                              'plan_sha256': plan_digest, 'catalog_sha256': sha256(payload),
                              'hot_catalog': hot_location, 'cold_catalog': cold_location})
    retry(put_document, archive, cold_receipt, receipt_payload, storage_class, plan_digest=plan_digest)
    retry(put_ceph_document, hot, hot_receipt, receipt_payload, plan_digest=plan_digest, max_bytes=MAX_RECEIPT_BYTES)
    return {'hot_receipt': hot_receipt, 'cold_receipt': cold_receipt, 'sha256': sha256(receipt_payload)}


def read_recovery_catalog(archive, hot, *, archive_bucket, catalog_bucket, batch_id, receipt_sha256=None, cold=False):
    batch_id = str(UUID(batch_id))
    require(archive_bucket != catalog_bucket, 'Expected separate archive and live catalog buckets')
    client = archive if cold else hot
    location = catalog_location(archive_bucket if cold else catalog_bucket, batch_id, cold=cold, receipt=True)
    receipt_payload = read_document(client, location, MAX_RECEIPT_BYTES)
    if receipt_sha256 is None:
        require(cold, 'Live recovery receipt requires a pinned SHA-256')
        metadata = head(archive, location)
        require(restore_state(metadata) == 'ready', 'Deep Archive receipt restore is not ready')
        verify_archive(metadata, len(receipt_payload), base64_digest(hashlib.sha256(receipt_payload).digest()),
                       'FULL_OBJECT')
    else:
        digest_matches(receipt_payload, receipt_sha256)
    receipt = json.loads(receipt_payload)
    hot_catalog = catalog_location(catalog_bucket, batch_id)
    cold_catalog = catalog_location(archive_bucket, batch_id, cold=True)
    require(isinstance(receipt, dict) and receipt.get('schema_version') == 1 and receipt.get('batch_id') == batch_id
            and receipt.get('archive_bucket') == archive_bucket and receipt.get('hot_catalog') == hot_catalog
            and receipt.get('cold_catalog') == cold_catalog, 'Receipt points outside the expected archive batch')
    payload = read_document(client, cold_catalog if cold else hot_catalog, MAX_CATALOG_BYTES)
    digest_matches(payload, receipt['catalog_sha256'])
    return verify_catalog(payload, archive_bucket=archive_bucket, batch_id=batch_id,
                          plan_digest=receipt['plan_sha256'])[1]


def restore_state(metadata):
    require(metadata is not None, 'Archive object is missing')
    require(metadata.get('StorageClass') == 'DEEP_ARCHIVE', 'Object has not reached Deep Archive')
    header = metadata.get('Restore', '')
    if re.fullmatch(r'ongoing-request="true"', header):
        return 'pending'
    if re.fullmatch(r'ongoing-request="false", expiry-date="[^"]+"', header):
        return 'ready'
    require(not header, 'Unexpected Deep Archive restore status')
    return 'cold'


def restore_generation(archive, archive_bucket, generation, entry, destination):
    require(entry['archive_key'] in (generation.archive_key, generation.source_key), 'Invalid recovery object mapping')
    metadata = head(archive, {'Bucket': archive_bucket, 'Key': entry['archive_key']})
    verify_archive(metadata, generation.size, entry['checksum_sha256'], entry['checksum_type'], generation.identity)
    require(restore_state(metadata) == 'ready', 'Deep Archive restore is not ready')
    response = archive.get_object(Bucket=archive_bucket, Key=entry['archive_key'])
    with closing(response['Body']) as stream:
        require(response.get('ContentLength') == generation.size, 'Restored object reports a different size')
        digest = hashlib.sha256()
        for data in chunks(stream, generation.size, 1024 * 1024):
            digest.update(data)
            destination.write(data)
        require(digest.hexdigest() == entry['full_sha256'], 'Restored bytes do not match the catalog')


def request_deep_archive_restore(archive, location):
    state = restore_state(head(archive, location))
    if state != 'cold':
        return state
    try:
        archive.restore_object(**location, RestoreRequest={
            'Days': 1, 'GlacierJobParameters': {'Tier': 'Standard'},
        })
    except ClientError as error:
        if error.response.get('Error', {}).get('Code') != 'RestoreAlreadyInProgress':
            raise
    return 'pending'
