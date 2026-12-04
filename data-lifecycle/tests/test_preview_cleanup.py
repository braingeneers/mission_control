from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import yaml
from botocore.exceptions import ClientError

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from cleanup_membership import Member, candidate_identifier, membership_sha256
from preview_cleanup import ARCHIVE_BUCKET, REPORT_PREFIX, StorageReader, maturity_cutoff, preview, write_preview

RUN_ID = "50476cfd-1d37-4b10-9a67-d6ea0ab4fff0"
SCHEDULE_ID = "1eb9482f-74dc-4998-99e8-dc516801ff15"
STAMP = datetime(2026, 1, 4, 10, tzinfo=timezone.utc)
SCHEDULED = "2026-01-15T17:00:00Z"
AS_OF = "2026-03-10T16:00:00Z"
CONFIG = {"backup": {"include_paths": ["s3://braingeneers/"], "atomic_directories": ["braingeneers/ephys/*"]},
          "deletion": {"s3_expire_days": 30, "cold_storage_expire_days": 60}}


class RecordingStorage:
    def __init__(self):
        self.objects = {}
        self.calls = []
        self.errors = {}

    def __getattr__(self, operation):
        raise AssertionError(f"unexpected storage API call {operation}")

    def head_object(self, Bucket, Key):
        self.calls.append(("head_object", Bucket, Key))
        if (Bucket, Key) in self.errors:
            raise ClientError({"Error": {"Code": self.errors[(Bucket, Key)]}}, "HeadObject")
        if (Bucket, Key) not in self.objects:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        return self.objects[(Bucket, Key)]

    def get_paginator(self, operation):
        if operation != "list_objects_v2":
            raise AssertionError(f"unexpected pagination operation {operation}")
        return self

    def paginate(self, Bucket, Prefix):
        self.calls.append(("list_objects_v2", Bucket, Prefix))
        for (bucket, key), data in sorted(self.objects.items()):
            if bucket == Bucket and key.startswith(Prefix):
                yield {"Contents": [{"Key": key, "Size": data["ContentLength"], **data}]}

    def get_object(self, Bucket, Key):
        self.calls.append(("get_object", Bucket, Key))
        content = self.objects[Bucket, Key]["content"]
        return {"ContentLength": len(content), "Body": io.BytesIO(content)}

    def add(self, bucket, key, size, when=STAMP, **other):
        self.objects[bucket, key] = {"ContentLength": size, "LastModified": when, **other}


def make_candidate(phase, kind, target, members, days, effective=STAMP):
    row = {"phase": phase, "target_type": kind, "target": target, "object_count": len(members),
           "effective_last_modified": effective.isoformat(), "policy_eligible_at": (effective + timedelta(days=days)).isoformat(),
           "deletion_enabled": False, "membership_sha256": membership_sha256(members)}
    row["candidate_id"] = candidate_identifier(row)
    return row


class CleanupPreviewTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.config = self.temp / "policy.yaml"
        self.config.write_text(yaml.safe_dump(CONFIG))
        self.online = RecordingStorage()
        self.archive = RecordingStorage()
        self.reader_factory = Mock(return_value=(StorageReader(self.online), StorageReader(self.archive)))

    def walk(self, candidates=(), *, as_of=AS_OF, patch_notice=None, patch_context=None, csv_rows=None):
        report = {"schema_version": 1, "run_id": RUN_ID, "generated_at_utc": "2026-01-15T17:30:00Z", "status": "complete",
                  "deletion_enabled": False, "candidate_count": len(candidates), "candidates": candidates}
        report_bytes = json.dumps(report).encode()
        keys = ["candidate_id", "phase", "target_type", "target", "object_count", "effective_last_modified",
                "policy_eligible_at", "membership_sha256", "deletion_enabled"]
        stream = io.StringIO(newline="")
        writer = csv.DictWriter(stream, fieldnames=keys)
        writer.writeheader()
        writer.writerows(candidates if csv_rows is None else csv_rows)
        csv_bytes = stream.getvalue().encode()
        for name, data in [("cleanup-report.json", report_bytes), ("cleanup-candidates.csv", csv_bytes)]:
            self.online.objects["braingeneers", f"{REPORT_PREFIX}{RUN_ID}/{name}"] = {"content": data}
        notice = {"run_id": RUN_ID, "schedule_id": SCHEDULE_ID, "scheduled_for": SCHEDULED,
                  "delivered_at": "2026-01-15T17:40:00Z", "channel_id": "C08NSDULLR1", "slack_ts": "1768498800.000001",
                  "report_sha256": hashlib.sha256(report_bytes).hexdigest(), "csv_sha256": hashlib.sha256(csv_bytes).hexdigest()}
        notice.update(patch_notice or {})
        context = {"schema_version": 1, "as_of_utc": as_of, "notices": [notice]}
        context.update(patch_context or {})
        return preview(base64.b64encode(json.dumps(context).encode()).decode(), self.config, "http://storage", self.reader_factory)

    def add_standard(self, key="personal/files.bin"):
        self.online.add("braingeneers", key, 8)
        self.archive.add(ARCHIVE_BUCKET, f"braingeneers/{key}", 8, STAMP + timedelta(days=1), StorageClass="DEEP_ARCHIVE")
        return make_candidate("s3", "file", f"braingeneers/{key}", [Member(f"braingeneers/{key}", 8, STAMP)], 30)

    def test_december_no_notice_fails_before_any_storage_client(self):
        result, rows = self.walk(as_of="2026-12-01T18:00:00Z", patch_context={"notices": []})
        self.assertEqual((result["status"], rows), ("blocked", []))
        self.assertIn("no accepted prior retention notice", result["errors"][0])
        self.reader_factory.assert_not_called()
        write_preview(self.temp, result, rows)
        self.assertIn("No operations were proposed", (self.temp / "cleanup-preview.md").read_text())
        self.assertEqual(len((self.temp / "cleanup-operations.csv").read_text().splitlines()), 1)

    def test_missing_bad_and_future_context_fail_before_storage(self):
        for invalid in ("", "not-base64!!", base64.b64encode(b'{"schema_version":1,"as_of_utc":"2099-01-01T00:00:00Z"}').decode()):
            with self.subTest(invalid=invalid):
                result, rows = preview(invalid, self.config, "http://storage", self.reader_factory)
                self.assertEqual((result["status"], rows), ("blocked", []))
        self.reader_factory.assert_not_called()

    def test_both_modes_default_to_dry_run_and_either_active_mode_blocks(self):
        good = self.add_standard()
        result, rows = self.walk([good])
        self.assertEqual(result["modes"], {"s3": "dry_run", "glacier": "dry_run"})
        self.assertEqual(result["status"], "ready")
        self.assertEqual([row["operation"] for row in rows], ["would_delete_s3"])
        self.reader_factory.reset_mock()
        for settings in ({"s3_mode": "production"}, {"glacier_mode": "production"},
                         {"s3_mode": "DRY_RUN"}, {"glacier_mode": False}):
            with self.subTest(settings=settings):
                result, rows = self.walk([good], patch_context=settings)
                self.assertEqual((result["status"], rows), ("blocked", []))
                self.assertIn("requires dry_run for both", result["errors"][0])
        self.reader_factory.assert_not_called()

    def test_wrong_helpdesk_and_unscheduled_or_late_acceptance_fail(self):
        for invalid in ({"channel_id": "C0BQXR5NQ5D"}, {"scheduled_for": "2026-01-14T17:00:00Z"},
                        {"delivered_at": AS_OF}, {"slack_ts": ""}, {"run_id": 123}):
            with self.subTest(invalid=invalid):
                result, rows = self.walk(patch_notice=invalid)
                self.assertEqual((result["status"], rows), ("blocked", []))
        self.reader_factory.assert_not_called()

    def test_digest_mismatch_and_csv_roster_mismatch_block(self):
        good = self.add_standard()
        for changes in ({"patch_notice": {"report_sha256": "a" * 64}}, {"csv_rows": []},
                        {"csv_rows": [{**good, "target": "braingeneers/personal/other.bin"}]}):
            with self.subTest(changes=changes):
                result, rows = self.walk([good], **changes)
                self.assertEqual((result["status"], rows), ("blocked", []))
        self.assertTrue(all(op == "get_object" for op, _, _ in self.online.calls))

    def test_two_report_cycles_and_delayed_eligibility(self):
        self.assertEqual(maturity_cutoff(datetime.fromisoformat("2026-03-10T16:00:00+00:00")).isoformat(), SCHEDULED.replace("Z", "+00:00"))
        self.assertEqual(maturity_cutoff(datetime.fromisoformat("2027-01-10T17:00:00+00:00")).isoformat(), "2026-11-15T17:00:00+00:00")
        good = self.add_standard()
        result, rows = self.walk([good], as_of="2026-02-10T17:00:00Z")
        self.assertEqual((result["status"], rows), ("no_work", []))
        self.assertTrue(all(op == "get_object" for op, _, _ in self.online.calls))
        late = make_candidate("s3", "file", good["target"], [], 30, effective=datetime(2026, 2, 13, tzinfo=timezone.utc))
        late["object_count"] = 1
        result, rows = self.walk([late])
        self.assertEqual((result["status"], rows), ("no_work", []))
        self.assertEqual(result["target_outcomes"], {"not_yet_eligible": 1})
        result, rows = self.walk([good], as_of="2026-04-10T16:00:00Z")
        self.assertEqual((result["status"], len(rows)), ("ready", 1))

    def test_late_delivery_cannot_start_maturity_in_its_earlier_scheduled_month(self):
        good = self.add_standard()
        late = {"delivered_at": "2026-02-01T20:00:00Z"}
        result, rows = self.walk([good], patch_notice=late)
        self.assertEqual((result["status"], rows), ("no_work", []))
        result, rows = self.walk([good], patch_notice=late, as_of="2026-04-10T16:00:00Z")
        self.assertEqual((result["status"], len(rows)), ("ready", 1))

    def test_required_archive_absence_and_permission_errors_block_entire_batch(self):
        good = self.add_standard()
        bad = self.add_standard("personal/missing.bin")
        missing = ARCHIVE_BUCKET, bad["target"]
        self.archive.objects.pop(missing)
        result, rows = self.walk([good, bad])
        self.assertEqual((result["status"], rows), ("blocked", []))
        self.assertIn("required Glacier copy is missing", result["errors"][0])
        self.archive.errors[missing] = "AccessDenied"
        result, rows = self.walk([bad])
        self.assertEqual((result["status"], rows), ("blocked", []))
        self.assertIn("HeadObject returned AccessDenied", result["errors"][0])

    def test_archive_requires_exact_size_class_and_nonstale_copy(self):
        good = self.add_standard()
        for patch in ({"ContentLength": 7}, {"StorageClass": "STANDARD"}, {"LastModified": STAMP - timedelta(seconds=1)}):
            with self.subTest(patch=patch):
                self.add_standard()
                self.archive.objects[ARCHIVE_BUCKET, good["target"]].update(patch)
                result, rows = self.walk([good])
                self.assertEqual((result["status"], rows), ("blocked", []))
                self.assertIn("unexpected size, tier or age", result["errors"][0])

    def test_atomic_membership_same_size_swap_is_detected_and_neighbor_excluded(self):
        targets = [self.add_standard(f"ephys/run/{name}.bin") for name in ("a", "b")]
        members = [Member(item["target"], 8, STAMP) for item in targets]
        good = make_candidate("s3", "atomic_dataset", "braingeneers/ephys/run/", members, 30)
        self.add_standard("ephys/run-other/other.bin")
        result, rows = self.walk([good])
        self.assertEqual((result["status"], len(rows)), ("ready", 2))
        self.online.objects.pop(("braingeneers", "ephys/run/b.bin"))
        self.add_standard("ephys/run/c.bin")
        result, rows = self.walk([good])
        self.assertEqual((result["status"], rows), ("blocked", []))
        self.assertIn("differ from the noticed membership", result["errors"][0])

    def test_inventory_precision_disagreement_blocks_without_rounding(self):
        good = self.add_standard()
        self.online.objects["braingeneers", "personal/files.bin"]["LastModified"] = STAMP + timedelta(microseconds=500000)
        result, rows = self.walk([good])
        self.assertEqual((result["status"], rows), ("blocked", []))
        self.assertIn("differ from the noticed membership", result["errors"][0])

    def test_ancestor_and_descendant_exclusions_and_live_renewal(self):
        good = self.add_standard()
        for key in ("NOBACKUP", "personal/NOBACKUP"):
            self.online.add("braingeneers", key, 0)
            result, rows = self.walk([good])
            self.assertEqual(result["target_outcomes"], {"excluded_by_nobackup": 1})
            self.online.objects.pop(("braingeneers", key))
        self.online.add("braingeneers", "personal/files.bin.DATA_LIFECYCLE_RETENTION", 0, STAMP + timedelta(days=40))
        result, rows = self.walk([good])
        self.assertEqual((result["status"], rows), ("no_work", []))
        self.assertEqual(result["target_outcomes"], {"renewed_since_notice": 1})
        raw = self.add_standard("ephys/run/a.bin")
        group = make_candidate("s3", "atomic_dataset", "braingeneers/ephys/run/", [Member(raw["target"], 8, STAMP)], 30)
        self.online.add("braingeneers", "ephys/run/deeper/NOBACKUP", 0)
        result, rows = self.walk([group])
        self.assertEqual(result["target_outcomes"], {"excluded_by_nobackup": 1})

    def test_glacier_only_requires_fresh_online_absence(self):
        key = "braingeneers/personal/archive.bin"
        good = make_candidate("glacier", "file", key, [Member(key, 14, STAMP)], 60)
        self.archive.add(ARCHIVE_BUCKET, key, 14, StorageClass="GLACIER")
        result, rows = self.walk([good])
        self.assertEqual((result["status"], rows[0]["operation"]), ("ready", "would_delete_glacier"))
        self.online.add("braingeneers", "personal/archive.bin", 14)
        result, rows = self.walk([good])
        self.assertEqual((result["status"], rows), ("no_work", []))
        self.assertEqual(result["target_outcomes"], {"online_copy_present": 1})
