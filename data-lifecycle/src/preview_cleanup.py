#!/usr/bin/env python3
"""Validate retention cleanup and publish a preview plan. No storage mutation is implemented."""

from __future__ import annotations

import argparse
from bisect import bisect_left
import csv
import gzip
import hashlib
import io
import json
import os
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

import boto3
import yaml
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from archive_generation_coverage import CoverageRecord, iter_committed_generations, validate_generation
from archive_generations import Generation, verify_archive
from cleanup_membership import Member, candidate_identifier, membership_sha256, utc_datetime
from lifecycle_constants import ARCHIVE_GENERATION_CATALOG_KEY_PREFIX
from lifecycle_controls import (
    NOBACKUP_MARKER_NAME,
    atomic_group_for_key,
    atomic_retention_marker,
    file_retention_marker,
    is_lifecycle_control_key,
    is_nobackup_marker,
)
from stage4_generation_protection import COVERAGE_FIELDS
from stage4_keys import normalize_bucket_object_key

REPORT_BUCKET = "braingeneers"
REPORT_PREFIX = "services/data-lifecycle/cleanup-reports/"
ARCHIVE_BUCKET = "braingeneers-backups-glacier"
ARCHIVE_CLASSES = {"GLACIER", "DEEP_ARCHIVE"}
PACIFIC = ZoneInfo("America/Los_Angeles")
MAX_REPORT_BYTES = 64 * 1024 * 1024
COMPLETION_FILE = "completion-manifest.json"
REPORT_JSON = "cleanup-report.json"
REPORT_CSV = "cleanup-candidates.csv"
REPORT_NOTICE = "cleanup-report-slack.txt"
READ_WORKERS = 8
DIGEST = re.compile(r"[a-f0-9]{64}\Z")
UNSAFE_KEY = re.compile(r"[\x00-\x1f\x7f]")


class ValidationError(ValueError):
    """A required piece of evidence was unavailable or disagreed with live data."""


@dataclass(frozen=True)
class ReportPublication:
    run_id: str
    published_at: datetime


class StorageReader:
    """Expose only the specific storage reads that the preview needs."""

    def __init__(self, client):
        self._client = client

    def head(self, bucket: str, key: str, *, checksum=False) -> dict | None:
        arguments = {'ChecksumMode': 'ENABLED'} if checksum else {}
        try:
            return self._client.head_object(Bucket=bucket, Key=key, **arguments)
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") in {"404", "NoSuchKey", "NotFound"}:
                return None
            raise

    def list(self, bucket: str, prefix: str):
        for page in self._client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
            yield from page.get("Contents", ())

    def generation_receipts(self, archive, catalog_bucket):
        return iter_committed_generations(
            archive._client, self._client, archive_bucket=ARCHIVE_BUCKET, catalog_bucket=catalog_bucket,
        )

    def bounded_backup_file(self, key, limit):
        response = self._client.get_object(Bucket=REPORT_BUCKET, Key=key)
        with response["Body"] as body:
            if not 0 < response["ContentLength"] <= limit:
                raise ValidationError("backup evidence is empty or exceeds the preview read limit")
            data = body.read(limit + 1)
        if len(data) != response["ContentLength"]:
            raise ValidationError("backup evidence could not be read in full")
        return data

    def backup_coverage(self, run_id, artifact):
        key = f"services/data-lifecycle/runs/{run_id}/generation-coverage.csv.gz"
        if (artifact.get("schema_version") != 1 or artifact.get("compression") != "gzip"
                or artifact.get("uri") != f"s3://{REPORT_BUCKET}/{key}"
                or not DIGEST.fullmatch(artifact.get("sha256", ""))
                or type(artifact.get("row_count")) is not int or artifact["row_count"] < 0):
            raise ValidationError("notice backup generation coverage has an invalid reference")
        data = self.bounded_backup_file(key, MAX_REPORT_BYTES)
        if hashlib.sha256(data).hexdigest() != artifact["sha256"]:
            raise ValidationError("notice generation coverage differs from the pinned SHA-256")
        return data

    def unresolved_backup_keys(self):
        root = "services/data-lifecycle/"
        report = json.loads(self.bounded_backup_file(root + "latest-backup-verification.json", 1024 * 1024))
        run_id = report.get("run_id", "")
        count = report.get("issue_count")
        artifact = report.get("artifacts", {}).get("issues", {})
        key = f"{root}runs/{run_id}/backup-verification-issues.csv.gz"
        if (type(report.get("schema_version")) is not int or report["schema_version"] != 1
                or report.get("status") not in {"passed", "failed"}
                or str(UUID(run_id)) != run_id or type(count) is not int or count < 0
                or (count and report["status"] == "passed")
                or artifact.get("uri") != f"s3://{REPORT_BUCKET}/{key}"
                or artifact.get("compression") != "gzip"
                or not DIGEST.fullmatch(artifact.get("sha256", ""))):
            raise ValidationError("latest backup verification has an invalid issue reference")
        data = self.bounded_backup_file(key, MAX_REPORT_BYTES)
        if hashlib.sha256(data).hexdigest() != artifact["sha256"]:
            raise ValidationError("latest backup issue list differs from the pinned SHA-256")
        findings = set()
        with gzip.open(io.BytesIO(data), "rt", encoding="utf-8", newline="") as stream:
            reader = csv.DictReader(stream, strict=True)
            if reader.fieldnames != ["bucket_key", "reason", "source_size", "archive_size",
                                     "source_last_modified", "archive_last_modified"]:
                raise ValidationError("latest backup issue list has an unknown shape")
            for row in reader:
                object_name = row["bucket_key"]
                if None in row or not object_name or object_name in findings or len(findings) >= count:
                    raise ValidationError("latest backup issue list has invalid or repeated keys")
                findings.add(object_name)
        if len(findings) != count:
            raise ValidationError("latest backup issue count does not reconcile")
        return findings

    def report_file(self, run_id: str, filename: str, published_at: datetime) -> bytes:
        key = f"{REPORT_PREFIX}{run_id}/{filename}"
        response = self._client.get_object(Bucket=REPORT_BUCKET, Key=key)
        with response["Body"] as body:
            if utc_datetime(response["LastModified"]) > published_at:
                raise ValidationError(f"{filename} is newer than the completion marker for report {run_id}")
            if not 0 < response["ContentLength"] <= MAX_REPORT_BYTES:
                raise ValidationError(f"{filename} is empty or exceeds the preview read limit for report {run_id}")
            data = body.read(MAX_REPORT_BYTES + 1)
        if len(data) != response["ContentLength"]:
            raise ValidationError(f"{filename} could not be read in full for report {run_id}")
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


