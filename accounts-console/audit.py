from contextlib import contextmanager
from datetime import datetime, timezone
import sqlite3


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

    @contextmanager
    def connection(self):
        connection = sqlite3.connect(self.path, timeout=5)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def start(self, actor, subject, group_name, action):
        with self.connection() as connection:
            return connection.execute("""
                INSERT INTO membership_events (
                    started_at, actor, actor_email, subject, subject_email, group_name, action, outcome
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'Unknown')
            """, (timestamp(), actor["id"], actor["email"], subject["id"],
                  subject.get("email") or "", group_name, action)).lastrowid

    def finish(self, event_id, outcome):
        with self.connection() as connection:
            connection.execute("""
                UPDATE membership_events SET finished_at = ?, outcome = ? WHERE id = ?
            """, (timestamp(), outcome, event_id))

    def latest(self):
        with self.connection() as connection:
            return connection.execute("""
                SELECT * FROM membership_events ORDER BY id DESC LIMIT 50
            """).fetchall()
