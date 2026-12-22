import base64
import hashlib
import json
import tempfile
from time import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from flask import redirect, request, session
from joserfc import jwt
from joserfc.jwk import RSAKey
from requests import Response

from app import HOST, ORIGIN, PILOT_HOST, create_app
from audit import Audit
from invitation_web import NotificationDeliveryError
from keycloak import KeycloakError


ADMIN, MEMBER, GUEST, UNVERIFIED, UNLINKED = [str(UUID(int=n)) for n in range(1, 6)]
LAB, APPROVER, ROLE = [str(UUID(int=n)) for n in range(6, 9)]
CILOGON_SESSION = "Q3J1WlBrcGVqV0RJRnA0Uw"


class Directory:
    def __init__(self):
        self.records = {}
        for user_id, name in [(ADMIN, "Admin"), (MEMBER, "Member"), (GUEST, "Guest"),
                              (UNVERIFIED, "Unverified"), (UNLINKED, "Unlinked")]:
            self.records[user_id] = dict(
                id=user_id, username=name.lower(), firstName=name, email=name.lower() + "@example.org",
                enabled=True, emailVerified=user_id != UNVERIFIED,
            )
        self.memberships = {ADMIN: {LAB, APPROVER}, MEMBER: {LAB}, GUEST: set(),
                            UNVERIFIED: set(), UNLINKED: set()}
        self.writes = []
        self.fail = None
        self.mailbox_proofs = []
        self.mailbox_failure = None
        self.deleted = []
        self.delete_failure = None

    def user(self, user_id):
        return self.records.get(user_id)

    def users(self):
        return [user for user_id, user in self.records.items() if self.is_linked(user_id)]

    def is_linked(self, user_id):
        return user_id != UNLINKED

    def user_groups(self, user_id):
        return set(self.memberships[user_id])

    def group_members(self, group_id):
        return {user_id for user_id, groups in self.memberships.items() if group_id in groups}

    def set_membership(self, user_id, group_id, add):
        if self.fail:
            raise self.fail
        self.writes.append((user_id, group_id, add))
        if add:
            self.memberships[user_id].add(group_id)
        else:
            self.memberships[user_id].discard(group_id)

    def verify_invited_email(self, user_id, email, session_id):
        self.mailbox_proofs.append((user_id, email, session_id))
        if self.mailbox_failure:
            raise self.mailbox_failure
        if self.records[user_id]["email"] != email or session_id != CILOGON_SESSION:
            raise KeycloakError(409)
        self.records[user_id]["emailVerified"] = True

    def delete_pending_account(self, user_id, email):
        if self.delete_failure:
            raise self.delete_failure
        if self.records[user_id]["email"] != email or self.memberships[user_id]:
            raise KeycloakError(409)
        self.deleted.append(user_id)
        del self.records[user_id]
        del self.memberships[user_id]


