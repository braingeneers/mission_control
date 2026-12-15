import gzip
import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path


SCRIPTS = Path(__file__).resolve().parents[1] / "src"
MANIFEST_DATE = "2026-12-09T01-00Z"
VALID_ROW = {
    "Path": "experiment/raw.nwb",
    "Size": 42,
    "ModTime": "2026-12-08T00:00:00.123456789Z",
    "IsDir": False,
}


class InventoryIntegrityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.disk = self.root / "data"
        self.disk.mkdir()
        self.config = self.root / "policy.yaml"
        self.config.write_text("backup:\n  include_paths: ['s3://fixture/online/']\n")
        self.env = {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "LOCAL_SCRATCH_DIR": str(self.disk),
            "DATA_LIFECYCLE_CONFIG_PATH": str(self.config),
            "PRIMARY_INVENTORY_PATH": "s3://fixture/output/",
            "GLACIER_BUCKET": "archive",
            "AWS_INVENTORY_BUCKET": "awsinventory",
            "AWS_INVENTORY_PREFIX": "daily/",
            "GLACIER_PROFILE": "",
            "GLACIER_ENDPOINT": "https://archive.invalid",
            "NRP_ENDPOINT": "https://source.invalid",
            "RCLONE_SHARD_JOBS": "1",
            "RCLONE_LIST_RETRIES": "1",
            "FIXTURE": str(self.root),
        }
        self.write_command("aws", """#!/usr/bin/env python3
import os
import sys
from pathlib import Path

root = Path(os.environ["FIXTURE"])
args = sys.argv[1:]
if "ls" in args:
    print("PRE 2026-12-09T01-00Z/")
    sys.exit(int(os.environ.get("LIST_EXIT", "0")))
src, dst = args[args.index("cp") + 1:args.index("cp") + 3]
if src.startswith("s3://awsinventory/"):
    source = root / src.rsplit("/", 1)[-1]
    Path(dst).write_bytes(source.read_bytes())
    sys.exit(72 if source.name == os.environ.get("FAIL_SHARD") else 0)
if src == "-":
    sys.stdin.buffer.read()
with (root / "publish.log").open("a") as log:
    log.write(dst + "\\n")
sys.exit(int(os.environ.get("PUBLISH_EXIT", "0")))
""")
        self.write_command("rclone", "#!/bin/bash\ncat \"$FIXTURE/listing.txt\"\n")
        self.write_command("sleep", "#!/bin/bash\nexit 0\n")

    def write_command(self, name, contents):
        script = self.bin / name
        script.write_text(contents)
        script.chmod(0o755)

    def stage(self, number, **env):
        target = next(SCRIPTS.glob(f"stage{number}_*.sh"))
        command = ["bash", str(target)]
        if number == 0:
            command = ["bash", "-c", 'source "$1"', "--", str(target)]
        elif number == 1:
            env["LATEST_INVENTORY_MANIFEST_DATE"] = MANIFEST_DATE
        return subprocess.run(
            command, env={**self.env, **env}, text=True, capture_output=True, timeout=30
        )

    def manifest(self, schema="Bucket, Key, Size, LastModifiedDate, StorageClass"):
        entries = []
        for index in range(2):
            name = f"objects-{index}.csv.gz"
            data = gzip.compress(f"archive,fixture/file{index},42,2026-12-08T00:00:00Z,STANDARD\n".encode())
            (self.root / name).write_bytes(data)
            entries.append({"key": f"daily/data/{name}", "size": len(data), "MD5checksum": hashlib.md5(data).hexdigest()})
        manifest = json.dumps({
            "sourceBucket": "archive",
            "destinationBucket": "arn:aws:s3:::awsinventory",
            "fileFormat": "CSV",
            "fileSchema": schema,
            "files": entries,
        }).encode()
        (self.root / "manifest.json").write_bytes(manifest)
        (self.root / "manifest.checksum").write_text(hashlib.md5(manifest).hexdigest())

    def test_manifest_resolution_rejects_output_from_failed_listing(self):
        self.assertEqual(self.stage(0, LATEST_INVENTORY_MANIFEST_DATE="").returncode, 0)
        result = self.stage(0, LIST_EXIT="71", LATEST_INVENTORY_MANIFEST_DATE="")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("complete listing", result.stderr)

    def test_verified_shards_are_assembled_and_published(self):
        self.manifest()
        result = self.stage(1)
        self.assertEqual(result.returncode, 0, result.stderr)
        inventory = self.disk / "glacier_inventory.csv"
        self.assertEqual(len(inventory.read_text().splitlines()), 2)
        self.assertEqual((self.root / "publish.log").read_text(), "s3://fixture/output/glacier_inventory.csv.gz\n")

    def test_archive_input_must_have_complete_verified_evidence(self):
        for fault in ("manifest_digest", "schema", "shard_digest", "shard_exit"):
            with self.subTest(fault=fault):
                self.manifest(schema="Key, Size" if fault == "schema" else
                              "Bucket, Key, Size, LastModifiedDate, StorageClass")
                if fault == "manifest_digest":
                    (self.root / "manifest.checksum").write_text("0" * 32)
                if fault == "shard_digest":
                    shard = self.root / "objects-0.csv.gz"
                    original = shard.read_bytes()
                    shard.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
                env = {"FAIL_SHARD": "objects-0.csv.gz"} if fault == "shard_exit" else {}
                result = self.stage(1, **env)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((self.disk / "glacier_inventory.csv").exists())
                self.assertFalse((self.root / "publish.log").exists())

    def test_source_listing_can_be_empty_and_preserves_timestamp_precision(self):
        for listing in ("[]\n", "[\n" + json.dumps(VALID_ROW) + "\n]\n"):
            with self.subTest(listing=listing):
                (self.root / "listing.txt").write_text(listing)
                result = self.stage(2)
                self.assertEqual(result.returncode, 0, result.stderr)
                expected = "2026-12-08T00:00:00.123456789+00:00,fixture/online/experiment/raw.nwb,42\n"
                self.assertEqual((self.disk / "local_inventory.csv").read_text(), "" if listing.startswith("[]") else expected)

    def test_source_listing_rejects_truncated_and_malformed_displays(self):
        good = json.dumps(VALID_ROW)
        for item in ("", "[\n" + good + "\n",
                     "[\n" + good + ",\n{invalid json}\n]\n",
                     "[\n" + good + ",\n" + json.dumps({**VALID_ROW, "Size": -1}) + "\n]\n"):
            with self.subTest(item=item):
                (self.root / "listing.txt").write_text(item)
                result = self.stage(2)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((self.root / "publish.log").exists())

    def test_empty_relative_path_identifies_the_exact_listed_prefix(self):
        (self.root / "listing.txt").write_text("[\n" + json.dumps({**VALID_ROW, "Path": ""}) + "\n]\n")
        result = self.stage(2)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.disk / "local_inventory.csv").read_text(),
                         "2026-12-08T00:00:00.123456789+00:00,fixture/online/,42\n")

    def test_empty_path_at_bare_bucket_still_reports_a_rejected_row(self):
        self.config.write_text("backup:\n  include_paths: ['s3://fixture/']\n")
        (self.root / "listing.txt").write_text("[\n" + json.dumps({**VALID_ROW, "Path": ""}) + "\n]\n")
        result = self.stage(2)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("missing or invalid path or size", result.stderr)
        self.assertFalse((self.root / "publish.log").exists())

    def test_source_listing_alias_publishes_only_on_success(self):
        (self.root / "listing.txt").write_text("[]\n")
        result = self.stage(2, PUBLISH_EXIT="73")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(len((self.root / "publish.log").read_text().splitlines()), 10)


if __name__ == "__main__":
    unittest.main()
