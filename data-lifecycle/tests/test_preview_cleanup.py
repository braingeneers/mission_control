from __future__ import annotations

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

from archive_generation_coverage import CoverageRecord
from archive_generations import Generation, base64_digest
from cleanup_membership import Member, candidate_identifier, membership_sha256, utc_datetime
from preview_cleanup import (
    ARCHIVE_BUCKET, REPORT_PREFIX, CandidateValidator, StorageReader, ValidationError, maturity_cutoff, preview,
    write_preview,
)

RUN_ID = "50476cfd-1d37-4b10-9a67-d6ea0ab4fff0"
STAMP = datetime(2026, 1, 4, 10, tzinfo=timezone.utc)
SCHEDULED = "2026-01-15T17:00:00Z"
AS_OF = "2026-03-10T16:00:00Z"
CONFIG = {"backup": {"include_paths": ["s3://braingeneers/"], "atomic_directories": ["braingeneers/ephys/*"]},
          "deletion": {"s3_expire_days": 30, "cold_storage_expire_days": 60},
          "cleanup_preview": {"first_monthly_report_date": "2026-01-15"}}


class RecordingStorage:
    def __init__(self):
        self.objects = {}
        self.calls = []
        self.errors = {}

    def __getattr__(self, operation):
        raise AssertionError(f"unexpected storage API call {operation}")

    def head_object(self, Bucket, Key, ChecksumMode=None):
        self.calls.append(("head_object", Bucket, Key))
        if ChecksumMode is not None:
            self.calls.append(("checksum_mode", Bucket, Key, ChecksumMode))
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
        if (Bucket, Key) not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        data = self.objects[Bucket, Key]
        return {**data, "Body": io.BytesIO(data["content"])}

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

    def publish(self, candidates=(), *, generated="2026-01-15T17:30:00Z", published="2026-01-15T17:40:00Z",
                manifest_patch=None, csv_rows=None, omit=None, run_id=RUN_ID):
        report = {"schema_version": 1, "run_id": run_id, "generated_at_utc": generated, "status": "complete",
                  "deletion_enabled": False, "candidate_count": len(candidates), "candidates": candidates}
        report_bytes = json.dumps(report).encode()
        keys = ["candidate_id", "phase", "target_type", "target", "object_count", "effective_last_modified",
                "policy_eligible_at", "membership_sha256", "deletion_enabled"]
        stream = io.StringIO(newline="")
        writer = csv.DictWriter(stream, fieldnames=keys)
        writer.writeheader()
        writer.writerows(candidates if csv_rows is None else csv_rows)
        files = {"cleanup-report.json": report_bytes, "cleanup-candidates.csv": stream.getvalue().encode(),
                 "cleanup-report-slack.txt": b"Notice text and candidate CSV link."}
        root = f"s3://braingeneers/{REPORT_PREFIX}{run_id}/"
        manifest = {"schema_version": 1, "run_id": run_id, "status": "complete", "completed_at_utc": generated,
                    "report_uri": root, "artifacts": {name: root + name for name in files}}
        manifest.update(manifest_patch or {})
        files["completion-manifest.json"] = json.dumps(manifest).encode()
        for name, data in files.items():
            key = "braingeneers", f"{REPORT_PREFIX}{run_id}/{name}"
            if name == omit:
                self.online.objects.pop(key, None)
                continue
            self.online.add(*key, len(data), utc_datetime(published), content=data)

    def evaluate(self, *, as_of=AS_OF, **modes):
        return preview(self.config, "http://storage", as_of=utc_datetime(as_of), make_readers=self.reader_factory, **modes)

    def walk(self, candidates=(), *, as_of=AS_OF, modes=None, **publication):
        self.publish(candidates, **publication)
        return self.evaluate(as_of=as_of, **(modes or {}))

    def add_standard(self, key="personal/files.bin"):
        self.online.add("braingeneers", key, 8)
        self.archive.add(ARCHIVE_BUCKET, f"braingeneers/{key}", 8, STAMP + timedelta(days=1), StorageClass="DEEP_ARCHIVE")
        return make_candidate("s3", "file", f"braingeneers/{key}", [Member(f"braingeneers/{key}", 8, STAMP)], 30)

    def test_december_start_rejects_older_canaries_and_writes_blocked_audit(self):
        config = {**CONFIG, "cleanup_preview": {"first_monthly_report_date": "2026-12-15"}}
        self.config.write_text(yaml.safe_dump(config))
        self.publish(generated="2026-10-15T16:03:00Z", published="2026-10-15T16:05:00Z")
        result, rows = self.evaluate(as_of="2026-12-10T17:00:00Z")
        self.assertEqual((result["status"], rows), ("blocked", []))
        self.assertEqual(result["errors"], ["no completed prior monthly retention report in S3"])
        self.assertEqual(self.online.calls, [("list_objects_v2", "braingeneers", REPORT_PREFIX)])
        self.assertEqual(self.archive.calls, [])
        write_preview(self.temp, result, rows)
        self.assertIn("No operations were proposed", (self.temp / "cleanup-preview.md").read_text())
        self.assertEqual(len((self.temp / "cleanup-operations.csv").read_text().splitlines()), 1)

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
                result, rows = self.walk([good], modes=settings)
                self.assertEqual((result["status"], rows), ("blocked", []))
                self.assertIn("requires dry_run for both", result["errors"][0])
        self.reader_factory.assert_not_called()

    def test_unpublished_ad_hoc_early_and_future_artifacts_do_not_count(self):
        publications = ({"omit": "completion-manifest.json"},
                        {"generated": "2026-01-14T17:30:00Z", "published": "2026-01-14T17:40:00Z"},
                        {"generated": "2026-01-15T16:45:00Z", "published": "2026-01-15T16:50:00Z"},
                        {"generated": "2026-03-15T16:40:00Z", "published": "2026-03-15T16:45:00Z"},
                        {"run_id": "manual-run"})
        for publication in publications:
            with self.subTest(publication=publication):
                self.online.objects.clear()
                result, rows = self.walk(**publication)
                self.assertEqual((result["status"], rows), ("blocked", []))
                self.assertIn("no completed prior monthly retention report", result["errors"][0])
        self.assertEqual(self.archive.calls, [])

    def test_manifest_partial_objects_and_roster_mismatch_block(self):
        good = self.add_standard()
        for changes in ({"manifest_patch": {"status": "partial"}}, {"manifest_patch": {"artifacts": {}}},
                        {"manifest_patch": {"report_uri": "s3://other/report/"}},
                        {"omit": "cleanup-report-slack.txt"}, {"omit": "cleanup-report.json"}, {"csv_rows": []},
                        {"csv_rows": [{**good, "target": "braingeneers/personal/other.bin"}]}):
            with self.subTest(changes=changes):
                result, rows = self.walk([good], **changes)
                self.assertEqual((result["status"], rows), ("blocked", []))
        self.assertEqual(self.archive.calls, [])

    def test_candidate_artifact_rewritten_after_completion_blocks(self):
        good = self.add_standard()
        self.publish([good])
        key = "braingeneers", f"{REPORT_PREFIX}{RUN_ID}/cleanup-candidates.csv"
        self.online.objects[key]["LastModified"] += timedelta(seconds=1)
        result, rows = self.evaluate()
        self.assertEqual((result["status"], rows), ("blocked", []))
        self.assertIn("newer than the completion marker", result["errors"][0])
        self.assertEqual(self.archive.calls, [])

    def test_two_report_cycles_and_delayed_eligibility(self):
        self.assertEqual(maturity_cutoff(datetime.fromisoformat("2026-03-10T16:00:00+00:00")).isoformat(), SCHEDULED.replace("Z", "+00:00"))
        self.assertEqual(maturity_cutoff(datetime.fromisoformat("2027-01-10T17:00:00+00:00")).isoformat(), "2026-11-15T17:00:00+00:00")
        good = self.add_standard()
        result, rows = self.walk([good], as_of="2026-02-10T17:00:00Z")
        self.assertEqual((result["status"], rows), ("no_work", []))
        self.assertEqual(self.archive.calls, [])
        late = make_candidate("s3", "file", good["target"], [], 30, effective=datetime(2026, 2, 13, tzinfo=timezone.utc))
        late["object_count"] = 1
        result, rows = self.walk([late])
        self.assertEqual((result["status"], rows), ("no_work", []))
        self.assertEqual(result["target_outcomes"], {"not_yet_eligible": 1})
        result, rows = self.walk([good], as_of="2026-04-10T16:00:00Z")
        self.assertEqual((result["status"], len(rows)), ("ready", 1))

    def test_published_report_evidence_records_canonical_manifest_and_hashes(self):
        good = self.add_standard()
        result, rows = self.walk([good])
        self.assertEqual((result["status"], len(rows)), ("ready", 1))
        self.assertEqual(result["notice_evidence"], "completed_retention_report_in_s3")
        self.assertEqual(rows[0]["report_run_id"], RUN_ID)
        evidence = result["prior_reports"][0]
        self.assertEqual(evidence["manifest_uri"], f"s3://braingeneers/{REPORT_PREFIX}{RUN_ID}/completion-manifest.json")
        self.assertEqual(evidence["published_at_utc"], "2026-01-15T17:40:00+00:00")
        for field in ("report_sha256", "csv_sha256"):
            self.assertRegex(evidence[field], "^[a-f0-9]{64}$")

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

    def test_managed_notice_verifies_the_exact_current_immutable_copy(self):
        candidate = self.add_standard()
        name = candidate["target"]
        local_key = ("braingeneers", "personal/files.bin")
        self.online.objects[local_key]["ETag"] = '"current-2"'
        generation = Generation.observed(name, self.online.objects[local_key])
        digest = hashlib.sha256(b"12345678").digest()
        checksum = base64_digest(digest)
        proof = CoverageRecord(RUN_ID, "a" * 64, generation, generation.archive_key, digest.hex(),
                               checksum, "FULL_OBJECT")
        # The canonical object is stale, but the verified separate copy is current.
        self.archive.objects[ARCHIVE_BUCKET, name]["ContentLength"] = 6
        self.archive.add(ARCHIVE_BUCKET, generation.archive_key, 8, StorageClass="DEEP_ARCHIVE",
                         ChecksumSHA256=checksum, ChecksumType="FULL_OBJECT",
                         Metadata={"source-generation": generation.identity})
        owned = CandidateValidator(CONFIG, StorageReader(self.online), StorageReader(self.archive),
                                   utc_datetime(AS_OF), [proof])
        outcome, operations = owned.validate(candidate, RUN_ID, {name: proof})
        self.assertEqual(outcome, "verified")
        self.assertEqual([row["key"] for row in operations], ["personal/files.bin"])
        self.assertIn(("checksum_mode", ARCHIVE_BUCKET, generation.archive_key, "ENABLED"), self.archive.calls)
        with self.assertRaisesRegex(ValidationError, "notice does not identify"):
            owned.validate(candidate, RUN_ID)
        # A same-size overwrite within the timestamp's granularity cannot inherit the notice.
        self.online.objects[local_key]["ETag"] = '"replacement-2"'
        with self.assertRaisesRegex(ValidationError, "differs from the noticed copy"):
            owned.validate(candidate, RUN_ID, {name: proof})

    def test_notice_mapping_cannot_bypass_missing_or_corrupt_current_proof(self):
        candidate = self.add_standard()
        name = candidate["target"]
        local_key = ("braingeneers", "personal/files.bin")
        self.online.objects[local_key]["ETag"] = '"current"'
        generation = Generation.observed(name, self.online.objects[local_key])
        digest = hashlib.sha256(b"12345678").digest()
        proof = CoverageRecord(RUN_ID, "a" * 64, generation, generation.archive_key, digest.hex(),
                               base64_digest(digest), "FULL_OBJECT")
        validator = CandidateValidator(CONFIG, StorageReader(self.online), StorageReader(self.archive),
                                       utc_datetime(AS_OF))
        with self.assertRaisesRegex(ValidationError, "no matching committed receipt"):
            validator.validate(candidate, RUN_ID, {name: proof})
        validator = CandidateValidator(CONFIG, StorageReader(self.online), StorageReader(self.archive),
                                       utc_datetime(AS_OF), [proof])
        self.archive.add(ARCHIVE_BUCKET, generation.archive_key, 8, StorageClass="DEEP_ARCHIVE",
                         ChecksumSHA256="wrong", ChecksumType="FULL_OBJECT",
                         Metadata={"source-generation": generation.identity})
        with self.assertRaisesRegex(ValueError, "SHA-256 differs"):
            validator.validate(candidate, RUN_ID, {name: proof})

    def test_latest_backup_issue_blocks_candidate_even_if_canonical_size_matches(self):
        good = self.add_standard()
        validator = CandidateValidator(CONFIG, StorageReader(self.online), StorageReader(self.archive),
                                       utc_datetime(AS_OF), unresolved_keys=[good["target"]])
        with self.assertRaisesRegex(ValidationError, "latest backup verification reports unresolved coverage"):
            validator.validate(good, RUN_ID)
        self.assertEqual(self.archive.calls, [])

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