class AccountsTest(unittest.TestCase):
    def setUp(self):
        self.state = tempfile.TemporaryDirectory()
        self.addCleanup(self.state.cleanup)
        self.audit = Audit(Path(self.state.name) / "audit.sqlite")
        self.directory = Directory()
        self.app = create_app(self.directory, self.audit, (LAB, APPROVER, {ROLE: "Research editor"}))
        self.app.testing = True
        self.client = self.app.test_client()

    def get(self, path, actor=None, host=HOST, **headers):
        if actor:
            headers["X-Forwarded-User"] = actor
        return self.client.get(path, base_url=f"https://{host}", headers=headers)

    def change(self, subject=GUEST, group=LAB, actor=ADMIN, action="grant", origin=ORIGIN):
        return self.client.post(
            f"/users/{subject}/groups/{group}", base_url=ORIGIN,
            headers={"Origin": origin, "X-Forwarded-User": actor}, data={"action": action},
        )

    def delete(self, subject=UNVERIFIED, actor=ADMIN, email=None, origin=ORIGIN):
        return self.client.post(
            f"/users/{subject}/delete", base_url=ORIGIN,
            headers={"Origin": origin, "X-Forwarded-User": actor},
            data={"email": email if email is not None else self.directory.records[subject]["email"]},
        )

    def archive(self, subject=GUEST, actor=ADMIN, action="archive", email=None, origin=ORIGIN):
        return self.client.post(
            f"/users/{subject}/archive", base_url=ORIGIN,
            headers={"Origin": origin, "X-Forwarded-User": actor},
            data={"action": action, "email": email if email is not None else self.directory.records[subject]["email"]},
        )

    def test_member_can_read_but_cannot_mutate(self):
        page = self.get("/", MEMBER)
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Lab access", page.data)
        self.assertNotIn(b"Approve access", page.data)
        self.assertEqual(self.get("/activity", MEMBER).status_code, 403)
        self.assertEqual(self.change(actor=MEMBER).status_code, 403)
        self.assertEqual(self.get("/", GUEST).status_code, 403)
        self.assertEqual(self.get("/", UNLINKED).status_code, 403)

    def test_only_gateway_subject_is_used(self):
        self.assertEqual(self.get("/", **{"X-User": ADMIN, "Authorization": "Bearer sample"}).status_code, 401)
        self.assertEqual(self.get("/", "service-account-accounts-console").status_code, 401)
        self.assertEqual(self.get("/", ADMIN, host=PILOT_HOST).data, b"Authenticated\n")
        self.assertEqual(self.get("/activity", ADMIN, host=PILOT_HOST.upper()).status_code, 404)
        self.assertEqual(self.get("/", ADMIN, host="other.example.test").status_code, 400)
        self.assertEqual(self.get("/healthz", host="localhost").status_code, 200)
        self.assertEqual(self.get("/healthz").status_code, 401)

    def test_approval_roles_and_revocation_are_applied_and_audited(self):
        page = self.get("/?tab=pending", ADMIN)
        self.assertIn(b"guest@example.org", page.data)
        self.assertIn(b"Email unverified", page.data)
        self.assertNotIn(b"unlinked@example.org", page.data)
        self.assertEqual(self.change(group=ROLE).status_code, 409)
        self.assertEqual(self.change().status_code, 303)
        self.assertEqual(self.get("/", GUEST).status_code, 200)
        self.assertEqual(self.change().status_code, 303)
        self.assertEqual(self.change(group=ROLE).status_code, 303)
        self.assertEqual(self.change(group=ROLE, action="revoke").status_code, 303)
        self.assertEqual(self.change(action="revoke").status_code, 303)
        self.assertEqual(self.get("/", GUEST).status_code, 403)
        self.assertEqual(self.directory.writes, [(GUEST, LAB, True), (GUEST, ROLE, True),
                                                 (GUEST, ROLE, False), (GUEST, LAB, False)])
        [event, *earlier] = self.audit.latest()
        self.assertEqual((event["actor"], event["subject"], event["action"], event["outcome"]),
                         (ADMIN, GUEST, "revoke", "Applied"))
        self.assertIn("Already applied", [item["outcome"] for item in earlier])
        self.assertIn(b"guest@example.org", self.get("/activity", ADMIN).data)

    def test_write_guards(self):
        self.assertEqual(self.change(subject=UNVERIFIED).status_code, 409)
        self.assertEqual(self.change(subject=UNLINKED).status_code, 404)
        self.assertEqual(self.change(group=APPROVER).status_code, 403)
        self.assertEqual(self.change(origin=f"https://{PILOT_HOST}").status_code, 403)
        self.assertEqual(self.change(subject=ADMIN, action="revoke").status_code, 409)
        self.directory.memberships[ADMIN].discard(APPROVER)
        self.assertEqual(self.change().status_code, 403)
        self.assertEqual(self.directory.writes, [])
        self.assertEqual(self.audit.latest(), [])

    def test_pending_account_deletion_confirms_exact_address_and_audits_approver(self):
        action = f"/users/{UNVERIFIED}/delete"
        self.assertIn(action.encode(), self.get("/?tab=pending", ADMIN).data)
        self.assertNotIn(action.encode(), self.get("/?tab=pending", MEMBER).data)
        self.assertEqual(self.get(action, MEMBER).status_code, 403)
        confirmation = self.get(action, ADMIN)
        self.assertEqual(confirmation.status_code, 200)
        self.assertEqual(confirmation.headers["Referrer-Policy"], "strict-origin")
        self.assertIn(b"unverified@example.org", confirmation.data)
        self.assertEqual(self.delete(actor=MEMBER).status_code, 403)
        self.assertEqual(self.delete(origin="null").status_code, 403)
        self.assertEqual(self.delete(email="old@example.org").status_code, 409)
        self.assertEqual(self.delete(subject=UNLINKED).status_code, 404)
        self.assertEqual(self.directory.deleted, [])
        self.assertEqual(self.audit.latest(), [])

        reply = self.delete()
        self.assertEqual((reply.status_code, reply.location), (303, "/?tab=pending&deleted=1"))
        self.assertEqual(self.directory.deleted, [UNVERIFIED])
        self.assertNotIn(b"unverified@example.org", self.get(reply.location, ADMIN).data)
        [event] = self.audit.latest()
        self.assertEqual((event["actor"], event["subject"], event["action"], event["outcome"]),
                         (ADMIN, UNVERIFIED, "delete pending account", "Applied"))

    def test_pending_account_deletion_rejects_current_and_former_members(self):
        self.assertEqual(self.delete(subject=ADMIN).status_code, 403)
        self.assertEqual(self.delete(subject=MEMBER).status_code, 409)
        self.assertEqual(self.change().status_code, 303)
        self.assertEqual(self.change(action="revoke").status_code, 303)
        self.assertNotIn(f"/users/{GUEST}/delete".encode(), self.get("/?tab=pending", ADMIN).data)
        self.assertEqual(self.delete(subject=GUEST).status_code, 409)
        self.assertEqual(self.directory.deleted, [])

    def test_pending_account_deletion_rejects_an_unresolved_approval(self):
        self.audit.start(self.directory.records[ADMIN], self.directory.records[GUEST], "Lab access", "grant")
        self.assertEqual(self.delete(subject=GUEST).status_code, 409)
        self.assertEqual(self.directory.deleted, [])

    def test_pending_account_deletion_preserves_a_prior_membership_revoked_in_accounts(self):
        self.assertEqual(self.change(subject=MEMBER, action="revoke").status_code, 303)
        self.assertNotIn(f"/users/{MEMBER}/delete".encode(), self.get("/?tab=pending", ADMIN).data)
        self.assertEqual(self.delete(subject=MEMBER).status_code, 409)
        self.assertEqual(self.directory.deleted, [])

    def test_archiving_hides_a_revoked_member_and_restore_requires_new_approval(self):
        self.assertEqual(self.change().status_code, 303)
        self.assertEqual(self.change(action="revoke").status_code, 303)
        account = dict(self.directory.records[GUEST])
        result = self.archive()
        self.assertEqual((result.status_code, result.location), (303, "/?tab=deleted&archived=1"))
        self.assertEqual(self.archive().status_code, 303)
        for actor in (MEMBER, ADMIN):
            for tab in ("all", "members", "pending"):
                response = self.get(f"/?tab={tab}&q=guest", actor)
                self.assertNotIn(b"guest@example.org", response.data)
                self.assertIn(b"Everyone <span>3</span>", response.data)
                self.assertIn(b"Awaiting approval <span>1</span>", response.data)
        self.assertEqual(self.get("/?tab=deleted", MEMBER).status_code, 403)
        deleted = self.get("/?tab=deleted&q=guest", ADMIN)
        self.assertIn(b"Deleted accounts <span>1</span>", deleted.data)
        self.assertIn(b"guest@example.org", deleted.data)
        self.assertIn(b"Restore account", deleted.data)
        self.assertNotIn(b"Approve access", deleted.data)
        self.assertNotIn(b"Delete pending account", deleted.data)
        self.assertEqual(self.change().status_code, 409)
        self.assertEqual(self.delete(subject=GUEST).status_code, 409)
        self.assertEqual(self.archive(actor=MEMBER, action="restore").status_code, 403)
        self.directory.memberships[GUEST].add(LAB)
        self.assertEqual(self.get("/", GUEST).status_code, 403)
        self.assertEqual(self.archive(action="restore").status_code, 409)
        self.directory.memberships[GUEST].remove(LAB)

        result = self.archive(action="restore")
        self.assertEqual((result.status_code, result.location), (303, "/?tab=pending&restored=1"))
        self.assertEqual(self.archive(action="restore").status_code, 303)
        restored = self.get(result.location, ADMIN)
        self.assertIn(b"guest@example.org", restored.data)
        self.assertIn(b"Approve access", restored.data)
        self.assertEqual(self.directory.records[GUEST], account)
        self.assertEqual(self.directory.memberships[GUEST], set())
        self.assertEqual(self.directory.deleted, [])
        self.assertEqual(self.get("/", GUEST).status_code, 403)
        self.assertEqual(self.change().status_code, 303)
        self.assertEqual(self.get("/", GUEST).status_code, 200)
        self.assertEqual([(row["action"], row["actor"], row["subject"], row["outcome"])
                          for row in reversed(self.audit.latest())],
                         [(action, ADMIN, GUEST, "Applied")
                          for action in ("grant", "revoke", "archive account", "restore account", "grant")])

    def test_archive_write_guards_preserve_active_and_uncertain_accounts(self):
        self.assertEqual(self.archive(actor=MEMBER).status_code, 403)
        self.assertEqual(self.archive(origin="null").status_code, 403)
        self.assertEqual(self.archive(subject=ADMIN).status_code, 403)
        self.assertEqual(self.archive(email="old@example.org").status_code, 409)
        self.assertEqual(self.archive(subject=UNLINKED).status_code, 404)
        self.assertEqual(self.archive(subject=UNVERIFIED).status_code, 409)
        self.assertEqual(self.change().status_code, 303)
        self.assertEqual(self.change(group=ROLE).status_code, 303)
        self.assertEqual(self.archive().status_code, 409)
        self.assertEqual(self.change(action="revoke").status_code, 303)
        self.assertEqual(self.archive().status_code, 409)
        self.assertEqual(self.change(group=ROLE, action="revoke").status_code, 303)
        for action in ("grant", "revoke", "accept invitation", "delete pending account"):
            change = self.audit.start(self.directory.records[ADMIN], self.directory.records[GUEST], "Lab access", action)
            self.assertEqual(self.archive().status_code, 409)
            self.audit.finish(change, "Rejected")
        self.assertEqual(self.audit.archived_subjects(), set())

    def test_uncertain_deletion_retains_audit_and_blocks_grant_until_resolved(self):
        self.directory.delete_failure = KeycloakError()
        self.assertEqual(self.delete(subject=GUEST).status_code, 503)
        self.assertEqual(self.change().status_code, 409)
        self.assertEqual(self.directory.writes, [])
        [event] = self.audit.latest()
        self.assertEqual((event["action"], event["outcome"]), ("delete pending account", "Unknown"))
        self.directory.delete_failure = None
        self.assertEqual(self.delete(subject=GUEST).status_code, 303)
        self.assertEqual(self.directory.deleted, [GUEST])

    def test_uncertain_remote_outcome_is_not_recorded_as_rejected(self):
        self.directory.fail = KeycloakError()
        self.assertEqual(self.change().status_code, 503)
        [uncertain] = self.audit.latest()
        self.assertEqual(uncertain["outcome"], "Unknown")
        self.assertIsNone(uncertain["finished_at"])
        self.directory.fail = KeycloakError(403)
        self.assertEqual(self.change().status_code, 503)
        self.assertEqual(self.audit.latest()[0]["outcome"], "Rejected")


