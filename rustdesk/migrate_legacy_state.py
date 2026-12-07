"""Stop the legacy writer and stage a complete snapshot on its named volume."""

import base64
import binascii
from contextlib import closing
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import time


class MigrationError(Exception):
    pass


def read_keypair(legacy_root, expected_digest):
    private_file = (legacy_root / "id_ed25519").read_bytes()
    public_file = (legacy_root / "id_ed25519.pub").read_bytes()
    public_text = public_file.strip()
    if hashlib.sha256(public_text).hexdigest() != expected_digest:
        raise MigrationError("The live public key SHA-256 does not match the expected fingerprint.")

    try:
        private_key = base64.b64decode(private_file.strip(), validate=True)
        public_key = base64.b64decode(public_text, validate=True)
    except binascii.Error:
        raise MigrationError("The live key files must contain base64 RustDesk keys.") from None
    if len(private_key) != 64 or len(public_key) != 32 or private_key[32:] != public_key:
        raise MigrationError("The live key files do not contain a matching RustDesk keypair.")
    return private_file, public_file


def snapshot_database(source, target):
    deadline = time.monotonic() + 60

    def check_deadline(_status, _remaining, _total):
        if time.monotonic() >= deadline:
            raise MigrationError("The SQLite snapshot timed out. Retry during a quiet maintenance window.")

    try:
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as live:
            with closing(sqlite3.connect(target)) as snapshot:
                live.backup(snapshot, pages=128, progress=check_deadline)
                if snapshot.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
                    raise MigrationError("The SQLite snapshot could not be stored as a single file.")
                if snapshot.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise MigrationError("The SQLite snapshot failed quick_check.")
    except sqlite3.Error:
        raise MigrationError("Could not snapshot or verify the live db_v2.sqlite3 database.") from None


def migrate(legacy_root, volume, expected_digest):
    destination = volume / "current"
    volume_fd = os.open(volume, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(volume_fd, fcntl.LOCK_EX)
        if os.path.lexists(destination):
            raise MigrationError(
                "The RustDesk volume already contains current state. Inspect it before proceeding."
            )

        private_file, public_file = read_keypair(legacy_root, expected_digest)
        with tempfile.TemporaryDirectory(dir=volume, prefix=".current-") as directory:
            staging = Path(directory)
            staging.chmod(0o700)
            (staging / "id_ed25519").write_bytes(private_file)
            (staging / "id_ed25519.pub").write_bytes(public_file)
            database = staging / "db_v2.sqlite3"
            snapshot_database(legacy_root / database.name, database)

            for name in ("id_ed25519", "id_ed25519.pub", database.name):
                path = staging / name
                path.chmod(0o600)
                with path.open("rb") as state_file:
                    os.fsync(state_file.fileno())
            staging_fd = os.open(staging, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(staging_fd)
            finally:
                os.close(staging_fd)
            staging.rename(destination)
            os.fsync(volume_fd)
    finally:
        os.close(volume_fd)


def stage_from_legacy() -> None:
    config = json.loads(subprocess.check_output(["docker", "compose", "config", "--format", "json"]))
    state_service = config["services"]["rustdesk-state"]
    fingerprint = state_service["environment"]["RUSTDESK_PUBLIC_KEY_SHA256"]
    subprocess.run(["docker", "image", "inspect", state_service["image"]],
                   stdout=subprocess.DEVNULL, check=True)
    container = subprocess.check_output(
        ["docker", "compose", "ps", "--all", "--quiet", "rustdesk-hbbs"], text=True
    ).strip()
    if not container:
        raise MigrationError("Could not find the legacy rustdesk-hbbs container.")
    details = json.loads(subprocess.check_output(["docker", "inspect", container]))[0]
    if details["Config"]["WorkingDir"] != "/root":
        raise MigrationError("The existing ID server does not have the legacy /root working directory.")

    was_running = details["State"]["Running"]
    staged = False
    try:
        subprocess.run(["docker", "compose", "stop", "rustdesk-hbbs"], check=True)
        with tempfile.TemporaryDirectory(prefix="rustdesk-legacy-") as directory:
            for name in ("id_ed25519", "id_ed25519.pub", "db_v2.sqlite3", "db_v2.sqlite3-wal"):
                source = f"{container}:/root/{name}"
                result = subprocess.run(["docker", "cp", source, directory], capture_output=True, text=True)
                if result.returncode:
                    # SQLite can remove the WAL when the legacy writer exits cleanly.
                    if name.endswith("-wal") and "Could not find the file" in result.stderr:
                        continue
                    raise MigrationError(f"Could not copy {name} from the stopped legacy ID server.")
            subprocess.run(
                ["docker", "compose", "run", "--rm", "--no-deps", "-T",
                 "-v", f"{directory}:/legacy", "--entrypoint", "/usr/bin/python3",
                 "rustdesk-state", "/usr/local/bin/migrate_legacy_state.py", fingerprint],
                check=True,
            )
        staged = True
    finally:
        if was_running and not staged:
            subprocess.run(["docker", "start", container], check=False)


def main():
    try:
        if len(sys.argv) == 1:
            stage_from_legacy()
        else:
            if len(sys.argv) != 2 or re.fullmatch(r"[0-9a-fA-F]{64}", sys.argv[1]) is None:
                raise MigrationError("Supply the expected 64-character SHA-256 fingerprint.")
            migrate(Path("/legacy"), Path("/data"), sys.argv[1].lower())
            print("Verified RustDesk keypair and database snapshot staged on the named volume.")
    except (MigrationError, OSError, KeyError, subprocess.CalledProcessError) as error:
        print(f"RustDesk migration stopped: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