def report_publications(online: StorageReader, first_report: date, as_of: datetime) -> list[ReportPublication]:
    publications = []
    for entry in online.list(REPORT_BUCKET, REPORT_PREFIX):
        key = entry["Key"]
        if not key.startswith(REPORT_PREFIX):
            raise ValidationError("storage listing escaped the retention report prefix")
        run_id, _, filename = key.removeprefix(REPORT_PREFIX).partition("/")
        if filename != COMPLETION_FILE:
            continue
        try:
            if str(UUID(run_id)) != run_id:
                continue
        except ValueError:
            continue
        published_at = utc_datetime(entry["LastModified"])
        local = published_at.astimezone(PACIFIC)
        if local.date() >= first_report and local.day == 15 and local.hour >= 9 and published_at < as_of:
            publications.append(ReportPublication(run_id, published_at))
    return sorted(publications, key=lambda item: (item.published_at, item.run_id))


def maturity_cutoff(as_of: datetime) -> datetime:
    local = as_of.astimezone(PACIFIC)
    year, month = divmod(local.year * 12 + local.month - 3, 12)
    return datetime(year, month + 1, 15, 9, tzinfo=PACIFIC).astimezone(timezone.utc)


def load_candidates(online: StorageReader, publication: ReportPublication) -> tuple[list[dict], dict, dict]:
    run_id = publication.run_id
    root = f"s3://{REPORT_BUCKET}/{REPORT_PREFIX}{run_id}/"
    manifest = json.loads(online.report_file(run_id, COMPLETION_FILE, publication.published_at))
    generated_at = utc_datetime(manifest["completed_at_utc"])
    local = generated_at.astimezone(PACIFIC)
    if (
        manifest["schema_version"] != 1 or manifest["status"] != "complete"
        or manifest["run_id"] != run_id or manifest["report_uri"] != root
        or any(manifest["artifacts"].get(name) != root + name for name in (REPORT_JSON, REPORT_CSV, REPORT_NOTICE))
        or local.date() != publication.published_at.astimezone(PACIFIC).date()
        or local.hour < 9 or generated_at > publication.published_at
    ):
        raise ValidationError(f"invalid monthly completion manifest for report {run_id}")

    notice_artifact = online.head(REPORT_BUCKET, f"{REPORT_PREFIX}{run_id}/{REPORT_NOTICE}")
    if (not notice_artifact or notice_artifact["ContentLength"] < 1
            or utc_datetime(notice_artifact["LastModified"]) > publication.published_at):
        raise ValidationError(f"missing or changed notice text artifact for report {run_id}")
    report_bytes = online.report_file(run_id, REPORT_JSON, publication.published_at)
    report = json.loads(report_bytes)
    csv_data = online.report_file(run_id, REPORT_CSV, publication.published_at)
    fields = (
        "candidate_id", "phase", "target_type", "target", "object_count",
        "effective_last_modified", "policy_eligible_at", "membership_sha256",
    )
    reader = csv.DictReader(io.StringIO(csv_data.decode("utf-8"), newline=""), strict=True)
    if reader.fieldnames is None or not set(fields).issubset(reader.fieldnames):
        raise ValidationError(f"invalid candidate CSV columns for report {run_id}")
    rows = list(reader)
    candidates = report["candidates"]
    if (
        report["schema_version"] != 1 or report["run_id"] != run_id
        or report["status"] != "complete" or report["deletion_enabled"] is not False
        or utc_datetime(report["generated_at_utc"]) != generated_at
        or report["candidate_count"] != len(candidates) or len(rows) != len(candidates)
    ):
        raise ValidationError(f"invalid or incomplete candidate list for report {run_id}")
    seen = set()
    for candidate, row in zip(candidates, rows):
        if (
            candidate["candidate_id"] != candidate_identifier(candidate)
            or (candidate["phase"], candidate["target"]) in seen
            or candidate["deletion_enabled"] is not False
            or any(row[field] != ("" if candidate[field] is None else str(candidate[field])) for field in fields)
        ):
            raise ValidationError(f"report JSON does not agree with candidate CSV for report {run_id}")
        seen.add((candidate["phase"], candidate["target"]))
    proof = {
        "run_id": run_id,
        "manifest_uri": root + COMPLETION_FILE,
        "published_at_utc": publication.published_at.isoformat(),
        "report_sha256": hashlib.sha256(report_bytes).hexdigest(),
        "csv_sha256": hashlib.sha256(csv_data).hexdigest(),
    }
    return candidates, proof, report.get("backup_state") or {}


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


