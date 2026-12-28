"""Reconcile approved, explicitly linked memberships with one GitHub organization."""
import argparse
import fcntl
import json
import logging
import os
from pathlib import Path
import sqlite3
import time

from app import configured_audit, configured_keycloak, group_settings
from github_client import GitHubError, GitHubOrg
from github_inventory import compare
import github_store
from keycloak import KeycloakError
import membership


ORG_ID = 44212691
ACTOR = {"id": "accounts-github-worker", "email": ""}
PENDING_INTERVAL = 120
MEMBER_INTERVAL = 1800


def configured_org():
    return GitHubOrg(int(os.environ["ACCOUNTS_GITHUB_APP_ID"]),
                     int(os.environ["ACCOUNTS_GITHUB_INSTALLATION_ID"]), ORG_ID,
                     Path(os.environ["ACCOUNTS_GITHUB_KEY_FILE"]).read_bytes())


class Worker:
    """One process per Accounts state volume. Never hold a DB lock across GitHub calls."""

    def __init__(self, audit, keycloak, lab, github, *, approver=None):
        self.audit, self.keycloak, self.lab, self.github = audit, keycloak, lab, github
        self.approver = approver
        self.blocked_until = 0
        self.next_sweep = 0
        self.members = []

    def _event(self, db, row, state, invitation_id):
        subject = {"id": row["subject"], "email": ""}
        action = f"membership for ID {row['account_id']}"
        if invitation_id:
            action += f" (invitation {invitation_id})"
        self.audit._record(db, ACTOR, subject, "GitHub", action, github_store.STATUS[state][0])

    def _save(self, row, state, *, delay=None, managed=False, invitation_id=None, sent=False):
        now = int(time.time())
        with self.audit.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            current = github_store.get(db, row["subject"])
            if state == "sending" and github_store.paused(db):
                return None
            if current["revision"] != row["revision"]:
                # Revoke can win while POST is in flight. Keep the returned
                # invitation ID so the next pass can cancel this exact grant.
                if not (sent and current["state"] == "sending" and current["account_id"] == row["account_id"]):
                    return None
                if not current["wanted"]:
                    state, delay = ("removing" if managed else state), 0
                    if state == "missing":
                        state, delay = "off", None
            changed = (current["state"], current["login"], current["managed"], current["invitation_id"]) != (
                state, row["login"], managed, invitation_id)
            db.execute("""
                UPDATE github_access SET state=?, login=?, managed=?, invitation_id=?,
                    checked_at=?, due=?, failures=0, revision=revision+?
                WHERE subject=?
            """, (state, row["login"], managed, invitation_id, now,
                  None if delay is None else now + delay, int(changed), row["subject"]))
            if changed:
                self._event(db, current, state, invitation_id or current["invitation_id"])
            return dict(github_store.get(db, row["subject"]))

    def _current(self, row):
        with self.audit.connection() as db:
            current = github_store.get(db, row["subject"])
            return current["revision"] == row["revision"]

    def _respect_rate_limit(self, error):
        retry = getattr(error, "retry_after", None)
        if retry is not None or getattr(error, "status", None) == 429:
            self.blocked_until = int(time.time()) + max(60, retry or 0)

    def _delay(self, row, error):
        now = int(time.time())
        self._respect_rate_limit(error)
        due = max(self.blocked_until, now + min(3600, 30 * 2 ** min(7, row["failures"])))
        with self.audit.connection() as db:
            changed = db.execute("""
                UPDATE github_access SET due=?, failures=failures+1 WHERE subject=? AND revision=?
            """, (due, row["subject"], row["revision"])).rowcount
            if changed and not row["failures"]:
                self.audit._record(db, ACTOR, {"id": row["subject"]}, "GitHub", "provider check", "Retrying")
        logging.warning("Membership check delayed (%s, status %s)", type(error).__name__,
                        getattr(error, "status", None))

    def _eligible(self, subject, revision=None):
        # Authorization checks are independent of GitHub. In particular, an
        # unlinked full member can have an operator waiver to retire.
        with self.audit.connection() as db:
            before = membership.lookup(db, subject)
            version = self.audit.last_lab_event(db, subject)
        user = self.keycloak.user(subject)
        admitted = membership.admitted(self.keycloak, user, subject, self.lab)
        with self.audit.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if (self.audit.last_lab_event(db, subject) != version
                    or membership.lookup(db, subject) != before
                    or (revision is not None and github_store.get(db, subject)["revision"] != revision)):
                return False
            if not admitted:
                target = user or {"id": subject}
                membership.retire_if_active(self.audit, db, target, ACTOR)
                return False
            if before.level != "full" or self.audit.is_archived(db, subject):
                github_store.request(db, subject, False)
                return False
        return True

    def check_one_member(self):
        now = int(time.time())
        if not self.members and now >= self.next_sweep:
            with self.audit.connection() as db:
                self.members = [r["subject"] for r in db.execute(
                    "SELECT subject FROM lab_membership WHERE level='full' ORDER BY subject"
                )]
            self.next_sweep = now + MEMBER_INTERVAL
        if not self.members:
            return False
        try:
            self._eligible(self.members.pop())
        except KeycloakError as error:
            logging.warning("Lab membership review deferred (status %s)", error.status)
        return True

    def _invite(self, row):
        if not self._eligible(row["subject"], row["revision"]):
            return
        # A crash or timeout after this commit must not silently replay
        # the POST or claim an invitation sent independently by an owner.
        sending = self._save(row, "sending", delay=60)
        if sending is None or not self._current(sending):
            return
        try:
            invitation = self.github.invite(row["account_id"])
        except GitHubError as error:
            if error.status in (400, 401, 403, 404, 422, 429):
                self._save(sending, "missing" if sending["wanted"] else "off", sent=True)
            else:
                self._save(sending, "uncertain", delay=60, sent=True)
            self._respect_rate_limit(error)
            return
        self._save(sending, "pending", delay=PENDING_INTERVAL, managed=True, invitation_id=invitation, sent=True)

    def _remove(self, row, *, invitation=None):
        # Commit the attempted effect first. A process exit after DELETE or
        # an ambiguous response must never delete a newly restored membership.
        deleting = self._save(row, "deleting", delay=60, managed=True, invitation_id=invitation)
        if not deleting:
            return
        try:
            if invitation is not None:
                self.github.cancel(invitation)
            else:
                self.github.remove(row["login"])
        except GitHubError as error:
            if error.status == 404 and invitation is not None:
                # Acceptance may have raced cancellation. Only a fresh
                # direct-membership check can authorize its removal.
                self._save(deleting, "cancel_race", delay=5, managed=True, invitation_id=invitation)
            elif error.status in (401, 403, 429):
                retry = self._save(deleting, "removing", delay=60, managed=True, invitation_id=invitation)
                if retry:
                    self._delay(retry, error)
            else:
                self._delay(deleting, error)
            return
        self._save(deleting, "confirming", delay=5, managed=True, invitation_id=invitation)

    def _review(self, row, state="review"):
        self._save(row, state, delay=MEMBER_INTERVAL, managed=row["managed"],
                   invitation_id=row["invitation_id"])

    def _verify_owner(self, row):
        """Confirm an OAuth identity without entering membership reconciliation."""
        subject = row["subject"]
        state = "owner_error"
        designated = False
        try:
            if not github_store.owner_check_expired(row):
                record = self.github.membership(row["login"], read_only=True)
                if (record and record["state"] == "active" and record["role"] == "admin"
                        and record["direct_membership"] and not record["enterprise_teams_providing_indirect_membership"]
                        and record["user"]["id"] == row["account_id"]):
                    user = self.keycloak.user(subject)
                    groups = self.keycloak.user_groups(subject) if membership.verified(user) else set()
                    designated = (self.approver in groups and self.lab in groups
                                  and user.get("id") == subject and self.keycloak.is_linked(subject))
                    state = "owner"
                else:
                    state = "owner_denied"
        except (GitHubError, KeycloakError) as error:
            self._respect_rate_limit(error)
            logging.warning("Owner verification failed (%s, status %s)", type(error).__name__, error.status)

        # Discard unconfirmed IDs so another profile can prove its own login.
        # A changed grant or a newer sign-in wins over an old response.
        with self.audit.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if state == "owner" and (
                github_store.owner_check_expired(row) or github_store.paused(db)
                or not membership.can_link_owner(self.audit, db, subject, designated=designated)
            ):
                state = "owner_error"
            confirmed = state == "owner"
            changed = db.execute("""
                UPDATE github_access SET state=?, account_id=?, login=?, checked_at=?, due=NULL, revision=revision+1
                WHERE subject=? AND revision=? AND state='owner_check' AND wanted=0 AND managed=0
            """, (state, row["account_id"] if confirmed else None, row["login"] if confirmed else None,
                  int(time.time()), subject, row["revision"])).rowcount
            if changed:
                action = f"link owner ID {row['account_id']}" if confirmed else "verify owner"
                self.audit._record(db, ACTOR, {"id": subject}, "GitHub", action, github_store.STATUS[state][0])

    def _reconcile(self, row):
        if row["wanted"] and not self._eligible(row["subject"], row["revision"]):
            return
        user = self.github.user(row["account_id"])
        row["login"] = user["login"]
        record = self.github.membership(row["login"])
        if record and record["user"]["id"] != row["account_id"]:
            raise GitHubError()
        owned = bool(row["managed"])
        unknown = row["state"] in ("sending", "uncertain")
        retry_cancel = row["state"] == "deleting" and row["invitation_id"] and (
            not record or record["state"] == "pending")
        review = (unknown or row["state"] in ("review", "confirming")
                  or (row["state"] == "deleting" and not retry_cancel)
                  or (owned and row["state"] == "protected"))
        if record and review:
            self._review(row)
            return
        if record and (record["role"] != "member" or record["enterprise_teams_providing_indirect_membership"]
                       or (record["state"] == "active" and not record["direct_membership"])):
            # Ownership changes, elevated roles and indirect grants are
            # never ours to remove, even if we originally sent an invite.
            self._review(row, "protected")
            return
        if record and record["state"] == "active":
            if row["wanted"] and (owned or row["state"] == "adopting"):
                self._save(row, "active", delay=MEMBER_INTERVAL, managed=True)
            elif not row["wanted"] and owned:
                self._remove(row)
            else:
                self._save(row, "existing", delay=MEMBER_INTERVAL if row["wanted"] else None)
            return

        invitations = self.github.invitations()
        # Membership GET addresses a mutable login. A rename between the
        # numeric lookup and a 404 must never count as verified absence.
        if self.github.user(row["account_id"])["login"].lower() != row["login"].lower():
            raise GitHubError()
        matching = [i for i in invitations if (i["login"] or "").lower() == row["login"].lower()]
        known = next((i for i in invitations if i["id"] == row["invitation_id"]), None)
        if (matching or known) and (review or row["state"] == "cancel_race"):
            self._review(row)
        elif known:
            if matching != [known] or known["role"] != "direct_member":
                self._review(row, "protected")
            elif row["wanted"]:
                self._save(row, "pending", delay=PENDING_INTERVAL, managed=True, invitation_id=known["id"])
            else:
                self._remove(row, invitation=known["id"])
        elif record or matching:
            # A membership can report pending before the list is updated.
            # Never cancel an invitation without its returned ID.
            if owned and (matching or row["state"] == "cancel_race"):
                self._review(row)
            elif owned:
                self._save(row, row["state"], delay=PENDING_INTERVAL, managed=True,
                           invitation_id=row["invitation_id"])
            else:
                self._save(row, "outside", delay=PENDING_INTERVAL if row["wanted"] else None)
        elif (owned or unknown or row["state"] == "review") and any(
                member["id"] == row["account_id"] for member in self.github.members()):
            # Confirm disappearance by stable ID even if an individual
            # membership read was masked or the two snapshots disagree.
            raise GitHubError()
        elif unknown:
            # No positive evidence ties an ambiguous POST to a GitHub grant.
            # Require a fresh read before permitting a manual retry.
            if row["state"] == "sending":
                self._save(row, "uncertain", delay=PENDING_INTERVAL)
            else:
                self._save(row, "missing" if row["wanted"] else "removed")
        elif not row["wanted"]:
            self._save(row, "removed")
        elif row["state"] == "check":
            self._invite(row)
        else:
            # Expiry, external removal, or a lost adoption target never
            # cause an automatic reinvitation.
            self._save(row, "missing")

    def run_one(self):
        now = int(time.time())
        if now < self.blocked_until:
            return False
        with self.audit.connection() as db:
            row = db.execute("""
                SELECT * FROM github_access WHERE due<=? AND account_id IS NOT NULL AND state != 'owner'
                    AND (NOT ? OR wanted=0 OR state NOT IN ('check','adopting'))
                ORDER BY wanted, due, subject LIMIT 1
            """, (now, github_store.paused(db))).fetchone()
        if row is None:
            return False
        if row["state"] == "owner_check":
            self._verify_owner(row)
            return True
        try:
            self._reconcile(dict(row))
        except (GitHubError, KeycloakError) as error:
            self._delay(row, error)
        return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    options = parser.add_mutually_exclusive_group(required=True)
    options.add_argument("--run", action="store_true", help="Run the membership worker, including approved writes")
    options.add_argument("--check", action="store_true", help="Verify read access without changing memberships")
    options.add_argument("--inventory", action="store_true", help="Compare GitHub and Accounts by verified ID")
    args = parser.parse_args()
    github = configured_org()
    if args.inventory:
        path = Path(os.environ.get("ACCOUNTS_AUDIT_FILE", "/state/audit.sqlite"))
        with sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True) as db:
            db.row_factory = sqlite3.Row
            print(json.dumps(compare(github, db), indent=2))
        return
    if args.check:
        github.invitations()
        github.members(role="admin", read_only=True)
        print("Verified the braingeneers GitHub App installation, invitation visibility and read-only owner lookup.")
        return
    audit = configured_audit()
    with Path(audit.path).with_suffix(".worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        lab, approver, _ = group_settings()
        worker = Worker(audit, configured_keycloak(), lab, github, approver=approver)
        heartbeat = Path(audit.path).with_suffix(".worker.heartbeat")
        while True:
            heartbeat.touch()
            worked = worker.run_one()
            reviewed = worker.check_one_member()
            time.sleep(1 if worked or reviewed else 5)


if __name__ == "__main__":
    main()
