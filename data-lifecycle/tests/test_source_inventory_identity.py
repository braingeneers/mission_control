from datetime import datetime, timezone
from pathlib import Path
import sys
import unittest

import boto3
from botocore.stub import Stubber

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from source_inventory_identity import InvalidListing, list_inventory  # noqa: E402


BUCKET = "source-bucket"
PREFIX = "data/"
ETAG = '"d41d8cd98f00b204e9800998ecf8427e-3"'
MODIFIED = datetime(2026, 12, 15, 12, 30, 5, 718000, tzinfo=timezone.utc)


def member(key, size=4, **fields):
    return {"Key": key, "Size": size, "ETag": ETAG, "LastModified": MODIFIED, **fields}


def page(objects=(), *, prefixes=(), next_token=None, **fields):
    response = {
        "Name": BUCKET, "Prefix": PREFIX, "EncodingType": "url", "MaxKeys": 5,
        "KeyCount": len(objects) + len(prefixes), "IsTruncated": next_token is not None,
        "Contents": list(objects), **fields,
    }
    if prefixes:
        response["CommonPrefixes"] = [{"Prefix": child} for child in prefixes]
    if next_token is not None:
        response["NextContinuationToken"] = next_token
    return response


class SourceInventoryIdentityTests(unittest.TestCase):
    def setUp(self):
        self.client = boto3.client(
            "s3", region_name="us-west-2", aws_access_key_id="test",
            aws_secret_access_key="test", endpoint_url="http://localhost.invalid",
        )
        self.stub = Stubber(self.client)
        self.stub.activate()
        self.addCleanup(self.stub.deactivate)

    def add_page(self, response, **params):
        self.stub.add_response("list_objects_v2", response, {
            "Bucket": BUCKET, "Prefix": PREFIX, "EncodingType": "url", "MaxKeys": 5,
            **params,
        })

    def listing(self, **kwargs):
        return list_inventory(self.client, bucket=BUCKET, prefix=PREFIX, page_size=5, **kwargs)

    def test_retains_exact_paths_with_opaque_etag_through_pagination(self):
        token = "opaque+%2Ftoken"
        self.add_page(page((member("data/"), member("data/context%252F%2B+%E2%98%83")), next_token=token))
        self.add_page(page((member("data/folder/", 0), member("data/zero", 0)), ContinuationToken=token),
                      ContinuationToken=token)
        self.assertEqual(list(self.listing()), [
            {"Key": "data/", "Path": "", "Size": 4, "IsDir": False,
             "ModTime": "2026-12-15T12:30:05.718000+00:00", "ETag": ETAG},
            {"Key": "data/context%2F++☃", "Path": "context%2F++☃", "Size": 4, "IsDir": False,
             "ModTime": "2026-12-15T12:30:05.718000+00:00", "ETag": ETAG},
            {"Key": "data/zero", "Path": "zero", "Size": 0, "IsDir": False,
             "ModTime": "2026-12-15T12:30:05.718000+00:00", "ETag": ETAG},
        ])
        self.stub.assert_no_pending_responses()

    def test_depth_one_retains_root_payload_and_validates_folder_counts(self):
        self.add_page(page((member("data/"), member("data/item")), prefixes=("data/sub%20dir/",), Delimiter="/"),
                      Delimiter="/")
        self.assertEqual([row["Key"] for row in self.listing(depth_one=True)], ["data/", "data/item"])

    def test_empty_terminal_page_is_complete(self):
        self.add_page(page())
        self.assertEqual(list(self.listing()), [])

    def test_rejects_truncated_response_without_continuation(self):
        self.add_page(page((member("data/a"),), IsTruncated=True))
        with self.assertRaisesRegex(InvalidListing, "invalid pagination state"):
            list(self.listing())

    def test_rejects_pagination_cycle_before_second_page_leaks(self):
        self.add_page(page((member("data/a"),), next_token="again"))
        self.add_page(
            page((member("data/b"),), next_token="again", ContinuationToken="again"),
            ContinuationToken="again",
        )
        rows = self.listing()
        self.assertEqual(next(rows)["Key"], "data/a")
        with self.assertRaisesRegex(InvalidListing, "page 2: pagination token repeated"):
            next(rows)

    def test_rejects_mismatched_request_echo(self):
        self.add_page(page((member("data/a"),), Prefix="other/"))
        with self.assertRaisesRegex(InvalidListing, "response does not match"):
            list(self.listing())

    def test_rejects_missing_page_row(self):
        self.add_page(page((member("data/a"),), KeyCount=2))
        with self.assertRaisesRegex(InvalidListing, "row count"):
            list(self.listing())

    def test_rejects_out_of_scope_depth_one_record(self):
        self.add_page(page((member("data/dir/item"),), Delimiter="/"), Delimiter="/")
        with self.assertRaisesRegex(InvalidListing, "invalid object key"):
            list(self.listing(depth_one=True))

    def test_rejects_duplicate_across_pages(self):
        self.add_page(page((member("data/a"),), next_token="second"))
        self.add_page(page((member("data/a"),), ContinuationToken="second"), ContinuationToken="second")
        with self.assertRaisesRegex(InvalidListing, "duplicated or out of order"):
            list(self.listing())

    def test_rejects_malformed_or_non_utf8_encoding(self):
        for key in ("data/invalid%F", "data/nonutf8%FF"):
            with self.subTest(key=key):
                self.add_page(page((member(key),)))
                with self.assertRaisesRegex(InvalidListing, "invalid"):
                    list(self.listing())

    def test_rejects_absent_etag_before_emitting_any_page_records(self):
        missing = member("data/b")
        del missing["ETag"]
        self.add_page(page((member("data/a"), missing)))
        with self.assertRaisesRegex(InvalidListing, "invalid object"):
            next(self.listing())


if __name__ == "__main__":
    unittest.main()
