#!/usr/bin/env python3
"""Validate retention cleanup and publish a preview plan. No storage mutation is implemented."""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import io
import json
import os
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

import boto3
import yaml
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from cleanup_membership import Member, candidate_identifier, membership_sha256, utc_datetime
from lifecycle_controls import (
    NOBACKUP_MARKER_NAME,
    atomic_group_for_key,
    atomic_retention_marker,
    file_retention_marker,
    is_lifecycle_control_key,
    is_nobackup_marker,
)
from stage4_keys import normalize_bucket_object_key

REPORT_BUCKET = "braingeneers"
REPORT_PREFIX = "services/data-lifecycle/cleanup-reports/"
ARCHIVE_BUCKET = "braingeneers-backups-glacier"
ARCHIVE_CLASSES = {"GLACIER", "DEEP_ARCHIVE"}
HELPDESK_CHANNEL = "C08NSDULLR1"
PACIFIC = ZoneInfo("America/Los_Angeles")
MAX_REPORT_BYTES = 64 * 1024 * 1024
READ_WORKERS = 8
DIGEST = re.compile(r"[a-f0-9]{64}\Z")
UNSAFE_KEY = re.compile(r"[\x00-\x1f\x7f]")


class ValidationError(ValueError):
    """A required piece of evidence was unavailable or disagreed with live data."""


@dataclass(frozen=True)
class Notice:
    run_id: str
    scheduled: datetime
    accepted: datetime
    report_sha256: str
    csv_sha256: str
    slack_ts: str


class StorageReader:
    """Expose only the specific storage reads that the preview needs."""

    def __init__(self, client):
        self._client = client

    def head(self, bucket: str, key: str) -> dict | None:
        try:
            return self._client.head_object(Bucket=bucket, Key=key)
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") in {"404", "NoSuchKey", "NotFound"}:
                return None
            raise

    def list(self, bucket: str, prefix: str):
        for page in self._client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
            yield from page.get("Contents", ())

    def report_file(self, run_id: str, filename: str, digest: str) -> bytes:
        if not DIGEST.fullmatch(digest):
            raise ValidationError(f"invalid {filename} digest for notice run {run_id}")
        key = f"{REPORT_PREFIX}{run_id}/{filename}"
        response = self._client.get_object(Bucket=REPORT_BUCKET, Key=key)
        with response["Body"] as body:
            if not 0 <= response["ContentLength"] <= MAX_REPORT_BYTES:
                raise ValidationError(f"{filename} exceeds the preview read limit for notice run {run_id}")
            data = body.read(MAX_REPORT_BYTES + 1)
        if len(data) != response["ContentLength"] or hashlib.sha256(data).hexdigest() != digest:
            raise ValidationError(f"{filename} digest does not match accepted Slack notice for run {run_id}")
        return data


def build_readers(nrp_endpoint: str) -> tuple[StorageReader, StorageReader]:
    retries = {"mode": "standard", "max_attempts": 5}
    online = boto3.client(
        "s3", endpoint_url=nrp_endpoint,
        config=Config(retries=retries, max_pool_connections=READ_WORKERS, s3={"addressing_style": "path"}),
    )
    profile = os.getenv("GLACIER_PROFILE", "aws-braingeneers-backups")
    archive = boto3.Session(profile_name=profile or None).client(
        "s3", region_name="us-west-2", config=Config(retries=retries, max_pool_connections=READ_WORKERS),
    )
    return StorageReader(online), StorageReader(archive)


def validate_context(encoded: str) -> tuple[datetime, dict, list[Notice]]:
    if not encoded:
        raise ValidationError("trusted cleanup launch context is missing")
    context = json.loads(base64.b64decode(encoded, validate=True))
    if context["schema_version"] != 1:
        raise ValidationError("unsupported cleanup launch context version")
    modes = {tier: context.get(f"{tier}_mode", "dry_run") for tier in ("s3", "glacier")}
    if any(value != "dry_run" for value in modes.values()):
        raise ValidationError("this release requires dry_run for both S3 and Glacier")
    as_of = utc_datetime(context["as_of_utc"])
    if as_of > datetime.now(timezone.utc):
        raise ValidationError("cleanup launch context is dated in the future")
    notices = {}
    for row in context["notices"]:
        run_id = str(UUID(str(row["run_id"])))
        UUID(str(row["schedule_id"]))
        scheduled = utc_datetime(row["scheduled_for"])
        accepted = utc_datetime(row["delivered_at"])
        local = scheduled.astimezone(PACIFIC)
        if (
            row["channel_id"] != HELPDESK_CHANNEL
            or not re.fullmatch(r"\d{10,}\.\d{6}", row["slack_ts"])
            or (local.day, local.hour, local.minute, local.second, local.microsecond) != (15, 9, 0, 0, 0)
            or not scheduled <= accepted < as_of
            or run_id in notices
        ):
            raise ValidationError(f"invalid accepted helpdesk notice evidence for run {run_id}")
        notices[run_id] = Notice(run_id, scheduled, accepted, row["report_sha256"], row["csv_sha256"], row["slack_ts"])
    return as_of, modes, sorted(notices.values(), key=lambda item: (item.scheduled, item.run_id))