def noticed_generations(online, backup_state, cache):
    if not isinstance(backup_state, dict) or not isinstance(backup_state.get("artifacts", {}), dict):
        raise ValidationError("notice backup state has an invalid shape")
    coverage = backup_state.get("artifacts", {}).get("generation_coverage")
    if coverage is None:
        return {}
    run_id = backup_state.get("run_id", "")
    if (str(UUID(run_id)) != run_id or backup_state.get("status") != "complete"
            or not isinstance(coverage, dict)):
        raise ValidationError("notice recovery coverage must reference a completed backup")
    cache_key = run_id, coverage.get("sha256")
    if cache_key in cache:
        return cache[cache_key]
    data = online.backup_coverage(run_id, coverage)
    records = {}
    previous = ""
    with gzip.open(io.BytesIO(data), "rt", encoding="utf-8", newline="") as payload:
        reader = csv.DictReader(payload, strict=True)
        if tuple(reader.fieldnames or ()) != COVERAGE_FIELDS:
            raise ValidationError("notice recovery coverage has an unsupported header")
        for row in reader:
            name = row["bucket_key"]
            generation = Generation(name, int(row["source_size"]), row["source_last_modified"],
                                    row["source_etag"] or None, row["source_version_id"] or None)
            validate_generation(generation)
            if (name <= previous or not (generation.etag or generation.version_id)
                    or row["source_generation"] != generation.identity
                    or row["archive_key"] not in (name, generation.archive_key)
                    or not DIGEST.fullmatch(row["full_sha256"]) or not DIGEST.fullmatch(row["receipt_sha256"])
                    or len(records) >= coverage["row_count"]):
                raise ValidationError("notice recovery coverage has contradictory or malformed rows")
            records[name] = CoverageRecord(
                row["batch_id"], row["receipt_sha256"], generation, row["archive_key"],
                row["full_sha256"], row["checksum_sha256"], row["checksum_type"],
            )
            previous = name
    if len(records) != coverage["row_count"]:
        raise ValidationError("notice generation coverage row count does not reconcile")
    cache[cache_key] = records
    return records


def target_generation_records(records, ordered_keys, candidate):
    target = candidate["target"]
    if candidate["phase"] != "s3":
        return {}
    if candidate["target_type"] == "file":
        return {target: records[target]} if target in records else {}
    selected = {}
    for position in range(bisect_left(ordered_keys, target), len(ordered_keys)):
        name = ordered_keys[position]
        if not name.startswith(target):
            break
        selected[name] = records[name]
    return selected


