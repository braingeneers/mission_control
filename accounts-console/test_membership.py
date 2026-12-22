from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from accounts_admin import change
from app import ORIGIN, create_app
from audit import Audit
import github_store
from invitations import Invitations, token_digest
import membership
from test_app import ADMIN, APPROVER, BrowserLogin, Directory, GUEST, LAB, MEMBER, ROLE, UNVERIFIED


def epoch(value):
    return int(datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp())


class Fixture(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.audit = Audit(Path(directory.name) / "audit.sqlite")
        self.directory = Directory()
        self.directory.issuer = "https://keycloak.example.test/realms/braingeneers-web"
        self.login = BrowserLogin(self.directory, GUEST)
        self.sent = []
        self.github = Mock()
        self.app = create_app(self.directory, self.audit, (LAB, APPROVER, {ROLE: "Researcher"}),
                              self.login, lambda email, link: self.sent.append(link), self.github)
        self.app.testing = True
        self.client = self.app.test_client()

    def post(self, path, actor=ADMIN, origin=ORIGIN, **fields):
        return self.client.post(path, data=fields, base_url=ORIGIN,
                                headers={"X-Forwarded-User": actor, "Origin": origin})

    def get(self, path, actor=GUEST):
        return self.client.get(path, base_url=ORIGIN, headers={"X-Forwarded-User": actor})

    def grant(self, **fields):
        return self.post(f"/users/{GUEST}/groups/{LAB}", action="grant", **fields)

    def revoke(self):
        return self.post(f"/users/{GUEST}/groups/{LAB}", action="revoke")

    def profile(self, subject=GUEST):
        with self.audit.connection() as db:
            return membership.lookup(db, subject)

    def access(self, subject=GUEST):
        with self.audit.connection() as db:
            return github_store.get(db, subject)

    def waive(self, *people, allow=True):
        return change(self.audit, self.directory, LAB, "test-operator", list(people), allow=allow)


class MembershipTests(Fixture):
    def test_calendar_month_in_utc(self):
        for admission, eligible in [
            ("2026-12-22T05:30", "2027-01-22T05:30"),
            ("2026-01-31T23:59", "2026-02-28T23:59"),
            ("2028-01-31T04:01", "2028-02-29T04:01"),
            ("2028-02-29T04:01", "2028-03-29T04:01"),
        ]:
            with self.subTest(admission=admission):
                self.assertEqual(membership.month_later(epoch(admission)).timestamp(), epoch(eligible))

    def test_waiting_month_and_direct_grant_default(self):
        with patch("membership.time.time", return_value=epoch("2026-12-22T12:10")):
            self.assertEqual(self.grant().status_code, 303)
            profile = self.profile()
            self.assertEqual(profile.level, "full")
            self.assertEqual(self.access()["state"], "link")
            self.assertEqual(self.get("/").status_code, 200)
            page = self.get(f"/users/{GUEST}")
            self.assertIn(b"2027-01-22 12:10 UTC", page.data)
            self.assertIn(b"Connect GitHub", page.data)
            self.assertEqual(page.headers["Referrer-Policy"], "strict-origin")
            self.assertIn("https://github.com", page.headers["Content-Security-Policy"])
            self.assertEqual(self.get(f"/users/{MEMBER}").status_code, 403)
        # Even if someone adds an approver group during probation, this
        # explicit new level must obey the same waiting period.
        self.directory.memberships[GUEST].add(APPROVER)
        boundary = epoch("2027-01-22T12:10")
        with patch("membership.time.time", return_value=boundary - 1):
            self.assertEqual(self.get("/activity").status_code, 403)
            self.assertEqual(self.post("/invitations", GUEST, email="new@example.org").status_code, 403)
            self.assertEqual(self.post(f"/users/{MEMBER}/groups/{LAB}", GUEST, action="revoke").status_code, 403)
            self.assertEqual(self.post(f"/users/{MEMBER}/level", GUEST, previous="legacy", level="guest").status_code, 403)
            self.assertEqual(self.post(f"/users/{MEMBER}/github", GUEST, action="grant", revision="0").status_code, 403)
            self.assertEqual(self.grant(level="guest").status_code, 303)
            self.assertEqual(profile, self.profile())
        self.directory.memberships[GUEST].discard(APPROVER)
        with patch("membership.time.time", return_value=boundary):
            self.assertEqual(self.get("/activity").status_code, 200)
            self.assertEqual(self.post("/invitations", GUEST, email="new@example.org").status_code, 303)
            self.assertEqual(self.post(f"/users/{MEMBER}/groups/{LAB}", GUEST, action="revoke").status_code, 303)
            self.assertEqual(self.revoke().status_code, 303)
            self.assertEqual(self.grant().status_code, 303)
            self.assertEqual(self.get("/activity").status_code, 403)

    def test_guest_never_sees_directory_or_becomes_manager(self):
        self.assertEqual(self.grant(level="guest").status_code, 303)
        self.assertIn(LAB, self.directory.memberships[GUEST])
        self.directory.memberships[GUEST].add(APPROVER)
        self.assertEqual(self.profile().level, "guest")
        self.assertIsNone(self.access())
        with patch("membership.time.time", return_value=epoch("2037-12-01")):
            for path in ("/", "/activity", "/invitations", f"/users/{GUEST}"):
                reply = self.get(path)
                self.assertEqual(reply.status_code, 403)
                self.assertNotIn(b"member@example.org", reply.data)
            self.assertEqual(self.post("/connect/github", GUEST, login="test").status_code, 403)
            with self.assertRaises(ValueError):
                self.waive(GUEST)

    def test_change_level_protected_and_restarts_wait(self):
        self.grant()
        self.waive(GUEST)
        path = f"/users/{GUEST}/level"
        for code, params in [(403, dict(actor=GUEST)), (403, dict(origin="null"))]:
            self.assertEqual(self.post(path, previous="full", level="guest", **params).status_code, code)
        self.assertEqual(self.post(path, previous="full", level="owner").status_code, 400)
        self.assertEqual(self.post(path, previous="legacy", level="guest").status_code, 409)
        self.assertEqual(self.post(path, previous="full", level="guest").status_code, 303)
        self.assertFalse(self.access()["wanted"])
        self.assertEqual(self.get("/").status_code, 403)
        self.assertEqual(self.post(path, previous="guest", level="full").status_code, 303)
        self.assertEqual(self.get("/activity").status_code, 403)
        self.assertTrue(self.access()["wanted"])
        self.assertFalse(self.profile().early)

    def test_operator_exception_exact_auditable_atomic_and_revocable(self):
        self.grant()
        for other in (UNVERIFIED, "wrong@example.org", "not a user"):
            with self.assertRaises(ValueError):
                self.waive(GUEST, other)
            self.assertFalse(self.profile().early)
        self.assertEqual(self.waive("GUEST@example.org", GUEST, MEMBER), 2)
        self.assertEqual(self.get("/activity").status_code, 200)
        self.assertIsNone(self.access(MEMBER))
        self.assertEqual(self.get("/activity", MEMBER).status_code, 200)
        self.assertEqual(self.audit.latest()[0]["actor"], "operator/test-operator")
        self.waive(GUEST, allow=False)
        self.assertEqual(self.get("/activity").status_code, 403)
        self.waive(GUEST)
        self.revoke()
        self.grant()
        self.assertFalse(self.profile().early)
        self.assertEqual(self.get("/activity").status_code, 403)

    def test_invitation_carries_role_and_starts_clock_only_on_redemption(self):
        self.assertEqual(self.post("/invitations", email="guest@example.org").status_code, 303)
        self.assertIsNone(self.access())
        self.assertEqual(self.client.get(self.sent[0]).status_code, 302)
        self.assertEqual(self.client.get("/invite/callback?state=fixture&code=test", base_url=ORIGIN).status_code, 303)
        self.assertEqual(self.profile().level, "full")
        self.assertEqual(self.access()["state"], "link")
        self.assertFalse(self.profile().can_manage())
        self.assertIn(b"Connect GitHub", self.get("/").data)

    def test_invitation_as_guest_and_no_promotion_by_duplicate(self):
        for level in ("guest", "full"):
            self.assertEqual(self.post("/invitations", email="guest@example.org", level=level).status_code, 303)
            self.client.get(self.sent[-1])
            result = self.client.get("/invite/callback?state=fixture&code=test", base_url=ORIGIN)
            self.assertEqual(result.status_code, 303)
            self.assertEqual(self.profile().level, "guest")
            self.assertIsNone(self.access())
            self.assertEqual(self.get("/").status_code, 403)

    def test_legacy_invite_preserves_legacy_no_automatic_upgrade(self):
        invites = Invitations(self.audit)
        digest = token_digest(invites.create("guest@example.org", self.directory.user(ADMIN)))
        with self.audit.connection() as db:
            db.execute("ALTER TABLE invitations DROP COLUMN github")
            db.execute("ALTER TABLE invitations DROP COLUMN level")
        invites = Invitations(self.audit)
        self.assertEqual(invites.lookup(digest)["level"], "legacy")
        invites.redeem(digest, self.directory.user(GUEST), lambda: True, new_member=lambda: True)
        self.assertEqual(self.profile().level, "legacy")
        self.assertIsNone(self.access())

    def test_invalid_level_and_pending_deletion_cancels_email_link(self):
        self.assertEqual(self.grant(level="admin").status_code, 400)
        self.assertEqual(self.post("/invitations", email="guest@example.org", level="admin").status_code, 400)
        self.assertEqual(self.post("/invitations", email="guest@example.org").status_code, 303)
        self.assertEqual(self.post(f"/users/{GUEST}/delete", email="guest@example.org").status_code, 303)
        self.assertEqual(self.client.get(self.sent[0]).status_code, 410)

    def test_unclassified_members_keep_their_original_roles(self):
        self.assertEqual(self.get("/activity", ADMIN).status_code, 200)
        self.assertEqual(self.get("/", MEMBER).status_code, 200)
        self.assertEqual(self.get("/activity", MEMBER).status_code, 403)
        self.assertEqual(self.post(f"/users/{MEMBER}/level", previous="legacy", level="full").status_code, 303)
        self.assertEqual(self.access(MEMBER)["state"], "link")
        self.assertEqual(self.get("/activity", MEMBER).status_code, 403)
