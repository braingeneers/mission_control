"""List Ceph inventory rows with their opaque S3 generation validators.

The pinned rclone S3 backend keeps MD5-like ETags and drops multipart
ETags from its listing output. Read the ETag included in ListObjectsV2
alongside the same key, size, and timestamp without per-object HEADs.
"""

import argparse
from datetime import datetime, timezone
import json
import os
import re
import sys
from urllib.parse import unquote, urlsplit

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError


MALFORMED_ESCAPE = re.compile(r"%(?![0-9a-fA-F]{2})")
OPAQUE_ETAG = re.compile(r'"[\x21\x23-\x7e\x80-\xff]+"')


class InvalidListing(ValueError):
    """The provider did not return a complete, unambiguous listing."""


def decode_list_field(value, name):
    # EncodingType is explicit, so botocore hands us the encoded field.
    # A plus is a key character, and only one decoding pass is valid.
    if not isinstance(value, str) or MALFORMED_ESCAPE.search(value):
        raise InvalidListing(f"invalid URL-encoded {name}")
    try:
        decoded = unquote(value, encoding="utf-8", errors="strict")
        decoded.encode("utf-8", errors="strict")
    except UnicodeError as error:
        raise InvalidListing(f"invalid UTF-8 in {name}") from error
    return decoded


def validate_page(response, *, bucket, prefix, depth_one, page_size, token):
    delimiter = "/" if depth_one else ""
    if (
        response.get("Name") != bucket
        or response.get("EncodingType") != "url"
        or decode_list_field(response.get("Prefix", ""), "prefix") != prefix
        or decode_list_field(response.get("Delimiter", ""), "delimiter") != delimiter
        or response.get("ContinuationToken") != token
        or response.get("MaxKeys") != page_size
    ):
        raise InvalidListing("listing response does not match its request")
    objects = response.get("Contents", [])
    prefixes = response.get("CommonPrefixes", [])
    count = response.get("KeyCount")
    if (
        not isinstance(objects, list)
        or not isinstance(prefixes, list)
        or (prefixes and not depth_one)
        or type(count) is not int
        or count != len(objects) + len(prefixes)
        or count > page_size
    ):
        raise InvalidListing("listing row count does not match its declared key count")

    for entry in prefixes:
        if not isinstance(entry, dict):
            raise InvalidListing("invalid common prefix")
        child = decode_list_field(entry.get("Prefix"), "common prefix")
        remainder = child[len(prefix):]
        if not child.startswith(prefix) or not remainder.endswith("/") or "/" in remainder[:-1]:
            raise InvalidListing("common prefix is outside the requested depth")

    truncated = response.get("IsTruncated")
    next_token = response.get("NextContinuationToken")
    if (
        type(truncated) is not bool
        or (truncated and (not isinstance(next_token, str) or not next_token or not count))
        or (not truncated and next_token is not None)
    ):
        raise InvalidListing("invalid pagination state")
    return objects, next_token


def normalize_object(item, *, prefix, depth_one):
    if not isinstance(item, dict):
        raise InvalidListing("invalid object record")
    key = decode_list_field(item.get("Key"), "key")
    size = item.get("Size")
    modified = item.get("LastModified")
    etag = item.get("ETag")
    if (
        not key or not key.startswith(prefix)
        or (depth_one and "/" in key[len(prefix):])
        or type(size) is not int or size < 0
        or not isinstance(modified, datetime) or modified.utcoffset() is None
        or not isinstance(etag, str) or not OPAQUE_ETAG.fullmatch(etag)
    ):
        raise InvalidListing("invalid object key, size, timestamp or ETag")
    return {
        "Path": key[len(prefix):],
        "Key": key,
        "ModTime": modified.astimezone(timezone.utc).isoformat(),
        "Size": size,
        "IsDir": False,
        "ETag": etag,
    }


def list_inventory(client, *, bucket, prefix="", depth_one=False, page_size=1000):
    """Yield validated NDJSON-ready records. Commit the output only at EOF."""
    if not 1 <= page_size <= 1000:
        raise ValueError("listing page size must be between 1 and 1000")
    request = {"Bucket": bucket, "Prefix": prefix, "MaxKeys": page_size, "EncodingType": "url"}
    if depth_one:
        request["Delimiter"] = "/"
    seen_tokens = set()
    previous_key = None
    page_number = 0
    while True:
        page_number += 1
        response = client.list_objects_v2(**request)
        try:
            objects, next_token = validate_page(
                response, bucket=bucket, prefix=prefix, depth_one=depth_one,
                page_size=page_size, token=request.get("ContinuationToken"),
            )
            if next_token is not None and next_token in seen_tokens:
                raise InvalidListing("pagination token repeated")
            page = []
            for item in objects:
                record = normalize_object(item, prefix=prefix, depth_one=depth_one)
                key = record["Key"]
                if previous_key is not None and key <= previous_key:
                    raise InvalidListing("object keys are duplicated or out of order")
                previous_key = key
                # Empty prefix placeholders are directory markers. A nonempty
                # key ending in slash is data, including Path="" at this prefix.
                if record["Size"] or not key.endswith("/"):
                    page.append(record)
        except InvalidListing as error:
            raise InvalidListing(f"page {page_number}: {error}") from error

        yield from page
        if next_token is None:
            return
        seen_tokens.add(next_token)
        request["ContinuationToken"] = next_token


def create_source_client(endpoint=None, *, list_attempts=6):
    endpoint = endpoint or os.environ.get("NRP_ENDPOINT") or os.environ.get("ENDPOINT")
    parsed = urlsplit(endpoint or "")
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Set NRP_ENDPOINT to the Ceph S3 endpoint")
    return boto3.client(
        "s3", endpoint_url=endpoint,
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            retries={"total_max_attempts": list_attempts, "mode": "standard"},
        ),
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--prefix", default="")
    parser.add_argument("--mode", choices=("recursive", "max-depth-1"), required=True)
    parser.add_argument("--page-size", type=int, default=1000)
    parser.add_argument("--endpoint", default=os.environ.get("NRP_ENDPOINT"))
    args = parser.parse_args(argv)
    if not 1 <= args.page_size <= 1000:
        parser.error("--page-size must be between 1 and 1000")
    try:
        client = create_source_client(args.endpoint)
        for record in list_inventory(
            client, bucket=args.bucket, prefix=args.prefix,
            depth_one=args.mode == "max-depth-1", page_size=args.page_size,
        ):
            print(json.dumps(record, ensure_ascii=True))
    except ValueError as error:
        print(f"Source inventory listing failed: {error}", file=sys.stderr)
        return 1
    except ClientError as error:
        print(f"Source inventory request failed: {error.response['Error']['Code']}", file=sys.stderr)
        return 1
    except BotoCoreError as error:
        print(f"Source inventory request failed: {type(error).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