class CandidateValidator:
    def __init__(self, config: dict, online: StorageReader, archive: StorageReader, as_of: datetime,
                 receipts=(), unresolved_keys=()):
        self.atomic = config["backup"]["atomic_directories"]
        self.allowed = tuple(path.removeprefix("s3://") for path in config["backup"]["include_paths"])
        self.ages = {"s3": int(config["deletion"]["s3_expire_days"]), "glacier": int(config["deletion"]["cold_storage_expire_days"])}
        self.online = online
        self.archive = archive
        self.as_of = as_of
        self.marker = lru_cache(maxsize=32768)(self._marker)
        self.receipts = {}
        self.unresolved_keys = frozenset(unresolved_keys)
        by_generation = {}
        for record in receipts:
            content = (record.archive_key, record.full_sha256, record.checksum_sha256, record.checksum_type)
            prior = by_generation.setdefault(record.generation, content)
            if prior != content:
                raise ValidationError("conflicting committed archive receipts for one source generation")
            self.receipts.setdefault(record.generation.source_key, set()).add(record)

    def verify_glacier_copy(self, name, info, noticed):
        if name in self.unresolved_keys:
            raise ValidationError(f"latest backup verification reports unresolved coverage for {name}")
        if noticed is None:
            if name in self.receipts:
                raise ValidationError(f"completed notice does not identify the archived source generation for {name}")
            archived = self.archive.head(ARCHIVE_BUCKET, name)
            if archived is None:
                raise ValidationError(f"required Glacier copy is missing for {name}")
            if (archived.get("StorageClass") not in ARCHIVE_CLASSES or archived["ContentLength"] != info.size
                    or utc_datetime(archived["LastModified"]) < info.modified):
                raise ValidationError(f"required Glacier copy has unexpected size, tier or age for {name}")
            return
        if noticed not in self.receipts.get(name, ()):
            raise ValidationError(f"notice recovery mapping has no matching committed receipt for {name}")
        bucket, _, key = name.partition("/")
        original = self.online.head(bucket, key)
        generation = noticed.generation
        if (original is None or Generation.observed(name, original) != generation
                or generation.size != info.size):
            raise ValidationError(f"live source generation differs from the noticed copy for {name}")
        archived = self.archive.head(ARCHIVE_BUCKET, noticed.archive_key, checksum=True)
        if archived is None or archived.get("StorageClass") not in ARCHIVE_CLASSES:
            raise ValidationError(f"required generation copy is missing or has the wrong tier for {name}")
        verify_archive(archived, info.size, noticed.checksum_sha256, noticed.checksum_type, generation.identity)
        current = self.online.head(bucket, key)
        if current is None or Generation.observed(name, current) != generation:
            raise ValidationError(f"source generation changed while checking the archive for {name}")


    def _marker(self, bucket: str, key: str) -> Member | None:
        response = self.online.head(bucket, key)
        if response is None:
            return None
        found = head_member(f"{bucket}/{key}", response)
        if found.size != 0:
            raise ValidationError(f"nonzero lifecycle control object {found.key}")
        return found

    def validate(self, candidate: dict, report_run_id: str, generation_records=None) -> tuple[str, list[dict]]:
        phase, target, kind = (candidate[key] for key in ("phase", "target", "target_type"))
        eligible = utc_datetime(candidate["policy_eligible_at"])
        effective = utc_datetime(candidate["effective_last_modified"])
        scope = atomic_group_for_key(target, self.atomic)
        if (
            phase not in self.ages or normalize_bucket_object_key(target) != target
            or not target.startswith(self.allowed) or target.startswith(ARCHIVE_GENERATION_CATALOG_KEY_PREFIX)
            or is_lifecycle_control_key(target) or UNSAFE_KEY.search(target)
            or (kind == "atomic_dataset" and (not target.endswith("/") or scope != target))
            or (kind == "file" and (target.endswith("/") or scope is not None))
            or kind not in {"atomic_dataset", "file"}
            or type(candidate["object_count"]) is not int or candidate["object_count"] < 1
        ):
            raise ValidationError("candidate is outside the allowed storage and atomic dataset policy")
        if eligible > self.as_of or effective + timedelta(days=self.ages[phase]) > self.as_of:
            return "not_yet_eligible", []
        if eligible != effective + timedelta(days=self.ages[phase]):
            raise ValidationError("current retention policy does not match the published report")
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
                self.verify_glacier_copy(name, info, (generation_records or {}).get(name))
            operations.append({
                "operation": f"would_delete_{phase}",
                "bucket": bucket if phase == "s3" else ARCHIVE_BUCKET,
                "key": name.split("/", 1)[1] if phase == "s3" else name,
                "size": info.size,
                "candidate_id": candidate["candidate_id"],
                "report_run_id": report_run_id,
                "policy_eligible_at": candidate["policy_eligible_at"],
            })
        return "verified", operations