def maturity_cutoff(as_of: datetime) -> datetime:
    local = as_of.astimezone(PACIFIC)
    year, month = divmod(local.year * 12 + local.month - 3, 12)
    return datetime(year, month + 1, 15, 9, tzinfo=PACIFIC).astimezone(timezone.utc)


def load_candidates(online: StorageReader, notice: Notice) -> list[dict]:
    report = json.loads(online.report_file(notice.run_id, "cleanup-report.json", notice.report_sha256))
    csv_data = online.report_file(notice.run_id, "cleanup-candidates.csv", notice.csv_sha256)
    fields = (
        "candidate_id", "phase", "target_type", "target", "object_count",
        "effective_last_modified", "policy_eligible_at", "membership_sha256",
    )
    reader = csv.DictReader(io.StringIO(csv_data.decode("utf-8"), newline=""), strict=True)
    if reader.fieldnames is None or not set(fields).issubset(reader.fieldnames):
        raise ValidationError(f"invalid announced CSV columns for run {notice.run_id}")
    rows = list(reader)
    candidates = report["candidates"]
    if (
        report["schema_version"] != 1 or report["run_id"] != notice.run_id
        or report["status"] != "complete" or report["deletion_enabled"] is not False
        or not notice.scheduled <= utc_datetime(report["generated_at_utc"]) <= notice.accepted
        or report["candidate_count"] != len(candidates) or len(rows) != len(candidates)
    ):
        raise ValidationError(f"invalid report or incomplete notice roster for run {notice.run_id}")
    seen = set()
    for candidate, row in zip(candidates, rows):
        if (
            candidate["candidate_id"] != candidate_identifier(candidate)
            or (candidate["phase"], candidate["target"]) in seen
            or candidate["deletion_enabled"] is not False
            or any(row[field] != ("" if candidate[field] is None else str(candidate[field])) for field in fields)
        ):
            raise ValidationError(f"report does not agree with the announced CSV for run {notice.run_id}")
        seen.add((candidate["phase"], candidate["target"]))
    return candidates


def member(key: str, length: int, modified: datetime) -> Member:
    if type(length) is not int or length < 0 or UNSAFE_KEY.search(key) or normalize_bucket_object_key(key) != key:
        raise ValidationError("invalid or ambiguous live object metadata")
    return Member(key, length, utc_datetime(modified))


def head_member(full_key: str, response: dict) -> Member:
    return member(full_key, response["ContentLength"], response["LastModified"])


def listed_members(reader: StorageReader, bucket: str, prefix: str, *, archive: bool = False) -> tuple[dict, list]:
    members = {}
    controls = []
    for row in reader.list(bucket, prefix):
        key = row["Key"]
        if not key.startswith(prefix):
            raise ValidationError("storage listing escaped the requested dataset prefix")
        full_key = key if archive else f"{bucket}/{key}"
        if key.endswith("/") and row["Size"] == 0:
            continue
        item = member(full_key, row["Size"], row["LastModified"])
        if is_lifecycle_control_key(full_key):
            controls.append(item)
            continue
        if full_key in members:
            raise ValidationError("storage listing returned duplicates for a dataset")
        if archive and row.get("StorageClass") not in ARCHIVE_CLASSES:
            raise ValidationError(f"unexpected storage class for {full_key}")
        members[full_key] = item
    return members, controls


def ancestors(key: str):
    yield NOBACKUP_MARKER_NAME
    parts = key.rstrip("/").split("/")
    for end in range(1, len(parts)):
        yield f"{'/'.join(parts[:end])}/{NOBACKUP_MARKER_NAME}"


