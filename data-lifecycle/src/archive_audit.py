"""Metadata-only archive verification. These checks never restore or write objects."""

import csv
import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from itertools import islice

from botocore.exceptions import BotoCoreError, ClientError

from lifecycle_controls import is_lifecycle_control_key
from stage4_keys import (
    ARCHIVE_AUDIT_CANDIDATE_FIELDS, ARCHIVE_AUDIT_TAGGED_FIELDS, SOURCE_KEY_ISSUES,
    UNSAFE_KEY, ArchiveAuditExclusions, build_source_lookup_candidates,
    normalize_bucket_object_key,
)
ISSUE_FIELDS = [
    'bucket_key', 'reason', 'source_size', 'archive_size',
    'source_last_modified', 'archive_last_modified',
]


def head_missing_error(error):
    if not isinstance(error, ClientError):
        return False
    return error.response.get('Error', {}).get('Code') in {'404', 'NoSuchKey', 'NotFound'}


def read_head(head, *args):
    try:
        response = head(*args)
    except ClientError as error:
        if head_missing_error(error):
            return 'missing', None
        return 'unreadable', None
    except (BotoCoreError, OSError):
        return 'unreadable', None
    return parse_head(response)


def parse_head(response):
    if not isinstance(response, dict):
        return 'unreadable', None
    size = response.get('ContentLength')
    modified = response.get('LastModified')
    if (
        type(size) is not int or size < 0
        or not isinstance(modified, datetime) or modified.utcoffset() is None
    ):
        return 'unreadable', None
    etag = response.get('ETag')
    version_id = response.get('VersionId')
    return 'present', {
        'size': size,
        'modified': modified.astimezone(timezone.utc),
        'etag': etag if isinstance(etag, str) and etag.strip() else None,
        # S3 can replace the null version of a key on the same path.
        'version_id': version_id if isinstance(version_id, str) and version_id.strip() not in {'', 'null'} else None,
    }


def read_source_head(source_head, bucket_key):
    for candidate in build_source_lookup_candidates(bucket_key):
        state, metadata = read_head(source_head, candidate)
        if state != 'missing':
            return candidate, state, metadata
    return bucket_key, 'missing', None


def audit_result(reason=None, source=None, archive=None):
    return {
        'reason': reason,
        'source_size': source['size'] if source else None,
        'archive_size': archive['size'] if archive else None,
        'source_last_modified': source['modified'].isoformat() if source else None,
        'archive_last_modified': archive['modified'].isoformat() if archive else None,
    }


def compare_observations(source_observation, archive_observation, *, bytes_copied=None, source_after=None):
    _, source_state, source = source_observation
    archive_state, archive = archive_observation
    if source_state != 'present':
        return audit_result(f'source_{source_state}', source, archive)
    if source_after is not None:
        state, observed = source_after
        if state == 'unreadable':
            return audit_result('source_unreadable', source, archive)
        if state != 'present' or observed != source:
            return audit_result('source_changed', observed or source, archive)
    if archive_state != 'present':
        return audit_result(f'archive_{archive_state}', source, archive)
    if source['size'] != archive['size']:
        return audit_result('size_mismatch', source, archive)
    if bytes_copied is not None and bytes_copied != source['size']:
        return audit_result('upload_failed', source, archive)
    if archive['modified'].replace(microsecond=0) < source['modified'].replace(microsecond=0):
        return audit_result('archive_older', source, archive)
    return audit_result(source=source, archive=archive)


def verify_archive_candidate(bucket_key, source_head, archive_head, *, archive_observation=None):
    if UNSAFE_KEY.search(bucket_key):
        return audit_result('source_key_unverifiable')
    source = read_source_head(source_head, bucket_key)
    if source[1] != 'present':
        return compare_observations(source, ('unreadable', None))
    archive = archive_observation or read_head(archive_head, bucket_key)
    result = compare_observations(source, archive)
    if result['reason'] is not None and archive[0] != 'unreadable':
        # Confirm the source observation still holds before attributing this to the archive.
        result = compare_observations(source, archive, source_after=read_head(source_head, source[0]))
    return result


