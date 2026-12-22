from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from app import ORIGIN
from invitations import Invitations, token_digest
from keycloak import KeycloakError
import membership
from test_app import ADMIN, GUEST, LAB, MEMBER
from test_membership import Fixture


class DecisionTests(Fixture):
    def after_start(self, first, second, second_status=303):
        start = self.audit.start
        interposed = False

        def on_start(*args, **kwargs):
            nonlocal interposed
            event = start(*args, **kwargs)
            if not interposed:
                interposed = True
                self.assertEqual(second().status_code, second_status)
            return event

        with patch.object(self.audit, "start", on_start):
            self.assertEqual(first().status_code, 409)
        self.assertTrue(interposed)
        self.assertTrue(all(item["outcome"] != "Unknown" for item in self.audit.latest()))

    def test_newer_withdrawal_wins_while_grant_is_queued(self):
        self.after_start(self.grant, self.revoke)
        self.assertNotIn(LAB, self.directory.memberships[GUEST])
        self.assertEqual(self.profile().level, "revoked")
        self.assertIsNone(self.access())
        self.assertFalse(self.directory.writes)

    def test_newer_approval_wins_while_withdrawal_is_queued(self):
        self.grant()
        self.after_start(self.revoke, self.grant)
        self.assertIn(LAB, self.directory.memberships[GUEST])
        self.assertEqual(self.profile().level, "full")
        self.assertTrue(self.access()["wanted"])
        self.assertFalse(self.profile().early)

    def test_remote_rejection_never_undoes_committed_withdrawal(self):
        self.grant()
        self.directory.fail = KeycloakError(403)
        self.after_start(self.grant, self.revoke, second_status=503)
        self.assertIn(LAB, self.directory.memberships[GUEST])
        self.assertFalse(self.access()["wanted"])
        self.assertEqual(self.profile().level, "revoked")
        self.assertEqual(self.get("/").status_code, 403)
        self.assertIn(b"Review lab access", self.get("/", ADMIN).data)
        self.directory.fail = None
        self.assertEqual(self.revoke().status_code, 303)
        self.assertNotIn(LAB, self.directory.memberships[GUEST])

    def test_actor_demoted_after_authorization_read_cannot_apply_grant(self):
        start = self.audit.start

        def demote(*args, **kwargs):
            with self.audit.connection() as db:
                membership.set_level(db, ADMIN, "guest")
            return start(*args, **kwargs)

        with patch.object(self.audit, "start", demote):
            self.assertEqual(self.grant().status_code, 403)
        self.assertFalse(self.directory.writes)
        self.assertIsNone(self.access())

    def test_changed_manager_role_blocks_outgoing_invitation(self):
        create = Invitations.create

        def demote(invites, *args, **kwargs):
            with self.audit.connection() as db:
                membership.set_level(db, ADMIN, "guest")
            return create(invites, *args, **kwargs)

        with patch.object(Invitations, "create", demote):
            self.assertEqual(self.post("/invitations", email="guest@example.org").status_code, 403)
        self.assertFalse(self.sent)
        self.assertFalse(Invitations(self.audit).pending())

    def test_observed_external_revoke_resets_waiver_on_reapproval(self):
        self.grant()
        self.waive(GUEST)
        self.directory.memberships[GUEST].remove(LAB)
        self.assertEqual(self.get("/activity", GUEST).status_code, 403)
        self.assertFalse(self.profile().early)
        self.assertFalse(self.access()["wanted"])
        self.assertEqual(self.grant().status_code, 303)
        self.assertEqual(self.get("/activity").status_code, 403)

    def test_fresh_direct_admission_after_external_revoke_starts_new_clock(self):
        self.grant()
        self.waive(GUEST)
        self.directory.memberships[GUEST].remove(LAB)
        self.assertEqual(self.grant().status_code, 303)
        self.assertEqual(self.profile().level, "full")
        self.assertFalse(self.profile().early)
        self.assertEqual(self.get("/activity").status_code, 403)

    def test_service_only_revoke_invalidates_the_applicable_email_link(self):
        self.grant()
        self.assertEqual(self.post("/invitations", email="guest@example.org").status_code, 303)
        self.assertEqual(self.post("/invitations", email="member@example.org").status_code, 303)
        result = self.post(f"/users/{GUEST}/github", action="remove", revision=self.access()["revision"])
        self.assertEqual(result.status_code, 303)
        self.assertEqual(self.client.get(self.sent[0]).status_code, 410)
        self.assertEqual(self.client.get(self.sent[1]).status_code, 302)
        self.assertIn(LAB, self.directory.memberships[GUEST])
        self.assertFalse(self.access()["wanted"])

    def test_lost_grant_acknowledgement_cannot_be_hidden_by_cancelling_email(self):
        self.post("/invitations", email="guest@example.org", level="guest")
        self.client.get(self.sent[-1])
        write = self.directory.set_membership

        def apply_then_fail(*args):
            write(*args)
            raise KeycloakError()

        with patch.object(self.directory, "set_membership", apply_then_fail):
            result = self.client.get("/invite/callback?state=fixture&code=test", base_url=ORIGIN)
        self.assertEqual(result.status_code, 503)
        self.assertIn(LAB, self.directory.memberships[GUEST])
        self.assertEqual(self.get("/").status_code, 403)
        digest = token_digest(parse_qs(urlsplit(self.sent[-1]).query)["token"][0])
        self.assertEqual(self.post(f"/invitations/{digest}/revoke").status_code, 303)
        self.assertIn(b"Review lab access", self.get("/", ADMIN).data)
        self.assertIn(b"Resolve by removing access", self.get(f"/users/{GUEST}", ADMIN).data)
        self.assertEqual(self.revoke().status_code, 303)
        self.assertNotIn(LAB, self.directory.memberships[GUEST])
        self.assertNotIn(b"Review lab access", self.get("/", ADMIN).data)
        self.assertIsNone(self.access())
        self.assertIn("Superseded", [item["outcome"] for item in self.audit.latest()])

    def test_unrelated_membership_is_not_revoked_on_cancel(self):
        self.post("/invitations", email="member@example.org", level="guest")
        digest = token_digest(parse_qs(urlsplit(self.sent[-1]).query)["token"][0])
        self.assertEqual(self.post(f"/invitations/{digest}/revoke").status_code, 303)
        self.assertIn(LAB, self.directory.memberships[MEMBER])
        self.assertEqual(self.profile(MEMBER).level, "legacy")
        self.assertFalse(self.directory.writes)
