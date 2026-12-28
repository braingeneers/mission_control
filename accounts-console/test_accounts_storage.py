"""Run on disposable files inside the packaged Accounts image."""
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import accounts_storage as storage
from app import configured_audit, create_app
from audit import Audit
from invitations import Invitations


class StorageTest(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.source = root / "audit.sqlite"
        self.snapshots = root / "archives"
        self.snapshots.mkdir()
        for p in (patch.multiple(storage, LIVE=self.source, BACKUPS=self.snapshots),
                  patch.dict(os.environ, {}, clear=True)):
            p.start()
            self.addCleanup(p.stop)

    def test_missing_or_empty_database_is_never_silently_created(self):
        with self.assertRaisesRegex(RuntimeError, "Missing Accounts"):
            configured_audit()
        self.assertFalse(self.source.exists())
        self.source.touch()
        with self.assertRaisesRegex(RuntimeError, "Missing Accounts"):
            configured_audit()

    def test_preflight_checks_oauth_and_refuses_ambiguous_sources(self):
        legacy = self.source.parent / "legacy" / "audit.sqlite"
        with patch.object(storage, "LEGACY", legacy):
            with self.assertRaisesRegex(ValueError, "login settings"):
                storage.check_activation()
            with patch("github_web.configured_login", return_value=object()):
                legacy.parent.mkdir()
                with self.assertRaises(sqlite3.OperationalError):
                    storage.check_activation()
                Audit(legacy)
                storage.check_activation()
                Audit(self.source)
                with self.assertRaisesRegex(ValueError, "Both"):
                    storage.check_activation()

    def test_live_wal_snapshot_preserves_history_without_transient_proofs(self):
        audit = Audit(self.source)
        invitations = Invitations(audit)
        with audit.connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("INSERT INTO github_authorizations VALUES ('member',1,'digest','browser','owner',"
                       "'verifier-not-for-backup',9999999999)")
            db.commit()
            actor = {"id": "inviter", "email": "inviter@example.org"}
            invitations.create("guest@example.org", actor)
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM invitations")
            storage.backup()
            self.assertEqual(db.execute("SELECT count(*) FROM github_authorizations").fetchone()[0], 1)
            db.rollback()
        path, = self.snapshots.iterdir()
        self.assertEqual(path.stat().st_mode & 0o777, 0o640)
        self.assertNotIn(b"verifier-not-for-backup", path.read_bytes())
        with storage.readonly(path) as copy:
            self.assertEqual(copy.execute("PRAGMA journal_mode").fetchone(), ("delete",))
            self.assertEqual(copy.execute("SELECT email FROM invitations").fetchall(), [("guest@example.org",)])
            self.assertFalse(copy.execute("SELECT * FROM github_authorizations").fetchall())
            storage.verify(copy)

    def test_monthly_rotation_and_failed_copy_preserve_other_slots(self):
        Audit(self.source)
        with patch.object(storage.time, "time", side_effect=[day * storage.DAY for day in (0, 29, 30, 60)]):
            storage.backup()
            storage.backup()
            storage.backup()
            expected = {p.name: p.read_bytes() for p in self.snapshots.iterdir()}
            self.assertEqual(set(expected), {"audit-rotation-00.sqlite", "audit-rotation-29.sqlite"})
            self.source.write_bytes(b"invalid")
            with self.assertRaises(sqlite3.DatabaseError):
                storage.backup()
            self.assertEqual({p.name: p.read_bytes() for p in self.snapshots.iterdir()}, expected)

    def test_legacy_database_copied_once_and_original_retained(self):
        legacy = self.source.with_name("legacy.sqlite")
        with sqlite3.connect(legacy) as db:
            db.execute("CREATE TABLE membership_events(outcome TEXT)")
            db.execute("INSERT INTO membership_events VALUES('Applied')")
        db.close()
        original = legacy.read_bytes()
        storage.copy_database(legacy, self.source, migrate=True)
        audit = configured_audit()
        Invitations(audit)
        with self.assertRaises(FileExistsError):
            storage.copy_database(legacy, self.source, migrate=True)
        self.assertEqual(legacy.read_bytes(), original)
        with storage.readonly(self.source) as db:
            self.assertEqual(db.execute("SELECT outcome FROM membership_events").fetchall(), [("Applied",)])
            self.assertFalse(db.execute("SELECT * FROM github_access").fetchall())

    def test_failed_cutover_checks_never_publish_an_empty_replacement(self):
        legacy = self.source.with_name("legacy.sqlite")
        with sqlite3.connect(legacy) as db:
            db.execute("CREATE TABLE membership_events(outcome TEXT)")
            db.execute("INSERT INTO membership_events VALUES('Unknown')")
            db.commit()
            with self.assertRaisesRegex(ValueError, "unfinished"):
                storage.copy_database(legacy, self.source, migrate=True)
            db.execute("DELETE FROM membership_events")
            db.execute("CREATE TABLE github_access(subject TEXT)")
            db.execute("INSERT INTO github_access VALUES('member')")
            db.commit()
            with self.assertRaisesRegex(ValueError, "GitHub state"):
                storage.copy_database(legacy, self.source, migrate=True)
            db.execute("CREATE TABLE child(k INTEGER REFERENCES parent(id))")
            db.execute("CREATE TABLE parent(id INTEGER PRIMARY KEY)")
            db.execute("INSERT INTO child VALUES (42)")
            db.commit()
            with self.assertRaisesRegex(ValueError, "integrity"):
                storage.copy_database(legacy, self.source, migrate=True)
        db.close()
        self.assertFalse(self.source.exists())

    def test_only_web_startup_runs_rotation_and_retries_a_failure(self):
        Audit(self.source)
        with patch.object(storage, "start_backups") as start:
            configured_audit()
            start.assert_not_called()
            create_app(keycloak=object(), groups=("lab", "manager", {}))
            start.assert_called_once_with()
        with patch.object(storage, "backup", side_effect=[OSError("test"), None]), \
                patch.object(storage.time, "sleep", side_effect=[None, StopIteration]) as sleep, \
                self.assertLogs("accounts_storage"), self.assertRaises(StopIteration):
            storage.daily_backups()
        self.assertEqual(sleep.call_args_list[0].args, (300,))
        self.assertTrue(0 < sleep.call_args.args[0] <= storage.DAY)