def read_candidates(path, put_keys, exclusions):
    with open(path, encoding='utf8', newline='') as handle:
        reader = csv.DictReader(handle, strict=True)
        if reader.fieldnames not in (ARCHIVE_AUDIT_CANDIDATE_FIELDS, ARCHIVE_AUDIT_TAGGED_FIELDS):
            raise ValueError('invalid archive audit candidate columns')
        seen = set()
        for row in reader:
            key = row.get('bucket_key')
            reason = row.get('source_key_issue', '')
            if (
                None in row or not key or normalize_bucket_object_key(key) != key
                or (reason != '' and reason not in SOURCE_KEY_ISSUES)
                or (reason and key in put_keys)
            ):
                raise ValueError(f'invalid archive audit candidate on row {reader.line_num}')
            if (is_lifecycle_control_key(key) and not reason) or exclusions.matches(key) or key in seen or key in put_keys:
                continue
            seen.add(key)
            yield key, reason


class ArchiveAuditReport:
    def __init__(self, issues_path, summary_path, excluded_uris=()):
        self.issues_path = issues_path
        self.summary_path = summary_path
        self.exclusions = ArchiveAuditExclusions(excluded_uris)
        self.checked = Counter()
        self.reasons = Counter()
        self.handle = None
        self.generation_protection = None

    def __enter__(self):
        self.handle = open(self.issues_path, 'w', encoding='utf8', newline='')
        self.writer = csv.DictWriter(self.handle, fieldnames=ISSUE_FIELDS, lineterminator='\n')
        self.writer.writeheader()
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.handle.close()
        if exc_type is not None:
            return
        issue_count = sum(self.reasons.values())
        summary = {
            'schema_version': 1,
            'status': 'failed' if issue_count else 'passed',
            'method': 'inventory_comparison_and_targeted_head',
            'issue_count': issue_count,
            'candidate_objects_checked': self.checked['candidate'],
            'put_objects_checked': self.checked['put'],
            'excluded_generated_state_uris': list(self.exclusions.uris),
            'excluded_put_failure_count': self.checked['excluded_put_failure'],
            'control_put_failure_count': self.checked['control_put_failure'],
            'checks_without_issues': sum(self.checked.values()) - issue_count,
            'issues_by_reason': dict(sorted(self.reasons.items())),
        }
        if self.generation_protection is not None:
            summary['generation_protection'] = self.generation_protection
        with open(self.summary_path, 'w', encoding='utf8') as handle:
            json.dump(summary, handle, indent=2)
            handle.write('\n')
        print(f"Archive metadata audit {summary['status']}: {issue_count} issue(s), "
              f"{sum(self.checked.values())} targeted key(s) checked", flush=True)

    def record(self, bucket_key, result, origin):
        self.checked[origin] += 1
        reason = result['reason']
        if reason is not None:
            self.reasons[reason] += 1
            self.writer.writerow({'bucket_key': bucket_key, **result})

    def verify_candidates(self, path, put_keys, source_head, archive_head, *, workers, pending_limit,
                          generation_check=None):
        candidates = read_candidates(path, put_keys, self.exclusions)

        def check(key):
            if generation_check is not None:
                generation_result = generation_check(key)
                if generation_result is not None:
                    return generation_result
            return verify_archive_candidate(key, source_head, archive_head)

        with ThreadPoolExecutor(max_workers=workers) as executor:
            while batch := list(islice(candidates, pending_limit)):
                futures = [
                    executor.submit(check, key)
                    if not reason else None
                    for key, reason in batch
                ]
                for (key, reason), future in zip(batch, futures):
                    result = future.result() if future is not None else audit_result(reason)
                    self.record(key, result, 'candidate')