class CandidateValidator:
    def __init__(self, config: dict, online: StorageReader, archive: StorageReader, as_of: datetime):
        self.atomic = config["backup"]["atomic_directories"]
        self.allowed = tuple(path.removeprefix("s3://") for path in config["backup"]["include_paths"])
        self.ages = {"s3": int(config["deletion"]["s3_expire_days"]), "glacier": int(config["deletion"]["cold_storage_expire_days"])}
        self.online = online
        self.archive = archive
        self.as_of = as_of
        self.marker = lru_cache(maxsize=32768)(self._marker)

    def _marker(self, bucket: str, key: str) -> Member | None:
        response = self.online.head(bucket, key)
        if response is None:
            return None
        found = head_member(f"{bucket}/{key}", response)
        if found.size != 0:
            raise ValidationError(f"nonzero lifecycle control object {found.key}")
        return found

    def validate(self, candidate: dict, notice: Notice) -> tuple[str, list[dict]]:
        phase, target, kind = (candidate[key] for key in ("phase", "target", "target_type"))
        eligible = utc_datetime(candidate["policy_eligible_at"])
        effective = utc_datetime(candidate["effective_last_modified"])
        scope = atomic_group_for_key(target, self.atomic)
        if (
            phase not in self.ages or normalize_bucket_object_key(target) != target
            or not target.startswith(self.allowed) or is_lifecycle_control_key(target) or UNSAFE_KEY.search(target)
            or (kind == "atomic_dataset" and (not target.endswith("/") or scope != target))
            or (kind == "file" and (target.endswith("/") or scope is not None))
            or kind not in {"atomic_dataset", "file"}
            or type(candidate["object_count"]) is not int or candidate["object_count"] < 1
        ):
            raise ValidationError("candidate is outside the allowed storage and atomic dataset policy")
        if eligible > self.as_of or effective + timedelta(days=self.ages[phase]) > self.as_of:
            return "not_yet_eligible", []
        if eligible != effective + timedelta(days=self.ages[phase]):
            raise ValidationError("current retention policy does not match the accepted notice")
        proof = candidate["membership_sha256"]
        if not isinstance(proof, str) or not DIGEST.fullmatch(proof):
            raise ValidationError("notice does not identify exact object membership")
        bucket, key = target.split("/", 1)
        if any(self.marker(bucket, mark) for mark in ancestors(key)):
            return "excluded_by_nobackup", []

        if kind == "atomic_dataset":
            current_online, controls = listed_members(self.online, bucket, key)
            if any(control.size != 0 for control in controls):
                raise ValidationError("nonzero lifecycle control inside dataset")
            if any(is_nobackup_marker(control.key) for control in controls):
                return "excluded_by_nobackup", []
            if phase == "glacier" and current_online:
                return "online_copy_present", []
            if phase == "s3":
                members = current_online
            else:
                members, _ = listed_members(self.archive, ARCHIVE_BUCKET, target, archive=True)
            marker_keys = {atomic_retention_marker(target), *(file_retention_marker(name) for name in members)}
            marker_times = [control.modified for control in controls if control.key in marker_keys]
        else:
            local = self.online.head(bucket, key)
            if phase == "glacier" and local is not None:
                return "online_copy_present", []
            source = local if phase == "s3" else self.archive.head(ARCHIVE_BUCKET, target)
            if source and phase == "glacier" and source.get("StorageClass") not in ARCHIVE_CLASSES:
                raise ValidationError("archive-only candidate has unexpected storage class")
            members = {target: head_member(target, source)} if source is not None else {}
            marker = self.marker(bucket, file_retention_marker(key))
            marker_times = [marker.modified] if marker is not None else []
        if not members:
            return "already_absent", []
        if any(when > effective for when in marker_times):
            return "renewed_since_notice", []
        if len(members) != candidate["object_count"] or membership_sha256(members.values()) != proof:
            raise ValidationError("live keys, sizes or timestamps differ from the noticed membership")
        if max([item.modified for item in members.values()] + marker_times) != effective:
            raise ValidationError("live effective retention timestamp differs from the notice")

        operations = []
        for name, info in sorted(members.items()):
            if phase == "s3":
                archived = self.archive.head(ARCHIVE_BUCKET, name)
                if archived is None:
                    raise ValidationError(f"required Glacier copy is missing for {name}")
                if (
                    archived.get("StorageClass") not in ARCHIVE_CLASSES
                    or archived["ContentLength"] != info.size
                    or utc_datetime(archived["LastModified"]) < info.modified
                ):
                    raise ValidationError(f"required Glacier copy has unexpected size, tier or age for {name}")
            operations.append({
                "operation": f"would_delete_{phase}",
                "bucket": bucket if phase == "s3" else ARCHIVE_BUCKET,
                "key": name.split("/", 1)[1] if phase == "s3" else name,
                "size": info.size,
                "candidate_id": candidate["candidate_id"],
                "notice_run_id": notice.run_id,
                "policy_eligible_at": candidate["policy_eligible_at"],
            })
        return "verified", operations


