from contextlib import contextmanager
from datetime import datetime, timezone
import sqlite3

import membership


class AccountRemovalPending(ValueError):
    pass


class AccountArchived(ValueError):
    pass


# A verified owner was admitted even if the original appointment predated
# Accounts. Keep the profile with its linked ID on archive, never delete it
# as a pending sign-in after an external group change.
ADMITTED_SUBJECTS = """
    SELECT subject FROM membership_events
    WHERE (action IN ('grant', 'accept invitation') AND outcome != 'Rejected')
       OR (action = 'revoke' AND outcome IN ('Applied', 'Unknown'))
    UNION SELECT subject FROM github_access WHERE state='owner'
"""


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Audit:
    def __init__(self, path):
        self.path = path
        with self.connection() as connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS membership_events (
                    id INTEGER PRIMARY KEY,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    actor TEXT NOT NULL,
                    actor_email TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    subject_email TEXT NOT NULL,
                    group_name TEXT NOT NULL,
                    action TEXT NOT NULL,
                    outcome TEXT NOT NULL
                )
            """)
            membership.initialize(connection)

    @contextmanager
    def connection(self):
        connection = sqlite3.connect(self.path, timeout=5)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def start(self, actor, subject, group_name, action, *, authorize=None, withdrawal=False):
        with self.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if action in {"grant", "revoke"}:
                if self.has_pending_removal(connection, subject["id"]):
                    raise AccountRemovalPending()
                if self.is_archived(connection, subject["id"]):
                    raise AccountArchived()
            if authorize:
                authorize(connection)
            if withdrawal:
                membership.withdraw(connection, subject)
            return self._record(connection, actor, subject, group_name, action, "Unknown")

    @staticmethod
    def last_lab_event(db, subject):
        return db.execute("""
            SELECT MAX(id) FROM membership_events WHERE subject=? AND group_name='Lab access'
        """, (subject,)).fetchone()[0]

    @staticmethod
    def superseded(db, subject, group, event_id):
        # A second server thread may have committed newer intent between
        # the durable decision and acquisition of the remote-write lock.
        return db.execute("""
            SELECT 1 FROM membership_events WHERE subject=? AND group_name=? AND id>?
            AND (outcome!='Rejected' OR (group_name='Lab access' AND action='revoke'))
            LIMIT 1
        """, (subject, group, event_id)).fetchone() is not None

    @staticmethod
    def complete(db, event_id, outcome):
        db.execute("UPDATE membership_events SET finished_at=?, outcome=? WHERE id=?",
                   (timestamp(), outcome, event_id))

    @staticmethod
    def resolve_prior_lab_changes(db, subject, event_id):
        # Explicit, successful grant/revoke after an uncertain write resolves
        # the desired end state without claiming the earlier request succeeded.
        db.execute("""
            UPDATE membership_events SET finished_at=?, outcome='Superseded'
            WHERE id<? AND subject=? AND group_name='Lab access' AND outcome='Unknown'
            AND action IN ('grant','revoke','accept invitation')
        """, (timestamp(), event_id, subject))

    def _record(self, connection, actor, subject, group_name, action, outcome):
        now = timestamp()
        return connection.execute("""
            INSERT INTO membership_events (
                started_at, finished_at, actor, actor_email, subject, subject_email, group_name, action, outcome
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (now, None if outcome == "Unknown" else now, actor["id"], actor["email"],
              subject["id"], subject.get("email") or "", group_name, action, outcome)).lastrowid

    def record_archive_change(self, connection, actor, subject, archived):
        action = "archive account" if archived else "restore account"
        self._record(connection, actor, subject, "Lab access", action, "Applied")

    def is_archived(self, connection, subject):
        latest = connection.execute("""
            SELECT action FROM membership_events
            WHERE subject = ? AND action IN ('archive account', 'restore account') AND outcome = 'Applied'
            ORDER BY id DESC LIMIT 1
        """, (subject,)).fetchone()
        return latest is not None and latest["action"] == "archive account"

    def archived_subjects(self):
        with self.connection() as connection:
            return {row["subject"] for row in connection.execute("""
                SELECT event.subject
                FROM membership_events AS event
                JOIN (
                    SELECT MAX(id) AS id FROM membership_events
                    WHERE action IN ('archive account', 'restore account') AND outcome = 'Applied'
                    GROUP BY subject
                ) AS latest USING (id)
                WHERE event.action = 'archive account'
            """)}

    def has_unresolved_access_change(self, connection, subject):
        return connection.execute("""
            SELECT 1 FROM membership_events
            WHERE subject = ? AND outcome = 'Unknown'
                AND action IN ('grant', 'revoke', 'accept invitation', 'delete pending account')
            LIMIT 1
        """, (subject,)).fetchone() is not None

    @staticmethod
    def uncertain_admissions(db):
        return {row["subject"] for row in db.execute("""
            SELECT DISTINCT subject FROM membership_events
            WHERE group_name='Lab access' AND outcome='Unknown'
              AND action IN ('grant','revoke','accept invitation')
        """)}

    def finish(self, event_id, outcome):
        with self.connection() as connection:
            self.complete(connection, event_id, outcome)

    def latest(self):
        with self.connection() as connection:
            return connection.execute("""
                SELECT * FROM membership_events ORDER BY id DESC LIMIT 50
            """).fetchall()

    def has_admission_history(self, connection, subject):
        return connection.execute(f"""
            SELECT 1 FROM ({ADMITTED_SUBJECTS}) WHERE subject = ? LIMIT 1
        """, (subject,)).fetchone() is not None

    def admitted_subjects(self):
        with self.connection() as connection:
            return {row["subject"] for row in connection.execute(ADMITTED_SUBJECTS)}

    def has_pending_removal(self, connection, subject):
        return connection.execute("""
            SELECT 1 FROM membership_events
            WHERE subject = ? AND action = 'delete pending account' AND outcome = 'Unknown'
            LIMIT 1
        """, (subject,)).fetchone() is not None
