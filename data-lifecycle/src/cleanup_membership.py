"""Shared candidate identity and read-only inventory membership proof."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable


@dataclass(frozen=True)
class Member:
    key: str
    size: int
    modified: datetime


def utc_datetime(value: str | datetime) -> datetime:
    when = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else value
    if not isinstance(when, datetime) or when.utcoffset() is None:
        raise ValueError("expected a timezone-aware timestamp")
    return when.astimezone(timezone.utc)


def candidate_identifier(row: dict) -> str:
    payload = "|".join(
        str(row.get(key) or "")
        for key in ("phase", "target_type", "target", "effective_last_modified", "policy_eligible_at")
    )
    return hashlib.sha256(payload.encode()).hexdigest()[:32]


def membership_sha256(members: Iterable[Member]) -> str:
    proof = hashlib.sha256()
    for member in sorted(members, key=lambda item: item.key):
        row = [member.key, member.size, utc_datetime(member.modified).isoformat(timespec="microseconds")]
        proof.update(json.dumps(row, ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n")
    return proof.hexdigest()
