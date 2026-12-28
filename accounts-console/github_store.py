"""Durable GitHub intent shared by Accounts and its single membership worker."""
from datetime import datetime, timezone
import time


OWNER_CHECK_TTL = 600


def initialize(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS github_access (
            subject TEXT PRIMARY KEY,
            account_id INTEGER UNIQUE,
            login TEXT,
            wanted INTEGER NOT NULL CHECK(wanted IN (0,1)),
            managed INTEGER NOT NULL DEFAULT 0 CHECK(managed IN (0,1)),
            invitation_id INTEGER,
            state TEXT NOT NULL,
            revision INTEGER NOT NULL DEFAULT 1,
            due INTEGER,
            failures INTEGER NOT NULL DEFAULT 0,
            checked_at INTEGER,
            CHECK ((login IS NULL) = (account_id IS NULL)),
            CHECK (managed = 0 OR account_id IS NOT NULL)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS github_authorizations (
            subject TEXT PRIMARY KEY,
            revision INTEGER NOT NULL,
            state_digest TEXT NOT NULL UNIQUE,
            browser_digest TEXT NOT NULL,
            login TEXT NOT NULL,
            verifier TEXT NOT NULL,
            expires INTEGER NOT NULL
        )
    """)


def get(db, subject):
    return db.execute("SELECT * FROM github_access WHERE subject = ?", (subject,)).fetchone()


def paused(db):
    row = db.execute("""
        SELECT action FROM membership_events WHERE group_name='GitHub'
            AND subject='braingeneers' AND action IN ('pause grants','resume grants')
        ORDER BY id DESC LIMIT 1
    """).fetchone()
    return bool(row and row["action"] == "pause grants")


def unresolved(row):
    return bool(row and (row["wanted"] or row["managed"] or row["state"] in ("sending", "uncertain", "review")))


def owner_check_expired(row):
    return bool(row and row["state"] == "owner_check" and row["due"] + OWNER_CHECK_TTL <= time.time())


def expire_owner_checks(audit, db):
    """Release stale reservations even if the worker is offline or rate limited."""
    now = int(time.time())
    expired = db.execute("""
        UPDATE github_access SET state='owner_error', account_id=NULL, login=NULL,
            checked_at=?, due=NULL, revision=revision+1
        WHERE state='owner_check' AND wanted=0 AND managed=0 AND due<=?
        RETURNING subject
    """, (now, now - OWNER_CHECK_TTL))
    for row in expired:
        audit._record(db, {"id": "accounts-console", "email": ""}, {"id": row["subject"]}, "GitHub",
                      "verify owner", "Expired")


def can_start_owner_link(row):
    """A proof of an existing owner role cannot replace a grant or a linked ID."""
    if not row:
        return True
    if unresolved(row):
        return False
    return owner_check_expired(row) or (row["account_id"] is None and row["state"] in (
        "off", "owner_link", "owner_denied", "owner_error",
    ))


def start_owner_link(db, subject):
    # Give the OAuth proof its own revision, even on a retry. A concurrent
    # membership request must never be able to consume this callback.
    db.execute("""
        INSERT INTO github_access(subject, wanted, state) VALUES (?, 0, 'owner_link')
        ON CONFLICT(subject) DO UPDATE SET state='owner_link', account_id=NULL, login=NULL, revision=revision+1,
            checked_at=NULL, due=NULL, failures=0
    """, (subject,))


def request(db, subject, grant):
    """Change the desired entitlement. Never infer ownership from a login."""
    row = get(db, subject)
    if not row:
        if grant:
            db.execute("INSERT INTO github_access(subject, wanted, state) VALUES (?, 1, 'link')", (subject,))
        return
    if row["state"] == "owner":
        # This ID was linked for attribution only. Even a later full lab
        # grant or withdrawal cannot make it a managed organization member.
        return
    if row["state"].startswith("owner_"):
        # Invalidate a pending proof. A new membership grant requires a new
        # OAuth sign-in, never the ID from an unfinished owner check.
        db.execute("DELETE FROM github_authorizations WHERE subject=?", (subject,))
        db.execute("""
            UPDATE github_access SET account_id=NULL, login=NULL, wanted=?, state=?,
                due=NULL, failures=0, checked_at=NULL, revision=revision+1 WHERE subject=?
        """, (grant, "link" if grant else "off", subject))
        return
    if bool(row["wanted"]) == grant:
        return
    if grant:
        if unresolved(row):
            raise ValueError("Finish the previous removal before authorizing GitHub again.")
        state = "check" if row["account_id"] else "link"
    elif row["state"] in ("sending", "uncertain", "review", "protected"):
        # Keep an outstanding POST visible until it has been reconciled.
        state = row["state"]
    elif row["managed"]:
        state = "removing"
    elif row["state"] in ("existing", "outside", "adopting"):
        state = "existing" if row["state"] == "adopting" else row["state"]
    else:
        state = "off"
    db.execute("DELETE FROM github_authorizations WHERE subject = ?", (subject,))
    due = int(time.time()) if (state in ("check", "removing", "sending", "uncertain", "review")
                               or row["managed"]) else None
    db.execute("""
        UPDATE github_access SET wanted=?, state=?, due=?, failures=0, revision=revision+1
        WHERE subject=?
    """, (grant, state, due, subject))


STATUS = {
    "off": ("Off", "No managed GitHub access."),
    "owner_link": ("Ready to link", "Sign in to verify an existing organization owner account."),
    "owner_check": ("Checking owner role", "GitHub sign-in succeeded. Accounts is checking the owner role in braingeneers. If this takes more than ten minutes, refresh to try again."),
    "owner": ("Owner linked", "GitHub confirmed this account was a braingeneers owner when checked. Accounts does not manage this membership."),
    "owner_denied": ("Owner not verified", "GitHub did not confirm an active, direct owner of braingeneers. No account was linked or invited."),
    "owner_error": ("Verification incomplete", "Accounts could not finish the owner check. No account was linked or invited. Try signing in again."),
    "link": ("Ready to connect", "Verify the GitHub account to request organization membership."),
    "check": ("Checking membership", "Accounts will check for existing membership before inviting this account."),
    "sending": ("Sending invitation", "Waiting for GitHub to confirm the invitation."),
    "pending": ("Invitation sent", "Accept the invitation on GitHub within seven days. Accounts checks for acceptance automatically."),
    "active": ("Active", "Accounts manages this GitHub organization membership."),
    "existing": ("Existing member", "Membership was granted separately. Review ownership before taking over removal."),
    "adopting": ("Verifying member", "Checking that this is an ordinary direct membership before managing it."),
    "outside": ("Other invitation", "An invitation already exists outside Accounts. Ask an organization owner to review it."),
    "protected": ("Owner review needed", "Protected or indirect access requires review by a GitHub organization owner."),
    "uncertain": ("Check with an owner", "GitHub may have received the invitation. Accounts cannot safely attribute the result."),
    "missing": ("No active invitation", "Membership ended or GitHub declined or expired the invitation. Check two-factor authentication, organization policy and available seats before inviting again."),
    "review": ("Owner review needed", "GitHub access changed during a request. An organization owner must review the membership or invitation. Accounts will check again without removing it."),
    "removing": ("Removal pending", "Waiting for GitHub to confirm removal."),
    "deleting": ("Removal in progress", "Waiting for the result from GitHub."),
    "confirming": ("Verifying removal", "GitHub accepted the removal. Accounts will check that access is gone."),
    "cancel_race": ("Checking acceptance", "The invitation may have been accepted during cancellation."),
    "removed": ("Removed", "No managed membership or invitation remains."),
}


def label(row):
    if owner_check_expired(row):
        return STATUS["owner_error"][0]
    if row and row["failures"]:
        return "Removal delayed" if not row["wanted"] else "Check delayed"
    return STATUS[row["state"] if row else "off"][0]


def describe(row, *, enabled, full, manager, self_view, designated=False, grants_paused=False,
             owner_eligible=False):
    state = row["state"] if row else "off"
    unconfirmed = state == "owner_check"
    if owner_check_expired(row):
        state = "owner_error"
    wanted = bool(row and row["wanted"])
    owner_form = enabled and self_view and owner_eligible and can_start_owner_link(row)
    owner_check = state == "owner_check"
    actions = []
    if manager and not self_view and state != "owner" and not unconfirmed:
        if enabled and full and not wanted and not unresolved(row):
            actions.append(("grant", "Enable GitHub"))
        if enabled and full and wanted and designated and state == "existing":
            actions.append(("adopt", "Manage this membership"))
        if enabled and full and wanted and state == "missing":
            actions.append(("retry", "Send a new invitation"))
        if wanted:
            actions.append(("remove", "Revoke GitHub" if row["managed"] else "Disable GitHub in Accounts"))
        if enabled and row and row["account_id"] and (wanted or unresolved(row)):
            actions.append(("check", "Check again"))
    detail = STATUS[state][1]
    if row and row["failures"]:
        detail = "The last check failed. Accounts will retry. " + detail
    if grants_paused and state != "owner":
        detail = "New GitHub grants are paused. The worker continues to process removals."
    elif not enabled and state != "owner":
        detail = "GitHub is paused. Removals are saved and will run when processing resumes. Verify outstanding access before closing this account."
    return dict(
        present=row is not None, login=row["login"] if row and not unconfirmed else None,
        account_id=row["account_id"] if row and not unconfirmed else None,
        revision=row["revision"] if row else 0,
        label="Ready to link" if owner_form and state == "off" else label(row), detail=detail, actions=actions,
        owner_form=owner_form, owner_check=owner_check, owner_linked=state == "owner",
        can_connect=enabled and full and self_view and wanted and state == "link",
        warning=bool(row and (row["failures"] or state in ("uncertain", "protected", "outside", "missing", "review",
                                                           "owner_denied", "owner_error"))),
        checked_at=(datetime.fromtimestamp(row["checked_at"], timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
                    if row and row["checked_at"] else None),
        pending=state == "pending", active=state == "active",
    )
