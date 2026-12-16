"""Stream source identity snapshots without advancing the legacy baseline."""

from contextlib import contextmanager
import csv
from dataclasses import dataclass
from datetime import datetime, timezone
import gzip
import hashlib
from heapq import merge
from pathlib import Path

from lifecycle_constants import ARCHIVE_GENERATION_CATALOG_KEY_PREFIX
from source_inventory_identity import OPAQUE_ETAG
from source_inventory_snapshot import IDENTITY_COLUMNS


@dataclass(frozen=True)
class SourceIdentity:
    key: str
    last_modified: str
    size: int
    etag: str

    @property
    def modified_second(self):
        observed = datetime.fromisoformat(self.last_modified)
        return observed.astimezone(timezone.utc).replace(microsecond=0).isoformat()

    def matches_generation(self, generation):
        source_time = datetime.fromisoformat(generation.last_modified)
        return (self.key == generation.source_key and self.size == generation.size and self.etag == generation.etag
                and self.modified_second == source_time.astimezone(timezone.utc).replace(microsecond=0).isoformat())


@contextmanager
def open_source_identities(path, *, inventory=None):
    with gzip.open(path, 'rt', encoding='utf-8', newline='') as stream:
        reader = csv.DictReader(stream, strict=True)
        if tuple(reader.fieldnames or ()) != IDENTITY_COLUMNS:
            raise ValueError('Unsupported source identity inventory header')
        if inventory is None:
            yield parse_source_identities(reader)
        else:
            with open(inventory, encoding='utf-8', newline='') as legacy:
                yield parse_source_identities(matched_source_rows(reader, csv.reader(legacy, strict=True)))


def parse_source_identities(reader):
    previous_key = ''
    for line_number, row in enumerate(reader, 2):
        if None in row or any(value is None for value in row.values()):
            raise ValueError(f'Malformed source inventory row {line_number}')
        key = row['BucketKey']
        bucket, _, object_key = key.partition('/')
        if not bucket or not object_key or key <= previous_key:
            raise ValueError(f'Unordered or duplicate source key in inventory row {line_number}')
        previous_key = key
        try:
            size = int(row['Size'])
            observed = datetime.fromisoformat(row['LastModified'])
        except ValueError as error:
            raise ValueError(f'Malformed source size or timestamp in inventory row {line_number}') from error
        if size < 0 or observed.utcoffset() is None or not OPAQUE_ETAG.fullmatch(row['ETag']):
            raise ValueError(f'Malformed source size, timestamp or ETag in inventory row {line_number}')
        if key.startswith(ARCHIVE_GENERATION_CATALOG_KEY_PREFIX):
            continue
        yield SourceIdentity(key, observed.astimezone(timezone.utc).isoformat(), size, row['ETag'])


def file_sha256(path: Path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def changed_source_identities(baseline, current):
    """Yield new and changed identities against the immutable legacy baseline.

    Fully consume both snapshots before treating the result as authoritative.
    A failed run's unverified source identity never updates this baseline.
    """
    old = next(baseline, None)
    for source in current:
        while old is not None and old.key < source.key:
            old = next(baseline, None)
        if old is None or old.key != source.key:
            yield 'new', source
        elif old != source:
            yield 'changed', source

    # A corrupt gzip trailer or invalid final old row must fail even when
    # every current key sorted ahead of it or the current inventory is empty.
    for _ in baseline:
        pass


GENERATION_PLAN_FIELDS = ('bucket_key', 'last_modified', 'size', 'etag', 'change')


def matched_source_rows(identities, inventory):
    """Bind the identity sidecar to every exact row in the ordinary inventory."""
    for row in identities:
        legacy = next(inventory, None)
        if legacy != [row[name] for name in IDENTITY_COLUMNS if name != 'ETag']:
            raise ValueError('Source identities do not match the ordinary inventory')
        yield row
    if next(inventory, None) is not None:
        raise ValueError('Source identity inventory ended before the ordinary inventory')


def track_populated_prefixes(identities, empty_prefixes):
    for source in identities:
        if empty_prefixes:
            prefix = next((item for item in empty_prefixes if source.key.startswith(item)), None)
            if prefix is not None:
                empty_prefixes.remove(prefix)
        yield source


def write_generation_plan(path, *, baseline, baseline_sha256, current, inventory, eligible, repair=(),
                          source_prefixes=()):
    """Plan future source versions while preserving the original legacy enrollment."""
    baseline = Path(baseline)
    path = Path(path)
    if file_sha256(baseline) != baseline_sha256:
        raise ValueError('Legacy source identity baseline SHA-256 differs from its pinned digest')
    selected_repairs = {item.key: item for item in repair}
    if any(not eligible(key) for key in selected_repairs):
        raise ValueError('Reviewed repair plan contains a key outside the current allowed backup scope')
    empty_at_enrollment = set(source_prefixes)
    empty_now = set(source_prefixes)
    planned = {}
    with (open_source_identities(baseline) as previous,
          open_source_identities(current, inventory=inventory) as observed,
          path.open('w', encoding='utf-8', newline='') as output):
        writer = csv.writer(output, lineterminator='\n')
        writer.writerow(GENERATION_PLAN_FIELDS)
        enrolled = track_populated_prefixes(previous, empty_at_enrollment)
        present = track_populated_prefixes(observed, empty_now)
        changed = ((change, source) for change, source in changed_source_identities(enrolled, present)
                   if source.key not in selected_repairs and eligible(source.key))
        reviewed = (('repair', source) for source in selected_repairs.values())
        for change, source in merge(changed, reviewed, key=lambda item: item[1].key):
            writer.writerow((source.key, source.last_modified, source.size, source.etag, change))
            planned[source.key] = source.size
    unexpectedly_empty = sorted(empty_now - empty_at_enrollment)
    if unexpectedly_empty:
        raise ValueError(f'Enrolled source prefixes have no objects in the current inventory: {unexpectedly_empty}')
    return planned


def load_generation_plan(path):
    """Read the exact source identities the worker is allowed to protect."""
    with open(path, encoding='utf-8', newline='') as stream:
        reader = csv.DictReader(stream, strict=True)
        if tuple(reader.fieldnames or ()) != GENERATION_PLAN_FIELDS:
            raise ValueError('Unexpected generation plan header')
        planned = {}
        previous = ''
        for row in reader:
            if None in row or any(value is None for value in row.values()):
                raise ValueError('Malformed generation plan row')
            key = row['bucket_key']
            bucket, _, object_key = key.partition('/')
            size = int(row['size'])
            observed = datetime.fromisoformat(row['last_modified'])
            if (not bucket or not object_key or key <= previous or size < 0 or observed.utcoffset() is None
                    or not OPAQUE_ETAG.fullmatch(row['etag']) or row['change'] not in ('new', 'changed', 'repair')):
                raise ValueError('Invalid generation plan row')
            planned[key] = (row['change'], SourceIdentity(key, row['last_modified'], size, row['etag']))
            previous = key
    return planned


def load_reviewed_repairs(path, *, digest, max_bytes):
    path = Path(path)
    if path.stat().st_size > 128 * 2**20 or file_sha256(path) != digest:
        raise ValueError('Reviewed repair plan is oversized or differs from its pinned SHA-256')
    rows = load_generation_plan(path)
    if not rows or any(change != 'repair' for change, _ in rows.values()):
        raise ValueError('Reviewed repair plan must contain only exact repair identities')
    if sum(identity.size for _, identity in rows.values()) > max_bytes:
        raise ValueError('Reviewed repair plan exceeds its authorized source byte ceiling')
    return tuple(identity for _, identity in rows.values())
