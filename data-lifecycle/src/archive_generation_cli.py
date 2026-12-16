"""Seal a reviewed generation batch and verify a source-independent restore."""

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from uuid import UUID

from botocore.exceptions import BotoCoreError, ClientError

from archive_generations import (
    Generation, VerificationError, catalog_location, digest_matches, head,
    read_recovery_catalog, request_deep_archive_restore, require,
    restore_generation, restore_state, seal_recovery_batch,
)
from stage4_process_puts_deletes import get_s3_client, get_source_s3_client


def metadata_locations(args):
    return {
        'receipt': catalog_location(args.archive_bucket, args.batch_id, cold=True, receipt=True),
        'catalog': catalog_location(args.archive_bucket, args.batch_id, cold=True),
    }


def read_cold_catalog(archive, args):
    return read_recovery_catalog(
        archive, None, archive_bucket=args.archive_bucket, catalog_bucket=args.catalog_bucket,
        batch_id=args.batch_id, receipt_sha256=args.receipt_sha256, cold=True,
    )


def selected_archive_entries(archive, args):
    catalog = read_cold_catalog(archive, args)
    if args.source_key is None:
        return catalog.values()
    require(args.source_key in catalog, 'Exact source key is absent from this recovery batch')
    return (catalog[args.source_key],)


def object_locations(archive, args):
    return {
        generation.identity: {'Bucket': args.archive_bucket, 'Key': entry['archive_key']}
        for generation, entry in selected_archive_entries(archive, args)
    }


def restore_status(archive, args):
    locations = metadata_locations(args) if args.kind == 'metadata' else object_locations(archive, args)
    if args.start:
        return {key: request_deep_archive_restore(archive, location) for key, location in locations.items()}
    deadline = time.monotonic() + args.wait_seconds
    while True:
        status = {key: restore_state(head(archive, location)) for key, location in locations.items()}
        if any(state == 'cold' for state in status.values()) or all(state == 'ready' for state in status.values()):
            return status
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return status
        time.sleep(min(remaining, args.poll_seconds))


def seal(archive, args):
    plan_bytes = args.plan.read_bytes()
    digest_matches(plan_bytes, args.plan_sha256)
    plan = json.loads(plan_bytes)
    require(plan.get('schema_version') == 1 and plan.get('batch_id') == args.batch_id
            and plan.get('archive_bucket') == args.archive_bucket and plan.get('catalog_bucket') == args.catalog_bucket,
            'Review plan identifies a different batch or bucket')
    generations = [Generation(**row) for row in plan['generations']]
    total_bytes = sum(item.size for item in generations)
    source = get_source_s3_client()
    receipt = seal_recovery_batch(
        source, archive, source, archive_bucket=args.archive_bucket, catalog_bucket=args.catalog_bucket,
        batch_id=args.batch_id, generations=generations, max_bytes=args.max_bytes,
        max_objects=args.max_objects, storage_class=args.storage_class,
    )
    return {'state': 'sealed', 'object_count': len(generations), 'bytes': total_bytes, **receipt}


def verify_restores(archive, args):
    verified = []
    for generation, entry in selected_archive_entries(archive, args):
        if args.output is None:
            with tempfile.TemporaryFile(dir=args.staging_directory) as staged:
                restore_generation(archive, args.archive_bucket, generation, entry, staged)
        else:
            # Keep partial or corrupt bytes private, and publish the exact
            # verified file atomically without replacing an existing path.
            with tempfile.NamedTemporaryFile(dir=args.output.parent, prefix='.archive-restore-') as staged:
                restore_generation(archive, args.archive_bucket, generation, entry, staged)
                staged.flush()
                os.fsync(staged.fileno())
                os.link(staged.name, args.output)
        verified.append({'generation': generation.identity, 'size': generation.size, 'sha256': entry['full_sha256']})
    return {'state': 'verified', 'objects': verified}


def positive(value):
    integer = int(value)
    if integer <= 0:
        raise argparse.ArgumentTypeError('Expected a positive count')
    return integer


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive-bucket', required=True)
    parser.add_argument('--catalog-bucket', required=True)
    parser.add_argument('--batch-id', required=True, type=lambda value: str(UUID(value)))
    subparsers = parser.add_subparsers(dest='command', required=True)

    seal_parser = subparsers.add_parser('seal')
    seal_parser.add_argument('--plan', type=Path, required=True)
    seal_parser.add_argument('--plan-sha256', required=True)
    seal_parser.add_argument('--max-bytes', type=positive, required=True)
    seal_parser.add_argument('--max-objects', type=positive, required=True)
    seal_parser.add_argument('--storage-class', choices=('STANDARD', 'DEEP_ARCHIVE'), default='STANDARD')

    status_parser = subparsers.add_parser('restore-status')
    status_parser.add_argument('kind', choices=('metadata', 'objects'))
    status_parser.add_argument('--receipt-sha256')
    status_parser.add_argument('--source-key', help='Select one exact bucket/key from the restored catalog')
    wait = status_parser.add_mutually_exclusive_group()
    wait.add_argument('--start', action='store_true')
    wait.add_argument('--wait-seconds', type=positive, default=0)
    status_parser.add_argument('--poll-seconds', type=positive, default=60)

    verify_parser = subparsers.add_parser('verify-restores')
    verify_parser.add_argument('--receipt-sha256')
    verify_parser.add_argument('--source-key', help='Select one exact bucket/key from the restored catalog')
    destination = verify_parser.add_mutually_exclusive_group()
    destination.add_argument('--staging-directory', type=Path)
    destination.add_argument('--output', type=Path, help='Keep one verified object at a new local path')

    args = parser.parse_args()
    if args.command == 'restore-status' and args.kind == 'metadata' and args.source_key is not None:
        parser.error('--source-key requires object restore status')
    if args.command == 'verify-restores' and args.output is not None and args.source_key is None:
        parser.error('--output requires an exact --source-key')
    archive = get_s3_client()
    if args.command == 'seal':
        result = seal(archive, args)
    elif args.command == 'restore-status':
        result = restore_status(archive, args)
    else:
        result = verify_restores(archive, args)

    print(json.dumps({'batch_id': args.batch_id, **result}, sort_keys=True), flush=True)
    if args.command == 'restore-status' and not args.start and set(result.values()) != {'ready'}:
        return 2
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except VerificationError as error:
        print(f'Archive generation verification failed: {error}', file=sys.stderr)
        sys.exit(1)
    except ClientError as error:
        print(f'Archive operation {error.operation_name} failed: {error.response["Error"]["Code"]}',
              file=sys.stderr)
        sys.exit(1)
    except (OSError, ValueError, KeyError, TypeError, BotoCoreError) as error:
        print(f'Archive generation operation failed: {type(error).__name__}', file=sys.stderr)
        sys.exit(1)