def failed_read(error: Exception) -> str:
    if isinstance(error, ClientError):
        return f"{error.operation_name} returned {error.response.get('Error', {}).get('Code', 'unknown S3 error')}"
    return str(error)


READ_FAILURES = (BotoCoreError, ClientError, csv.Error, EOFError, KeyError, TypeError, ValueError)
PREVIEW_FAILURES = (*READ_FAILURES, OSError, yaml.YAMLError)


def preview(
    config_path: Path, nrp_endpoint: str, *, s3_mode: str = "dry_run", glacier_mode: str = "dry_run",
    as_of: datetime | None = None, make_readers=build_readers, catalog_bucket: str | None = None,
) -> tuple[dict, list[dict]]:
    report = {"schema_version": 1, "status": "blocked", "deletion_enabled": False, "errors": []}
    try:
        as_of = utc_datetime(as_of or datetime.now(timezone.utc))
        cutoff = maturity_cutoff(as_of)
        cutoff_date = cutoff.astimezone(PACIFIC).date()
        modes = {"s3": s3_mode, "glacier": glacier_mode}
        report.update(as_of_utc=as_of.isoformat(), mature_report_cutoff_date=cutoff_date.isoformat(), modes=modes,
                      notice_evidence="completed_retention_report_in_s3", prior_reports=[])
        if any(mode != "dry_run" for mode in modes.values()):
            raise ValidationError("this release requires dry_run for both S3 and Glacier")
        config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        first_report = date.fromisoformat(config["cleanup_preview"]["first_monthly_report_date"])
        online, archive = make_readers(nrp_endpoint)
        publications = report_publications(online, first_report, as_of)
        if not publications:
            raise ValidationError("no completed prior monthly retention report in S3")
        selected = {}
        coverage_cache = {}
        for publication in publications:
            candidates, proof, backup_state = load_candidates(online, publication)
            report["prior_reports"].append(proof)
            if publication.published_at.astimezone(PACIFIC).date() > cutoff_date:
                continue
            noticed = noticed_generations(online, backup_state, coverage_cache) if catalog_bucket else {}
            noticed_keys = sorted(noticed)
            for candidate in candidates:
                target = candidate["phase"], candidate["target"]
                prior = selected.get(target)
                generations = target_generation_records(noticed, noticed_keys, candidate)
                identity = (candidate["candidate_id"], candidate["membership_sha256"],
                            tuple((key, proof.generation.identity) for key, proof in generations.items()))
                if prior is None or prior[0] != identity:
                    selected[target] = identity, candidate, publication.run_id, generations
        check_online_generations = catalog_bucket and any(phase == 's3' for phase, _ in selected)
        receipts = online.generation_receipts(archive, catalog_bucket) if check_online_generations else ()
        unresolved_keys = online.unresolved_backup_keys() if check_online_generations else ()
        validator = CandidateValidator(config, online, archive, as_of, receipts, unresolved_keys)
    except PREVIEW_FAILURES as error:
        report["errors"].append(failed_read(error))
        return report, []

    def verify(pair):
        _, candidate, report_run_id, generations = pair
        try:
            outcome, operations = validator.validate(candidate, report_run_id, generations)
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
        columns = ["operation", "bucket", "key", "size", "candidate_id", "report_run_id", "policy_eligible_at"]
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)
    human = ["# Data retention cleanup preview", "", "Both storage tiers are in dry run. No data was removed.", "",
             f"Validation result: **{report['status']}**", f"Objects proposed: **{len(rows):,}**", ""]
    if rows:
        human.append("See `cleanup-operations.csv` for every exact object path and its completed retention report.")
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
    parser.add_argument("--s3-mode", default="dry_run")
    parser.add_argument("--generation-catalog-bucket")
    parser.add_argument("--glacier-mode", default="dry_run")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--nrp-endpoint", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    report, rows = preview(args.config, args.nrp_endpoint, s3_mode=args.s3_mode, glacier_mode=args.glacier_mode,
                           catalog_bucket=args.generation_catalog_bucket)
    write_preview(args.output_dir, report, rows)


if __name__ == "__main__":
    main()