def failed_read(error: Exception) -> str:
    if isinstance(error, ClientError):
        return f"{error.operation_name} returned {error.response.get('Error', {}).get('Code', 'unknown S3 error')}"
    return str(error)


READ_FAILURES = (BotoCoreError, ClientError, csv.Error, KeyError, TypeError, ValueError)
PREVIEW_FAILURES = (*READ_FAILURES, OSError, yaml.YAMLError)


def preview(encoded: str, config_path: Path, nrp_endpoint: str, make_readers=build_readers) -> tuple[dict, list[dict]]:
    report = {"schema_version": 1, "status": "blocked", "deletion_enabled": False, "errors": []}
    try:
        as_of, modes, notices = validate_context(encoded)
        cutoff = maturity_cutoff(as_of)
        report.update(as_of_utc=as_of.isoformat(), mature_notice_cutoff_utc=cutoff.isoformat(), modes=modes)
        if not notices:
            raise ValidationError("no accepted prior retention notice in #braingeneers-helpdesk")
        config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        online, archive = make_readers(nrp_endpoint)
        selected = {}
        cutoff_month = cutoff.astimezone(PACIFIC).date().replace(day=1)
        for notice in notices:
            candidates = load_candidates(online, notice)
            acceptance_month = notice.accepted.astimezone(PACIFIC).date().replace(day=1)
            if notice.scheduled > cutoff or acceptance_month > cutoff_month:
                continue
            for candidate in candidates:
                target = candidate["phase"], candidate["target"]
                prior = selected.get(target)
                identity = candidate["candidate_id"], candidate["membership_sha256"]
                if prior is None or (prior[0]["candidate_id"], prior[0]["membership_sha256"]) != identity:
                    selected[target] = candidate, notice
        report["accepted_notices"] = [
            {"run_id": notice.run_id, "scheduled_for": notice.scheduled.isoformat(), "slack_ts": notice.slack_ts}
            for notice in notices
        ]
        validator = CandidateValidator(config, online, archive, as_of)
    except PREVIEW_FAILURES as error:
        report["errors"].append(failed_read(error))
        return report, []

    def verify(pair):
        candidate, notice = pair
        try:
            outcome, operations = validator.validate(candidate, notice)
            return outcome, operations, None
        except READ_FAILURES as error:
            return "blocked", [], f"{candidate['phase']} {candidate['target']}: {failed_read(error)}"

    counts: Counter = Counter()
    operations = []
    with ThreadPoolExecutor(max_workers=READ_WORKERS) as pool:
        for index, (outcome, rows, error) in enumerate(pool.map(verify, selected.values()), 1):
            counts[outcome] += 1
            operations.extend(rows)
            if error is not None:
                report["errors"].append(error)
            if index % 500 == 0:
                print(f"Checked {index:,} of {len(selected):,} mature noticed candidates", flush=True)
    report["target_outcomes"] = dict(counts)
    if report["errors"]:
        return report, []
    report["status"] = "ready" if operations else "no_work"
    return report, operations


def write_preview(output: Path, report: dict, rows: list[dict]) -> None:
    output.mkdir(parents=True, exist_ok=True)
    report["planned_object_count"] = len(rows)
    report["planned_bytes"] = sum(row["size"] for row in rows)
    report["operations_by_tier"] = dict(Counter(row["operation"] for row in rows))
    (output / "cleanup-preview.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    with (output / "cleanup-operations.csv").open("w", encoding="utf-8", newline="") as stream:
        columns = ["operation", "bucket", "key", "size", "candidate_id", "notice_run_id", "policy_eligible_at"]
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)
    human = ["# Data retention cleanup preview", "", "Both storage tiers are in dry run. No data was removed.", "",
             f"Validation result: **{report['status']}**", f"Objects proposed: **{len(rows):,}**", ""]
    if rows:
        human.append("See `cleanup-operations.csv` for every exact object path and its accepted notice run.")
    if report.get("target_outcomes"):
        human.extend(["", "## Candidate outcomes", ""])
        human.extend(f"- {outcome.replace('_', ' ')}: {count:,}" for outcome, count in sorted(report["target_outcomes"].items()))
    if report["errors"]:
        human.extend(["", "## Validation failures", "", "No operations were proposed because validation failed.", ""])
        human.extend(f"- {line}" for line in report["errors"])
    (output / "cleanup-preview.md").write_text("\n".join(human) + "\n", encoding="utf-8")
    print(f"Cleanup preview: {report['status']}; {len(rows)} proposed objects. No storage deletes were attempted.", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context-b64", required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--nrp-endpoint", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    report, rows = preview(args.context_b64, args.config, args.nrp_endpoint)
    write_preview(args.output_dir, report, rows)


if __name__ == "__main__":
    main()
