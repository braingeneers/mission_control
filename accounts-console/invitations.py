import hashlib
import secrets
from time import time

from audit import timestamp
import github_store
import membership


INVITATION_LIFETIME = 7 * 24 * 60 * 60
LIVE = "expires_at > ? AND consumed_at IS NULL AND invalidated_at IS NULL"


class InvitationUnavailable(ValueError):
    """The invitation cannot be redeemed by this account."""


def token_digest(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def normalized_email(email):
    # Match Keycloak's case-insensitive realm email comparison without alias expansion.
    return email.strip().lower()


class Invitations:
    def __init__(self, audit):
        self.audit = audit
        with audit.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("""
                CREATE TABLE IF NOT EXISTS invitations (
                    digest TEXT PRIMARY KEY,
                    email TEXT NOT NULL,
                    inviter TEXT NOT NULL,
                    inviter_email TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL,
                    delivery TEXT NOT NULL DEFAULT 'Unknown'
                        CHECK (delivery IN ('Unknown', 'Queued', 'Rejected')),
                    bound_subject TEXT,
                    event_id INTEGER REFERENCES membership_events(id),
                    mailbox_proof INTEGER NOT NULL DEFAULT 0 CHECK (mailbox_proof IN (0, 1)),
                    consumed_at TEXT,
                    invalidated_at TEXT,
                    CHECK ((bound_subject IS NULL) = (event_id IS NULL)),
                    CHECK (consumed_at IS NULL OR (bound_subject IS NOT NULL AND invalidated_at IS NULL))
                )
            """)
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(invitations)")}
            if "mailbox_proof" not in columns:
                connection.execute("""
                    ALTER TABLE invitations ADD COLUMN
                    mailbox_proof INTEGER NOT NULL DEFAULT 0 CHECK (mailbox_proof IN (0, 1))
                """)
            if "level" not in columns:
                connection.execute("""
                    ALTER TABLE invitations ADD COLUMN level TEXT NOT NULL DEFAULT 'legacy'
                    CHECK (level IN ('legacy', 'full', 'guest'))
                """)
            if "github" not in columns:
                connection.execute("""
                    ALTER TABLE invitations ADD COLUMN github INTEGER NOT NULL DEFAULT 0 CHECK (github IN (0, 1))
                """)

    def create(self, email, actor, *, mailbox_proof=False, level="full", github=False, authorize=None):
        """Persist an invitation and return its one-time bearer token."""
        recipient = normalized_email(email)
        if level not in membership.LEVELS:
            raise ValueError("Invalid invitation level")
        if not recipient:
            raise ValueError("Invitation recipient is empty")
        token = secrets.token_urlsafe(32)
        with self.audit.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if authorize:
                authorize(connection)
            now = int(time())
            duplicate = connection.execute(
                f"SELECT 1 FROM invitations WHERE email = ? AND {LIVE}", (recipient, now),
            ).fetchone()
            if duplicate is not None:
                raise InvitationUnavailable()
            connection.execute("""
                INSERT INTO invitations
                    (digest, email, inviter, inviter_email, created_at, expires_at, mailbox_proof, level, github)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (token_digest(token), recipient, actor["id"], actor["email"],
                  now, now + INVITATION_LIFETIME, mailbox_proof, level,
                  github and level == "full" and not github_store.paused(connection)))
        return token

    def mark_delivery(self, digest, queued=True, uncertain=False):
        """Record queue acceptance or invalidate an invitation when the queue rejected it."""
        if uncertain:
            return
        with self.audit.connection() as connection:
            if queued:
                connection.execute("""
                    UPDATE invitations SET delivery = 'Queued' WHERE digest = ? AND delivery = 'Unknown'
                """, (digest,))
            else:
                connection.execute("""
                    UPDATE invitations SET delivery = 'Rejected', invalidated_at = ?
                    WHERE digest = ? AND delivery = 'Unknown' AND consumed_at IS NULL
                """, (timestamp(), digest))

    @staticmethod
    def _pending(connection, digest):
        return connection.execute(
            f"SELECT * FROM invitations WHERE digest = ? AND {LIVE}", (digest, int(time())),
        ).fetchone()

    def lookup(self, digest):
        """Return an unexpired, unconsumed invitation, including any existing subject binding."""
        with self.audit.connection() as connection:
            return self._pending(connection, digest)

    def pending(self):
        """List live invitation records for the approver console."""
        with self.audit.connection() as connection:
            return connection.execute(
                f"SELECT * FROM invitations WHERE {LIVE} ORDER BY created_at DESC, rowid DESC", (int(time()),),
            ).fetchall()

    def revoke(self, digest, *, authorize=None):
        """Invalidate a live invitation without changing any granted membership or audit event."""
        with self.audit.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if authorize:
                authorize(connection)
            changed = connection.execute(
                f"UPDATE invitations SET invalidated_at = ? WHERE digest = ? AND {LIVE}",
                (timestamp(), digest, int(time())),
            )
            return changed.rowcount == 1

    def _bind(self, digest, subject, new_member):
        with self.audit.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            invitation = self._pending(connection, digest)
            subject_id = subject["id"]
            if (invitation is None or not subject_id or invitation["email"] != normalized_email(subject["email"])
                    or invitation["bound_subject"] not in (None, subject_id)
                    or self.audit.has_pending_removal(connection, subject_id)
                    or self.audit.is_archived(connection, subject_id)):
                raise InvitationUnavailable()
            if invitation["bound_subject"] is None:
                if invitation["level"] != "legacy" and new_member and new_member():
                    membership.prepare(connection, subject_id)
                event_id = connection.execute("""
                    INSERT INTO membership_events (
                        started_at, actor, actor_email, subject, subject_email, group_name, action, outcome
                    ) VALUES (?, ?, ?, ?, ?, 'Lab access', 'accept invitation', 'Unknown')
                """, (timestamp(), invitation["inviter"], invitation["inviter_email"], subject_id,
                      subject["email"])).lastrowid
                connection.execute("""
                    UPDATE invitations SET bound_subject = ?, event_id = ? WHERE digest = ?
                """, (subject_id, event_id, digest))

    def redeem(self, digest, subject, apply, *, new_member=None):
        """Bind to the signed subject, run the idempotent grant, then consume the invitation.

        A callback that finds existing membership may return False. Exceptions leave the
        committed binding and Unknown audit event available to that subject for a retry.
        """
        self._bind(digest, subject, new_member)
        subject_id = subject["id"]
        with self.audit.connection() as connection:
            # Serialize application and terminal recording across workers. If this
            # transaction rolls back, the earlier, committed binding still holds.
            connection.execute("BEGIN IMMEDIATE")
            invitation = self._pending(connection, digest)
            if (invitation is None or invitation["bound_subject"] != subject["id"]
                    or self.audit.is_archived(connection, subject["id"])
                    or self.audit.superseded(connection, subject_id, "Lab access", invitation["event_id"])
                    or (membership.lookup(connection, subject_id).level == "revoked"
                        and github_store.unresolved(github_store.get(connection, subject_id)))):
                raise InvitationUnavailable()
            outcome = "Already applied" if apply() is False else "Applied"
            # A second invitation never elevates an existing member, resets
            # their tenure or reverses a separately withdrawn entitlement.
            if invitation["level"] != "legacy" and (
                outcome == "Applied" or membership.lookup(connection, subject_id).level == "revoked"
            ):
                membership.set_level(connection, subject_id, invitation["level"], github=invitation["github"])
            finished_at = timestamp()
            connection.execute("UPDATE invitations SET consumed_at = ? WHERE digest = ?", (finished_at, digest))
            connection.execute("""
                UPDATE membership_events SET finished_at = ?, outcome = ? WHERE id = ?
            """, (finished_at, outcome, invitation["event_id"]))
