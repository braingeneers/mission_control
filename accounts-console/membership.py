"""Accounts-specific privileges. Keycloak remains authoritative for lab admission."""
from calendar import monthrange
from dataclasses import dataclass
from datetime import datetime, timezone
import time

import github_store
from keycloak import KeycloakError


LEVELS = ("full", "guest")


def initialize(connection):
    connection.execute("""
        CREATE TABLE IF NOT EXISTS lab_membership (
            subject TEXT PRIMARY KEY,
            level TEXT NOT NULL CHECK(level IN ('full', 'guest', 'revoked')),
            full_since INTEGER,
            early INTEGER NOT NULL DEFAULT 0 CHECK(early IN (0, 1)),
            CHECK ((level = 'full') = (full_since IS NOT NULL)),
            CHECK (early = 0 OR level = 'full')
        )
    """)
    github_store.initialize(connection)


def verified(user):
    return bool(user and user.get("enabled") is True and user.get("emailVerified") is True and user.get("email"))


def admitted(keycloak, user, subject, lab):
    if user is None:
        # A single masked 404 must not trigger a destructive removal.
        if subject in keycloak.group_members(lab):
            raise KeycloakError()
        return False
    if (user.get("id") != subject or type(user.get("enabled")) is not bool
            or type(user.get("emailVerified")) is not bool):
        raise KeycloakError()
    return verified(user) and keycloak.is_linked(subject) and lab in keycloak.user_groups(subject)


def month_later(start):
    date = datetime.fromtimestamp(start, timezone.utc)
    year, month = date.year + (date.month == 12), date.month % 12 + 1
    return date.replace(year=year, month=month, day=min(date.day, monthrange(year, month)[1]))


@dataclass(frozen=True)
class Member:
    level: str = "legacy"
    full_since: int | None = None
    early: bool = False

    def can_manage(self, designated=False):
        # Preserve pre-rollout operator appointments only for unclassified
        # members. A guest, regrant or demotion always has an explicit row.
        if self.level == "legacy":
            return designated
        return self.level == "full" and (self.early or time.time() >= month_later(self.full_since).timestamp())

    def note(self, designated=False):
        if self.level == "guest":
            return "Guest web access only. No Accounts or managed GitHub access."
        if self.level == "revoked":
            return "Lab access has been withdrawn."
        if self.can_manage(designated):
            return "Can invite people and manage access."
        if self.level == "legacy":
            return "Existing access is unchanged. Assign a level to start the new membership policy."
        return f"Can manage access from {month_later(self.full_since):%Y-%m-%d %H:%M UTC}."


def lookup(connection, subject):
    row = connection.execute(
        "SELECT level, full_since, early FROM lab_membership WHERE subject = ?", (subject,)
    ).fetchone()
    return Member(*row) if row else Member()


def can_link_owner(audit, db, subject, *, designated):
    """Only an existing designated manager can request this read-only proof."""
    return (designated and lookup(db, subject).can_manage(designated)
            and not audit.is_archived(db, subject)
            and not audit.has_unresolved_access_change(db, subject))


def prepare(connection, subject):
    # Commit before the remote grant. An uncertain Keycloak result must
    # never let a new (possibly guest) account fall back to legacy access.
    set_level(connection, subject, "revoked")


def set_level(connection, subject, level, *, github=False):
    """Call in the same transaction as the grant or removal record."""
    if level not in (*LEVELS, "revoked"):
        raise ValueError("Invalid membership level")
    if lookup(connection, subject).level == level:
        return
    since = int(time.time()) if level == "full" else None
    connection.execute("""
        INSERT INTO lab_membership(subject, level, full_since) VALUES (?, ?, ?)
        ON CONFLICT(subject) DO UPDATE SET level=excluded.level, full_since=excluded.full_since, early=0
    """, (subject, level, since))
    if level != "full" or github:
        github_store.request(connection, subject, level == "full")


def invalidate_invitations(connection, target, *, github_only=False):
    # Invitations may be disabled at the time of removal.
    columns = {r["name"] for r in connection.execute("PRAGMA table_info(invitations)")}
    if not columns or (github_only and "github" not in columns):
        return
    condition = "AND github=1" if github_only else ""
    connection.execute(f"""
        UPDATE invitations SET invalidated_at = ?
        WHERE consumed_at IS NULL AND invalidated_at IS NULL AND
              (bound_subject = ? OR email = ?) {condition}
    """, (datetime.now(timezone.utc).isoformat(timespec="seconds"), target["id"],
          (target.get("email") or "").strip().lower()))


def withdraw(connection, target):
    """Prevent old approvals and outstanding email links from restoring access."""
    subject = target["id"]
    set_level(connection, subject, "revoked")
    github_store.request(connection, subject, False)
    invalidate_invitations(connection, target)


def retire_if_active(audit, db, target, actor):
    if lookup(db, target["id"]).level in LEVELS:
        withdraw(db, target)
        audit._record(db, actor, target, "Lab access", "withdraw ineligible member", "Applied")
