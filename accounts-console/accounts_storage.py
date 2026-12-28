"""Accounts owns the live SQLite file and daily snapshots on the shared volumes."""
import argparse
from contextlib import closing
import logging
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import threading
import time


LIVE = Path("/local/accounts-console/audit.sqlite")
BACKUPS = Path("/replicated/accounts-console")
LEGACY = Path("/legacy/audit.sqlite")
DAY = 86400
LOG = logging.getLogger(__name__)


def database_path():
    path = Path(os.environ.get("ACCOUNTS_AUDIT_FILE", LIVE))
    if path == LIVE and (not path.is_file() or not path.stat().st_size):
        raise RuntimeError("Missing Accounts database. Migrate, restore or initialize it before startup.")
    return path


def verify(db, *, activating=False):
    if (db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
            or db.execute("PRAGMA foreign_key_check").fetchone()):
        raise ValueError("Accounts database failed integrity checks.")
    unfinished = db.execute("SELECT 1 FROM membership_events WHERE outcome='Unknown' LIMIT 1").fetchone()
    if activating:
        if unfinished:
            raise ValueError("Resolve unfinished Accounts changes before activation.")
        if (db.execute("SELECT 1 FROM sqlite_master WHERE name='github_access'").fetchone()
                and db.execute("SELECT 1 FROM github_access LIMIT 1").fetchone()):
            raise ValueError("GitHub state already exists. Review it before starting the worker.")


def readonly(path):
    return closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True))


def copy_database(source, target, *, migrate=False):
    # Publish only a closed, standalone file. A failed copy leaves the previous
    # slot usable. The shared sync ignores dot-prefixed staging directories.
    with TemporaryDirectory(dir=target.parent, prefix=".snapshot-") as staging:
        temp = Path(staging) / "audit.sqlite"
        with readonly(source) as live, closing(sqlite3.connect(temp)) as db:
            live.backup(db)
            db.execute("PRAGMA journal_mode=DELETE")
            if not migrate:
                # In-flight OAuth proofs must never be usable after a restore.
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='github_authorizations'").fetchone():
                    with db:
                        db.execute("DELETE FROM github_authorizations")
                    db.execute("VACUUM")
            verify(db, activating=migrate)
        if migrate:
            temp.chmod(0o600)
            os.link(temp, target)  # Never replace a database already in use.
        else:
            temp.chmod(0o640)
            temp.replace(target)


def backup():
    slot = int(time.time() // DAY) % 30
    target = BACKUPS / f"audit-rotation-{slot:02d}.sqlite"
    copy_database(LIVE, target)
    print(f"Verified Accounts snapshot {target}", flush=True)


def daily_backups():
    # The web process also runs on sites with no GitHub worker and no traffic.
    while True:
        try:
            backup()
        except (OSError, sqlite3.Error, ValueError):
            LOG.exception("Accounts snapshot failed, retrying in five minutes")
            time.sleep(300)
        else:
            time.sleep(DAY - time.time() % DAY)


def start_backups():
    threading.Thread(target=daily_backups, name="accounts-backup", daemon=True).start()


def prepare_directories():
    # Only one-time provisioning needs root. The setgid directory gives new
    # snapshots the sync reader's group without adding the app to that group.
    for path, group, mode in ((LIVE.parent, 10001, 0o700), (BACKUPS, 1000, 0o2750)):
        path.mkdir(exist_ok=True, mode=0o700)
        fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fchown(fd, 10001, group)
            os.fchmod(fd, mode)
        finally:
            os.close(fd)
    os.setgroups([])
    os.setgid(10001)
    os.setuid(10001)
    os.umask(0o077)


def check_activation():
    from github_web import configured_login
    if configured_login() is None:
        raise ValueError("GitHub login settings are missing.")
    if LEGACY.parent.is_dir() and LIVE.exists():
        raise ValueError("Both the legacy and local Accounts databases exist. Check them before activation.")
    with readonly(LEGACY if LEGACY.parent.is_dir() else LIVE) as db:
        verify(db, activating=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "migrate", "init", "backup"))
    action = parser.parse_args().action
    if action == "backup":
        backup()
        return
    if action == "check":
        check_activation()
        return
    if LIVE.exists():
        raise SystemExit("Refusing to overwrite the existing Accounts database.")
    prepare_directories()
    if action == "migrate":
        copy_database(LEGACY, LIVE, migrate=True)
    else:
        from audit import Audit
        Audit(LIVE)


if __name__ == "__main__":
    main()