class BrowserLogin:
    def __init__(self, directory, actor):
        self.directory = directory
        self.actor = actor
        self.session_id = CILOGON_SESSION

    def authorize_redirect(self, callback, **options):
        self.callback, self.options = callback, options
        session["mock_oauth_state"] = "fixture"
        return redirect("https://keycloak.example.test/auth")

    def authorize_access_token(self):
        if request.args.get("state") != session.pop("mock_oauth_state", None):
            raise ValueError("State mismatch")
        user = self.directory.records[self.actor]
        return {"userinfo": {"iss": self.directory.issuer, "sub": self.actor, "sid": self.session_id,
                             "email": user["email"], "email_verified": user["emailVerified"]}}


class InviteBrowserTest(unittest.TestCase):
    callback = "/invite/callback?state=fixture&code=fixture"

    def setUp(self):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        self.audit = Audit(Path(state.name) / "audit.sqlite")
        self.directory = Directory()
        self.directory.issuer = "https://keycloak.example.test/realms/braingeneers-web"
        self.sent = []
        self.failure = None
        self.login = BrowserLogin(self.directory, GUEST)
        self.app = create_app(self.directory, self.audit, (LAB, APPROVER, {}),
                              invitation_login=self.login, send_invitation=self.deliver)
        self.app.testing = True
        self.client = self.app.test_client()

    def deliver(self, email, link):
        if self.failure is not None:
            raise self.failure
        self.sent.append((email, link))

    def send(self, actor=ADMIN, email="guest@example.org", origin=ORIGIN):
        return self.client.post(
            "/invitations", base_url=ORIGIN, data={"email": email},
            headers={"X-Forwarded-User": actor, "Origin": origin},
        )

    def test_invitation_preapproves_first_verified_sign_in(self):
        self.assertEqual(self.send(email="newcomer@example.org").status_code, 303)
        [(email, link)] = self.sent
        self.assertEqual(email, "newcomer@example.org")
        newcomer = str(UUID(int=12))
        self.directory.records[newcomer] = {
            "id": newcomer, "email": email, "enabled": True, "emailVerified": True,
        }
        self.directory.memberships[newcomer] = set()
        self.login.actor = newcomer
        self.assertEqual(self.client.get(link).status_code, 302)
        self.assertEqual(self.login.callback, ORIGIN + "/invite/callback")
        self.assertEqual(self.login.options, {"kc_idp_hint": "cilogon", "kc_action": "VERIFY_EMAIL", "prompt": "login"})
        result = self.client.get(self.callback, base_url=ORIGIN)
        self.assertEqual((result.status_code, result.location), (303, ORIGIN + "/"))
        self.assertEqual(self.directory.writes, [(newcomer, LAB, True)])
        [event] = self.audit.latest()
        self.assertEqual((event["actor"], event["subject"], event["outcome"]), (ADMIN, newcomer, "Applied"))
        self.directory.memberships[newcomer].remove(LAB)
        self.assertEqual(self.client.get(link).status_code, 410)
        self.assertEqual(self.client.get(self.callback, base_url=ORIGIN).status_code, 410)
        self.assertEqual(self.directory.writes, [(newcomer, LAB, True)])

    def test_invite_rejects_wrong_account_unverified_address_and_session(self):
        self.assertEqual(self.send().status_code, 303)
        [(_email, link)] = self.sent
        self.assertEqual(self.client.get(self.callback, base_url=ORIGIN).status_code, 410)
        self.client.get(link)
        self.assertEqual(self.client.get("/invite/callback?state=wrong", base_url=ORIGIN).status_code, 403)
        self.client.get(link)
        self.login.actor = MEMBER
        self.assertEqual(self.client.get(self.callback, base_url=ORIGIN).status_code, 403)
        self.client.get(link)
        self.login.actor = GUEST
        self.directory.records[GUEST]["emailVerified"] = False
        self.assertEqual(self.client.get(self.callback, base_url=ORIGIN).status_code, 403)
        self.assertEqual(self.directory.writes, [])

    def configure_mailbox_proof(self, enabled=True):
        with patch.dict("os.environ", {"ACCOUNTS_INVITATION_MAILBOX_PROOF": str(enabled).lower()}):
            self.app = create_app(self.directory, self.audit, (LAB, APPROVER, {}),
                                  invitation_login=self.login, send_invitation=self.deliver)
        self.app.testing = True
        self.client = self.app.test_client()

    def submit_mailbox_link(self, link, origin=ORIGIN):
        parsed = urlsplit(link)
        self.assertEqual(parsed.query, "")
        return self.client.post(parsed.path, base_url=ORIGIN, headers={"Origin": origin},
                                data={"token": parsed.fragment})

    def test_mailbox_proof_requires_signed_matching_broker_session_and_refreshes_proxy(self):
        self.configure_mailbox_proof()
        self.directory.records[UNVERIFIED]["email"] = "Invitee@example.org"
        self.login.actor = UNVERIFIED
        self.assertEqual(self.send(email="invitee@example.org").status_code, 303)
        [(_email, link)] = self.sent
        landing = self.client.get(link)
        self.assertEqual(landing.status_code, 200)
        self.assertNotIn(urlsplit(link).fragment.encode(), landing.data)
        self.assertEqual(landing.headers["Referrer-Policy"], "strict-origin")
        self.assertEqual(self.client.get("/invite/accept?token=" + urlsplit(link).fragment,
                                         base_url=ORIGIN).status_code, 410)
        self.assertEqual(self.submit_mailbox_link(link, origin="https://external.example.org").status_code, 403)
        start = self.submit_mailbox_link(link)
        self.assertEqual(start.json, {"location": "https://keycloak.example.test/auth"})
        self.assertEqual(self.login.options, {"kc_idp_hint": "cilogon", "prompt": "login"})
        self.assertEqual(self.client.get("/invite/callback?state=wrong", base_url=ORIGIN).status_code, 403)
        self.assertEqual(self.directory.mailbox_proofs, [])
        self.login.session_id = "not/a/session"
        self.submit_mailbox_link(link)
        self.assertEqual(self.client.get(self.callback, base_url=ORIGIN).status_code, 403)
        self.assertEqual(self.directory.mailbox_proofs, [])

        self.login.session_id = CILOGON_SESSION
        self.submit_mailbox_link(link)
        reply = self.client.get(self.callback, base_url=ORIGIN)
        self.assertEqual((reply.status_code, reply.location), (303, ORIGIN + "/oauth2/start?rd=%2F"))
        self.assertEqual(self.directory.mailbox_proofs, [(UNVERIFIED, "Invitee@example.org", CILOGON_SESSION)])
        self.assertTrue(self.directory.records[UNVERIFIED]["emailVerified"])
        self.assertEqual(self.directory.writes, [(UNVERIFIED, LAB, True)])
        self.assertEqual(self.submit_mailbox_link(link).status_code, 410)
        self.assertEqual(self.audit.latest()[0]["outcome"], "Applied")

    def test_unverified_or_revoked_mailbox_invitation_never_grants_access(self):
        self.configure_mailbox_proof()
        self.assertEqual(self.send().status_code, 303)
        [(_email, link)] = self.sent
        self.login.actor = MEMBER
        self.submit_mailbox_link(link)
        self.assertEqual(self.client.get(self.callback, base_url=ORIGIN).status_code, 403)
        self.assertEqual(self.directory.mailbox_proofs, [])
        self.login.actor = GUEST
        self.directory.mailbox_failure = KeycloakError(409)
        self.submit_mailbox_link(link)
        self.assertEqual(self.client.get(self.callback, base_url=ORIGIN).status_code, 403)
        self.assertEqual(self.directory.writes, [])

        digest = hashlib.sha256(urlsplit(link).fragment.encode()).hexdigest()
        revoke = self.client.post(f"/invitations/{digest}/revoke", base_url=ORIGIN,
                                  headers={"X-Forwarded-User": ADMIN, "Origin": ORIGIN})
        self.assertEqual(revoke.status_code, 303)
        self.assertEqual(self.submit_mailbox_link(link).status_code, 410)
        self.assertEqual(self.directory.writes, [])

    def test_existing_invitation_cannot_grant_access_while_subject_is_archived(self):
        self.configure_mailbox_proof()
        self.assertEqual(self.send().status_code, 303)
        [(_, link)] = self.sent
        headers = {"X-Forwarded-User": ADMIN, "Origin": ORIGIN}
        membership = f"/users/{GUEST}/groups/{LAB}"
        for action in ("grant", "revoke"):
            self.assertEqual(self.client.post(membership, base_url=ORIGIN, headers=headers,
                                              data={"action": action}).status_code, 303)
        # Revocation now invalidates earlier email links too. Independently
        # exercise archive denial with a fresh invitation after the revoke.
        self.assertEqual(self.submit_mailbox_link(link).status_code, 410)
        self.assertEqual(self.send().status_code, 303)
        link = self.sent[-1][1]
        self.assertEqual(self.client.post(f"/users/{GUEST}/archive", base_url=ORIGIN, headers=headers,
                                          data={"action": "archive", "email": "guest@example.org"}).status_code, 303)
        self.assertEqual(self.submit_mailbox_link(link).status_code, 410)
        self.assertEqual(self.send().status_code, 303)
        link = self.sent[-1][1]
        writes = list(self.directory.writes)
        events = [dict(row) for row in self.audit.latest()]
        self.assertEqual(self.submit_mailbox_link(link).status_code, 200)
        self.assertEqual(self.client.get(self.callback, base_url=ORIGIN).status_code, 403)
        self.assertEqual(self.directory.writes, writes)
        self.assertEqual([dict(row) for row in self.audit.latest()], events)
        self.assertEqual(self.submit_mailbox_link(link).status_code, 200)

    def test_outstanding_invite_and_disabled_proof_both_use_native_verification(self):
        self.assertEqual(self.send().status_code, 303)
        [(_email, original)] = self.sent
        self.configure_mailbox_proof()
        self.assertEqual(self.client.get(original).status_code, 302)
        self.assertEqual(self.login.options["kc_action"], "VERIFY_EMAIL")
        self.assertEqual(self.send(email="unverified@example.org").status_code, 303)
        new_link = self.sent[-1][1]
        self.configure_mailbox_proof(enabled=False)
        self.assertEqual(self.submit_mailbox_link(new_link).status_code, 200)
        self.assertEqual(self.login.options["kc_action"], "VERIFY_EMAIL")
        self.login.actor = UNVERIFIED
        self.assertEqual(self.client.get(self.callback, base_url=ORIGIN).status_code, 403)
        self.assertEqual(self.directory.mailbox_proofs, [])

    def test_only_approver_can_send_and_manage_invitations(self):
        self.assertEqual(self.send(actor=MEMBER).status_code, 403)
        self.assertEqual(self.send(origin="https://" + PILOT_HOST).status_code, 403)
        self.assertEqual(self.send(origin="null").status_code, 403)
        self.assertEqual(self.send(email="person@example.org\nCc: elsewhere@example.org").status_code, 400)
        self.assertEqual(self.send().status_code, 303)
        [(_email, link)] = self.sent
        self.assertEqual(self.send().status_code, 409)
        self.assertEqual(self.client.get(link.replace(HOST, PILOT_HOST)).status_code, 404)
        self.assertEqual(self.client.get("/invitations", base_url=ORIGIN).status_code, 401)
        member = {"X-Forwarded-User": MEMBER}
        self.assertEqual(self.client.get("/?tab=invitations", base_url=ORIGIN, headers=member).status_code, 403)
        self.assertNotIn(b"tab=invitations", self.client.get("/", base_url=ORIGIN, headers=member).data)
        approver = {"X-Forwarded-User": ADMIN}
        redirect = self.client.get("/invitations", base_url=ORIGIN, headers=approver)
        self.assertEqual((redirect.status_code, redirect.location), (303, "/?tab=invitations"))
        page = self.client.get(redirect.location, base_url=ORIGIN, headers=approver)
        self.assertIn(b'href="/?tab=invitations" aria-current="page">Invitations <span>1</span>', page.data)
        self.assertIn(b'Awaiting approval', page.data)
        self.assertIn(b"guest@example.org", page.data)
        self.assertNotIn(link.encode(), page.data)
        other = self.client.get("/?tab=invitations&q=nobody", base_url=ORIGIN, headers=approver)
        self.assertIn(b"No invitations match this search.", other.data)
        self.assertNotIn(b"guest@example.org", other.data)

    def test_document_policy_preserves_form_origin_and_hides_invitation_urls(self):
        for path in ("/", "/?tab=invitations"):
            page = self.client.get(path, base_url=ORIGIN, headers={"X-Forwarded-User": ADMIN})
            self.assertEqual(page.status_code, 200)
            self.assertEqual(page.headers["Referrer-Policy"], "strict-origin")
        self.assertEqual(self.send().status_code, 303)
        [(_email, link)] = self.sent
        self.assertEqual(self.client.get(link).headers["Referrer-Policy"], "no-referrer")
        self.assertEqual(self.client.get(self.callback, base_url=ORIGIN).headers["Referrer-Policy"], "no-referrer")

    def test_known_email_rejection_allows_retry_but_uncertain_acceptance_does_not(self):
        self.failure = NotificationDeliveryError(uncertain=False)
        self.assertEqual(self.send().status_code, 503)
        self.failure = NotificationDeliveryError(uncertain=True)
        self.assertEqual(self.send().status_code, 503)
        self.failure = None
        self.assertEqual(self.send().status_code, 409)
        self.assertEqual(self.sent, [])

    def test_real_oidc_client_requires_nonce_and_redeems_with_pkce(self):
        fixture_secret = Path(self.state_directory()) / "web.env"
        fixture_secret.write_text("OAUTH2_PROXY_CLIENT_SECRET=independent-test-value\n")
        issuer = self.directory.issuer
        key = RSAKey.generate_key(2048, parameters={"kid": "fixture"})
        observed = {}

        def oidc_service(method, uri, **options):
            if uri.endswith("/.well-known/openid-configuration"):
                result = {
                    "issuer": issuer, "authorization_endpoint": issuer + "/auth",
                    "token_endpoint": issuer + "/token", "jwks_uri": issuer + "/keys",
                    "id_token_signing_alg_values_supported": ["RS256"],
                }
            elif uri == issuer + "/keys":
                result = {"keys": [key.as_dict()]}
            elif uri == issuer + "/token":
                self.assertEqual(method, "POST")
                data = options["data"]
                self.assertEqual(data["redirect_uri"], ORIGIN + "/invite/callback")
                self.assertEqual(data["code"], "fixture-code")
                challenge = hashlib.sha256(data["code_verifier"].encode()).digest()
                self.assertEqual(base64.urlsafe_b64encode(challenge).decode().rstrip("="), observed["challenge"])
                now = int(time())
                signed = jwt.encode(
                    {"alg": "RS256", "kid": "fixture"}, {
                        "iss": issuer, "sub": GUEST, "aud": "mission-control-web",
                        "nonce": observed["nonce"], "iat": now, "exp": now + 60,
                        "email_verified": True, "email": "guest@example.org",
                    }, key,
                )
                result = {"token_type": "Bearer", "access_token": "fixture", "id_token": signed}
            else:
                self.fail("Unexpected OIDC fixture endpoint")
            response = Response()
            response.status_code = 200
            response._content = json.dumps(result).encode()
            response.headers["Content-Type"] = "application/json"
            return response

        with patch.dict("os.environ", {"ACCOUNTS_INVITATION_CLIENT_ENV_FILE": str(fixture_secret)}):
            self.app = create_app(self.directory, self.audit, (LAB, APPROVER, {}), send_invitation=self.deliver)
        self.client = self.app.test_client()
        self.assertEqual(self.send().status_code, 303)
        [(_email, link)] = self.sent
        for valid_nonce in (False, True):
            with patch("requests.sessions.Session.request", side_effect=oidc_service):
                start = self.client.get(link)
                params = parse_qs(urlsplit(start.location).query)
                self.assertEqual(params["kc_idp_hint"], ["cilogon"])
                self.assertEqual(params["kc_action"], ["VERIFY_EMAIL"])
                self.assertEqual(params["code_challenge_method"], ["S256"])
                observed["challenge"] = params["code_challenge"][0]
                observed["nonce"] = params["nonce"][0] if valid_nonce else "different-nonce"
                callback = self.client.get("/invite/callback", base_url=ORIGIN, query_string={
                    "state": params["state"][0], "code": "fixture-code",
                })
                self.assertEqual(callback.status_code, 303 if valid_nonce else 403)
        self.assertEqual(self.directory.writes, [(GUEST, LAB, True)])

    def state_directory(self):
        return Path(self.audit.path).parent


if __name__ == "__main__":
    unittest.main()
