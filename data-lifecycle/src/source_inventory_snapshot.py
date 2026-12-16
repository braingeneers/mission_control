"""Produce the legacy Ceph inventory and its exact source identity projection."""

import argparse
import csv
import gzip
import io
from pathlib import Path
import sys
import tempfile

import yaml
from botocore.exceptions import BotoCoreError, ClientError

from source_inventory_identity import create_source_client, list_inventory


INVENTORY_COLUMNS = ('LastModified', 'BucketKey', 'Size')
IDENTITY_COLUMNS = (*INVENTORY_COLUMNS, 'ETag')


def source_roots(config):
    backup = config.get('backup') if isinstance(config, dict) else None
    paths = backup.get('include_paths') if isinstance(backup, dict) else None
    if not isinstance(paths, list) or not paths:
        raise ValueError('No source inventory prefixes are configured')
    roots = []
    for path in paths:
        if not isinstance(path, str) or not path.startswith('s3://'):
            raise ValueError('Invalid source inventory URI')
        bucket, _, prefix = path[5:].partition('/')
        if not bucket or any(not (c.isascii() and (c.isalnum() or c in '.-')) for c in bucket):
            raise ValueError('Invalid source inventory bucket')
        # An include path describes a bucket or an entire directory prefix.
        # Keep the literal spelling of keys returned beneath that prefix.
        prefix = prefix.removeprefix('/')
        roots.append((bucket, prefix + '/' if prefix and not prefix.endswith('/') else prefix))
    outermost = []
    for bucket, prefix in sorted(set(roots), key=lambda root: f"{root[0]}/{root[1]}"):
        if any(bucket == ancestor_bucket and prefix.startswith(ancestor_prefix)
               for ancestor_bucket, ancestor_prefix in outermost):
            continue
        outermost.append((bucket, prefix))
    return outermost


def write_snapshot(client, roots, inventory, identities):
    legacy_writer = csv.writer(inventory, lineterminator='\n')
    identity_writer = csv.writer(identities, lineterminator='\n')
    identity_writer.writerow(IDENTITY_COLUMNS)
    total = 0
    for bucket, prefix in roots:
        count = 0
        for item in list_inventory(client, bucket=bucket, prefix=prefix):
            raw_key = f"{bucket}/{item['Key']}"
            row = (item['ModTime'], raw_key, item['Size'])
            legacy_writer.writerow(row)
            identity_writer.writerow((*row, item['ETag']))
            count += 1
            if count % 100_000 == 0:
                print(f'Listed {count} source inventory rows for {bucket}/{prefix}.', flush=True)
        total += count
        print(f'Finished source inventory prefix {bucket}/{prefix} with {count} rows.', flush=True)
    return total


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--inventory', type=Path, required=True)
    parser.add_argument('--identities', type=Path, required=True)
    parser.add_argument('--list-attempts', type=int, default=3)
    args = parser.parse_args()
    if args.inventory.parent.resolve() != args.identities.parent.resolve() or args.inventory == args.identities:
        parser.error('Inventory and identity outputs must be distinct files in the same directory')
    if args.list_attempts < 1:
        parser.error('--list-attempts must be at least 1')
    args.inventory.parent.mkdir(parents=True, exist_ok=True)
    with args.config.open(encoding='utf-8') as config:
        roots = source_roots(yaml.safe_load(config))
    client = create_source_client(list_attempts=args.list_attempts)
    with tempfile.TemporaryDirectory(dir=args.inventory.parent) as staging:
        staged = Path(staging)
        inventory = staged / args.inventory.name
        identities = staged / args.identities.name
        with (inventory.open('w', encoding='utf-8', newline='') as plain,
              identities.open('wb') as compressed,
              gzip.GzipFile(fileobj=compressed, mode='wb', filename='', mtime=0) as binary,
              io.TextIOWrapper(binary, encoding='utf-8', newline='') as projection):
            total = write_snapshot(client, roots, plain, projection)
        inventory.replace(args.inventory)
        identities.replace(args.identities)
    print(f'Wrote {total} online inventory rows and source identities.', flush=True)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except ClientError as error:
        print(f"Source inventory request failed: {error.response['Error']['Code']}", file=sys.stderr)
        sys.exit(1)
    except (OSError, ValueError, yaml.YAMLError, BotoCoreError) as error:
        print(f'Source inventory snapshot failed: {type(error).__name__}', file=sys.stderr)
        sys.exit(1)
