"""Durable GitHub intent shared by Accounts and its single membership worker."""
from datetime import datetime, timezone
import time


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


def request(db, subject, grant):
    """Change the desired entitlement. Never infer ownership from a login."""
    row = get(db, subject)
    if not row:
        if grant:
            db.execute("INSERT INTO github_access(subject, wanted, state) VALUES (?, 1, 'link')", (subject,))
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
    if row and row["failures"]:
        return "Removal delayed" if not row["wanted"] else "Check delayed"
    return STATUS[row["state"] if row else "off"][0]


def describe(row, *, enabled, full, manager, self_view, designated=False, grants_paused=False):
    state = row["state"] if row else "off"
    wanted = bool(row and row["wanted"])
    actions = []
    if manager and not self_view:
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
    if grants_paused:
        detail = "New GitHub grants are paused. The worker continues to process removals."
    elif not enabled:
        detail = "GitHub is paused. Removals are saved and will run when processing resumes. Verify outstanding access before closing this account."
    return dict(
        present=row is not None, login=row["login"] if row else None, account_id=row["account_id"] if row else None,
        revision=row["revision"] if row else 0,
        label=label(row), detail=detail, actions=actions,
        can_connect=enabled and full and self_view and wanted and state == "link",
        warning=bool(row and (row["failures"] or state in ("uncertain", "protected", "outside", "missing", "review"))),
        checked_at=(datetime.fromtimestamp(row["checked_at"], timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
                    if row and row["checked_at"] else None),
        pending=state == "pending", active=state == "active",
    )
