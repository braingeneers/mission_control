"""Validate RustDesk identity before serving and snapshot the live peer database."""

import base64
import binascii
import hashlib
import logging
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from migrate_legacy_state import MigrationError, snapshot_database


DATA_DIR = Path("/data")
STATE_DIR = DATA_DIR / "current"
RELAY_KEY_DIR = Path("/relay-key")
SEED_DIR = Path("/secrets/rustdesk-credentials")
READY = Path("/run/rustdesk-state-ready")
PRIVATE_NAME = "id_ed25519"
PUBLIC_NAME = "id_ed25519.pub"
DATABASE = "db_v2.sqlite3"
S3_ENDPOINT = "https://s3.braingeneers.gi.ucsc.edu"
SNAPSHOT_URI = "s3://braingeneers/rustdesk/db_v2.snapshot.sqlite3"


def validated_public_key(directory: Path, expected_sha256: str) -> bytes:
    public_text = (directory / PUBLIC_NAME).read_bytes().strip()
    if len(base64.b64decode(public_text, validate=True)) != 32:
        raise ValueError(f"Invalid RustDesk public key length in {directory}")
    if hashlib.sha256(public_text).hexdigest() != expected_sha256:
        raise ValueError(f"RustDesk public key in {directory} does not match the published fingerprint")
    return public_text


def validate_keypair(directory: Path, expected_sha256: str) -> None:
    public = base64.b64decode(validated_public_key(directory, expected_sha256))
    private = base64.b64decode((directory / PRIVATE_NAME).read_bytes(), validate=True)
    if len(private) != 64:
        raise ValueError(f"Invalid RustDesk private key length in {directory}")
    derived = Ed25519PrivateKey.from_private_bytes(private[:32]).public_key().public_bytes(
        Encoding.Raw, PublicFormat.Raw
    )
    if private[32:] != public or derived != public:
        raise ValueError(f"RustDesk public and private keys do not match in {directory}")


def validate_id_state(expected_sha256: str) -> None:
    if not (STATE_DIR / DATABASE).is_file():
        raise ValueError("Stage the live RustDesk database, or initialize an empty installation explicitly")
    validate_keypair(STATE_DIR, expected_sha256)


def seed_empty_installation(expected_sha256: str) -> None:
    if STATE_DIR.exists() or (DATA_DIR / DATABASE).exists():
        raise ValueError("RustDesk state already exists. An empty installation requires an unused volume.")
    with tempfile.TemporaryDirectory(dir=DATA_DIR, prefix=".rustdesk-seed-") as temporary:
        stage = Path(temporary) / "current"
        stage.mkdir(mode=0o700)
        for name in (PRIVATE_NAME, PUBLIC_NAME):
            destination = stage / name
            destination.write_bytes((SEED_DIR / name).read_bytes().strip())
            destination.chmod(0o600)
        validate_keypair(stage, expected_sha256)
        with sqlite3.connect(stage / DATABASE) as database:
            database.execute("PRAGMA user_version=0")
        stage.rename(STATE_DIR)


def publish_relay_key(expected_sha256: str) -> None:
    public = validated_public_key(STATE_DIR, expected_sha256)
    with tempfile.TemporaryDirectory(dir=RELAY_KEY_DIR) as temporary:
        staged = Path(temporary) / PUBLIC_NAME
        staged.write_bytes(public)
        staged.replace(RELAY_KEY_DIR / PUBLIC_NAME)


def backup_database(database: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="rustdesk-backup-") as temporary:
        snapshot = Path(temporary) / DATABASE
        snapshot_database(database, snapshot)
        subprocess.run(
            ["aws", "--endpoint-url", S3_ENDPOINT, "s3", "cp", str(snapshot), SNAPSHOT_URI],
            check=True,
            timeout=300,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    logging.info("Uploaded a consistent RustDesk peer database snapshot")


def maintain_state(expected_sha256: str) -> None:
    READY.unlink(missing_ok=True)
    validate_id_state(expected_sha256)
    publish_relay_key(expected_sha256)
    READY.touch()
    logging.info("RustDesk public key matches the published fingerprint")
    while True:
        try:
            backup_database(STATE_DIR / DATABASE)
        except (OSError, ValueError, MigrationError, subprocess.SubprocessError) as exc:
            logging.error("RustDesk database backup failed: %s", exc)
            time.sleep(60)
            continue
        time.sleep(3600)


def client_key_argument(required_key: str) -> str:
    policy = os.environ.get("RUSTDESK_KEY_POLICY", "required")
    if policy not in ("required", "grace"):
        raise ValueError("RUSTDESK_KEY_POLICY must be required or grace")
    logging.info("RustDesk client key policy: %s", policy)
    return required_key if policy == "required" else ""


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    role, *args = sys.argv[1:] or ["state"]
    try:
        fingerprint = os.environ["RUSTDESK_PUBLIC_KEY_SHA256"]
        if role == "hbbs":
            validate_id_state(fingerprint)
            os.chdir(STATE_DIR)
            os.execvp("hbbs", ["hbbs", "-k", client_key_argument("_"), *args])
        elif role == "hbbr":
            public = validated_public_key(RELAY_KEY_DIR, fingerprint)
            os.execvp("hbbr", ["hbbr", "-k", client_key_argument(public.decode("ascii"))])
        elif role == "seed-empty":
            seed_empty_installation(fingerprint)
        elif role == "state":
            maintain_state(fingerprint)
        else:
            raise ValueError(f"Unknown RustDesk role {role}")
    except (OSError, ValueError, binascii.Error, KeyError, sqlite3.Error) as exc:
        logging.error("RustDesk %s startup failed: %s", role, exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
