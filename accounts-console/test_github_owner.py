"""An existing owner's identity is independent of managed GitHub access."""
from unittest.mock import Mock, call, patch
from urllib.parse import parse_qs, urlsplit

from accounts_admin import set_github_pause
from app import ORIGIN, create_app
from github_client import GitHubError, GitHubLogin
from github_inventory import compare
import github_store
from github_web import CALLBACK
from github_worker import Worker
import membership
from test_app import ADMIN, APPROVER, GUEST, LAB, MEMBER
from test_membership import Fixture


class OwnerLinkTests(Fixture):
    page = f"/users/{ADMIN}"
    identity = {"id": 71, "login": "Researcher"}
    owner = {
        "user": identity, "state": "active", "role": "admin",
        "direct_membership": True, "enterprise_teams_providing_indirect_membership": [],
    }

    def setUp(self):
        super().setUp()
        self.github.authorize_url = GitHubLogin("login-test", "dummy").authorize_url
        self.github.identify.return_value = self.identity
        self.org = Mock()
        self.org.membership.return_value = self.owner
        self.worker = Worker(self.audit, self.directory, LAB, self.org, approver=APPROVER)

    def connect(self, actor=ADMIN, **fields):
        return self.post("/connect/github", actor, **({"login": "researcher", "purpose": "owner"} | fields))

    def start(self):
        reply = self.connect(subject=MEMBER)
        self.assertEqual(reply.status_code, 303)
        params = parse_qs(urlsplit(reply.location).query, keep_blank_values=True)
        self.assertEqual(params["scope"], [""])
        self.assertEqual(params["code_challenge_method"], ["S256"])
        self.assertEqual(params["redirect_uri"], [ORIGIN + CALLBACK])
        return CALLBACK + "?state=" + params["state"][0] + "&code=fixture"

    def submit(self):
        location = self.start()
        reply = self.get(location + "&purpose=membership", ADMIN)
        self.assertEqual((reply.status_code, reply.location), (303, self.page))
        self.assertEqual(self.access(ADMIN)["state"], "owner_check")
        return location

    def assert_unmanaged(self, state, *, linked=False):
        row = self.access(ADMIN)
        self.assertEqual((row["state"], row["wanted"], row["managed"]), (state, 0, 0))
        self.assertIsNone(row["due"])
        self.assertIsNone(row["invitation_id"])
        self.assertEqual((row["account_id"], row["login"]),
                         (71, "Researcher") if linked else (None, None))
        self.assertFalse(github_store.unresolved(row))

    def test_owner_uses_my_access_without_self_grant_or_role_change(self):
        original = self.profile(ADMIN)
        self.assertEqual(original.level, "legacy")
        self.assertIn(b"Link your owner account", self.get("/", ADMIN).data)
        form = self.get(self.page, ADMIN).data
        self.assertIn(b"Verify with GitHub", form)
        self.assertIn(b'name="purpose" value="owner"', form)
        self.assertNotIn(b"Connect GitHub", form)
        self.assertEqual(self.post(self.page + "/github", action="grant", revision="0").status_code, 403)
        self.assertEqual(self.post("/connect/github", login="researcher").status_code, 403)
        callback = self.submit()
        self.assertEqual(self.get(callback, ADMIN).status_code, 403)
        self.github.identify.assert_called_once()
        pending = self.get(self.page, ADMIN)
        self.assertEqual(pending.headers["Refresh"], "3")
        self.assertIn(b"Refresh status", pending.data)
        self.assertNotIn(b"github.com/Researcher", pending.data)
        with patch("account_web.time", return_value=self.access(ADMIN)["due"] + 21):
            self.assertNotIn("Refresh", self.get(self.page, ADMIN).headers)
        self.assertTrue(self.worker.run_one())
        self.assertFalse(self.worker.run_one())
        self.assertEqual(self.org.method_calls, [call.membership("Researcher", read_only=True)])
        self.assert_unmanaged("owner", linked=True)
        self.assertEqual(self.profile(ADMIN), original)
        self.assertIsNone(self.access(MEMBER))
        self.assertEqual(self.directory.writes, [])
        result = self.get(self.page, ADMIN)
        self.assertNotIn("Refresh", result.headers)
        self.assertIn(b"Owner linked", result.data)
        self.assertIn(b"Researcher", result.data)
        self.assertNotIn(b"github.com/Researcher", result.data)
        self.assertNotIn(b"Verify with GitHub", result.data)
        self.assertEqual(self.connect(login="other").status_code, 409)
        self.assertEqual([(e["actor"], e["subject"], e["action"], e["outcome"]) for e in self.audit.latest()], [
            ("accounts-github-worker", ADMIN, "link owner ID 71", "Owner linked"),
            (ADMIN, ADMIN, "verify owner", "Queued"),
        ])

    def test_origin_form_and_approver_requirements(self):
        self.assertEqual(self.connect(origin="null").status_code, 403)
        self.assertEqual(self.connect(purpose=["owner", "membership"]).status_code, 400)
        self.assertEqual(self.connect(login=["researcher", "another"]).status_code, 400)
        self.assertEqual(self.connect(purpose="admin").status_code, 400)
        self.assertEqual(self.connect(MEMBER).status_code, 403)
        self.waive(MEMBER)
        self.assertEqual(self.get("/activity", MEMBER).status_code, 200)
        self.assertNotIn(b"Verify with GitHub", self.get(f"/users/{MEMBER}", MEMBER).data)
        self.assertNotIn(b"Verify with GitHub", self.get(self.page, MEMBER).data)
        self.assertEqual(self.connect(MEMBER).status_code, 403)
        self.assertIsNone(self.access(MEMBER))
        self.assertIsNone(self.access(ADMIN))

    def test_designated_full_manager_needs_no_additional_grant_to_verify_ownership(self):
        self.waive(ADMIN)
        original = self.profile(ADMIN)
        self.submit()
        self.assertTrue(self.worker.run_one())
        self.assert_unmanaged("owner", linked=True)
        self.assertEqual(self.profile(ADMIN), original)
        self.assertEqual(self.org.method_calls, [call.membership("Researcher", read_only=True)])

    def test_no_bypass_for_guest_probation_revocation_or_unresolved_changes(self):
        actor = self.directory.user(ADMIN)
        with self.audit.connection() as db:
            change = self.audit._record(db, actor, actor, "Lab access", "grant", "Unknown")
        self.assertEqual(self.connect().status_code, 403)
        self.audit.finish(change, "Applied")
        for level in ("guest", "full", "revoked"):
            with self.audit.connection() as db:
                membership.set_level(db, ADMIN, level)
            self.assertEqual(self.connect().status_code, 403)
            self.assertNotIn(b"Verify with GitHub", self.get(self.page, ADMIN).data)
        self.assertIsNone(self.access(ADMIN))

    def test_oauth_cannot_switch_subject_browser_attempt_or_account(self):
        first = self.start()
        second = self.start()
        self.assertEqual(self.get(first, ADMIN).status_code, 403)
        self.assertEqual(self.get(second, MEMBER).status_code, 403)
        other = self.app.test_client()
        self.assertEqual(other.get(second, base_url=ORIGIN, headers={"X-Forwarded-User": ADMIN}).status_code, 403)
        denied = self.get(second + "&error=access_denied", ADMIN)
        self.assertEqual(denied.status_code, 400)
        self.assertIn((self.page + "#github-heading").encode(), denied.data)
        self.assertEqual(self.get(second, ADMIN).status_code, 403)
        self.github.identify.assert_not_called()
        self.github.identify.return_value = {"id": 72, "login": "wrong"}
        self.assertEqual(self.get(self.start(), ADMIN).status_code, 409)
        self.assert_unmanaged("owner_link")
        self.assertFalse(self.worker.run_one())

    def test_archived_link_is_never_transferred(self):
        with self.audit.connection() as db:
            self.audit.record_archive_change(db, self.directory.user(ADMIN), self.directory.user(MEMBER), True)
            db.execute("""INSERT INTO github_access(subject, account_id, login, wanted, state)
                          VALUES(?, 71, 'old-login', 0, 'off')""", (MEMBER,))
        self.assertEqual(self.connect(MEMBER).status_code, 403)
        self.assertEqual(self.get(self.start(), ADMIN).status_code, 409)
        self.assert_unmanaged("owner_link")
        self.assertEqual(self.access(MEMBER)["account_id"], 71)

    def test_approver_lost_during_oauth_exchange(self):
        def reply(*args):
            self.directory.memberships[ADMIN].discard(APPROVER)
            return self.identity
        self.github.identify.side_effect = reply
        self.assertEqual(self.get(self.start(), ADMIN).status_code, 403)
        self.assert_unmanaged("owner_link")

    def test_concurrent_grant_requires_separate_oauth(self):
        def grant(*args):
            with self.audit.connection() as db:
                membership.set_level(db, ADMIN, "full", github=True)
            return self.identity
        self.github.identify.side_effect = grant
        self.assertEqual(self.get(self.start(), ADMIN).status_code, 409)
        self.assertIsNone(self.access(ADMIN)["account_id"])
        self.assertEqual(self.access(ADMIN)["state"], "link")
        self.waive(ADMIN)
        self.assertEqual(self.connect().status_code, 409)
        self.assertIn(b"Connect GitHub", self.get(self.page, ADMIN).data)
        self.assertFalse(self.worker.run_one())

    def test_only_current_direct_owner_of_exact_id_is_accepted(self):
        for record in (None, self.owner | {"role": "member"}, self.owner | {"state": "pending"},
                       self.owner | {"direct_membership": False}, self.owner | {"user": {"id": 72}},
                       self.owner | {"enterprise_teams_providing_indirect_membership": ["team"]}):
            with self.subTest(record=record):
                self.org.membership.return_value = record
                self.submit()
                self.assertTrue(self.worker.run_one())
                self.assert_unmanaged("owner_denied")
                self.assertIn(b"Verify with GitHub", self.get(self.page, ADMIN).data)
        self.org.membership.return_value = self.owner
        self.submit()
        self.assertTrue(self.worker.run_one())
        self.assert_unmanaged("owner", linked=True)
        self.assertEqual(self.org.method_calls, [call.membership("Researcher", read_only=True)] * 7)

    def test_worker_rechecks_current_approver_and_lab_identity(self):
        for group in (APPROVER, LAB):
            self.submit()
            self.directory.memberships[ADMIN].discard(group)
            self.assertTrue(self.worker.run_one())
            self.assert_unmanaged("owner_error")
            self.directory.memberships[ADMIN].add(group)
        self.submit()
        self.directory.records[ADMIN]["emailVerified"] = False
        self.assertTrue(self.worker.run_one())
        self.assert_unmanaged("owner_error")

    def test_grant_pause_and_archive_during_proof(self):
        set_github_pause(self.audit, "operator", True)
        self.assertEqual(self.connect().status_code, 403)
        self.assertNotIn(b"Verify with GitHub", self.get(self.page, ADMIN).data)
        set_github_pause(self.audit, "operator", False)
        self.submit()
        set_github_pause(self.audit, "operator", True)
        self.assertTrue(self.worker.run_one())
        self.assert_unmanaged("owner_error")
        set_github_pause(self.audit, "operator", False)
        self.submit()
        with self.audit.connection() as db:
            self.audit.record_archive_change(db, self.directory.user(MEMBER), self.directory.user(ADMIN), True)
        self.assertTrue(self.worker.run_one())
        self.assert_unmanaged("owner_error")

    def test_withdrawal_while_worker_reads_invalidates_the_proof(self):
        def withdraw(*args, **kwargs):
            with self.audit.connection() as db:
                membership.withdraw(db, self.directory.user(ADMIN))
            return self.owner
        self.submit()
        self.org.membership.side_effect = withdraw
        self.assertTrue(self.worker.run_one())
        self.assert_unmanaged("off")
        self.assertFalse(self.worker.run_one())
        self.assertEqual(self.org.method_calls, [call.membership("Researcher", read_only=True)])

    def test_expiry_and_rate_limit_release_unverified_id(self):
        self.submit()
        with patch("github_worker.time.time", return_value=self.access(ADMIN)["due"] + github_store.OWNER_CHECK_TTL):
            self.assertTrue(self.worker.run_one())
        self.assert_unmanaged("owner_error")
        self.org.membership.assert_not_called()
        self.submit()
        self.org.membership.side_effect = GitHubError(429, 120)
        self.assertTrue(self.worker.run_one())
        self.assert_unmanaged("owner_error")
        self.submit()
        self.assertFalse(self.worker.run_one())
        self.org.membership.assert_called_once_with("Researcher", read_only=True)

    def test_offline_worker_does_not_block_retry_or_other_profiles_after_expiry(self):
        self.submit()
        with self.audit.connection() as db:
            db.execute("UPDATE github_access SET due=1 WHERE subject=?", (ADMIN,))
        form = self.get(self.page, ADMIN)
        self.assertIn(b"Verification incomplete", form.data)
        self.assertNotIn(b"Researcher", form.data)
        self.assertIn(b"Verify with GitHub", form.data)
        self.assertIn(b"Link your owner account", self.get("/", ADMIN).data)
        self.submit()
        self.assertEqual(self.audit.latest()[1]["outcome"], "Expired")

        # Expiry can occur during another person's ordinary OAuth handshake.
        self.grant()
        link = self.post("/connect/github", GUEST, login="researcher")
        state = parse_qs(urlsplit(link.location).query)["state"][0]
        with self.audit.connection() as db:
            db.execute("UPDATE github_access SET due=1 WHERE subject=?", (ADMIN,))
        self.assertEqual(self.get(CALLBACK + "?code=fixture&state=" + state).status_code, 303)
        self.assert_unmanaged("owner_error")
        self.assertEqual(self.access(GUEST)["account_id"], 71)
        self.assertEqual(self.access(GUEST)["state"], "check")

    def test_pre_accounts_appointment_is_archived_instead_of_deleted(self):
        self.submit()
        self.worker.run_one()
        self.directory.memberships[ADMIN].clear()
        self.directory.memberships[MEMBER].add(APPROVER)
        email = self.directory.user(ADMIN)["email"]
        self.assertIn(ADMIN, self.audit.admitted_subjects())
        self.assertEqual(self.get(self.page + "/delete", MEMBER).status_code, 409)
        self.assertEqual(self.post(self.page + "/delete", MEMBER, email=email).status_code, 409)
        self.assertEqual(self.directory.deleted, [])
        self.assertEqual(self.post(self.page + "/archive", MEMBER, action="archive", email=email).status_code, 303)
        self.assertIn(ADMIN, self.audit.archived_subjects())
        self.assert_unmanaged("owner", linked=True)
        self.assertFalse(self.worker.run_one())

    def test_inventory_requires_completed_proof(self):
        roster = Mock()
        roster.members.return_value = [self.identity]
        self.submit()
        with self.audit.connection() as db:
            self.assertEqual(compare(roster, db)[0]["match"], "unmatched")
        self.assertTrue(self.worker.run_one())
        with self.audit.connection() as db:
            entry, = compare(roster, db)
        self.assertEqual((entry["subject"], entry["role"], entry["managed"]), (ADMIN, "owner", False))

    def test_same_release_without_overlay_preserves_pending_proof_across_rollback(self):
        self.submit()
        paused = create_app(self.directory, self.audit, (LAB, APPROVER, {})).test_client()
        headers = {"X-Forwarded-User": ADMIN, "Origin": ORIGIN}
        self.assertEqual(paused.get("/", base_url=ORIGIN, headers=headers).status_code, 200)
        detail = paused.get(self.page, base_url=ORIGIN, headers=headers)
        self.assertNotIn("Refresh", detail.headers)
        self.assertIn(b"GitHub is paused", detail.data)
        self.assertNotIn(b"Researcher", detail.data)
        self.assertEqual(paused.post("/connect/github", base_url=ORIGIN, headers=headers,
                                     data={"purpose": "owner", "login": "other"}).status_code, 403)
        self.assertEqual(self.access(ADMIN)["state"], "owner_check")
        resumed = Worker(self.audit, self.directory, LAB, self.org, approver=APPROVER)
        self.assertTrue(resumed.run_one())
        self.assert_unmanaged("owner", linked=True)
        self.assertEqual(self.org.method_calls, [call.membership("Researcher", read_only=True)])

    def test_later_management_changes_and_base_stack_preserve_owner(self):
        self.submit()
        self.worker.run_one()
        self.directory.memberships[MEMBER].add(APPROVER)
        path = self.page + "/level"
        self.assertEqual(self.post(path, MEMBER, previous="legacy", level="full").status_code, 303)
        rev = self.access(ADMIN)["revision"]
        for action in ("grant", "adopt", "remove", "retry", "check"):
            self.assertEqual(self.post(self.page + "/github", MEMBER, action=action, revision=rev).status_code, 409)
        self.assertEqual(self.post(path, MEMBER, previous="full", level="guest").status_code, 303)
        with self.audit.connection() as db:
            membership.withdraw(db, self.directory.user(ADMIN))
        self.assert_unmanaged("owner", linked=True)
        self.assertFalse(self.worker.run_one())
        self.assertEqual(self.org.method_calls, [call.membership("Researcher", read_only=True)])
        base = create_app(self.directory, self.audit, (LAB, APPROVER, {})).test_client()
        result = base.get(self.page, base_url=ORIGIN, headers={"X-Forwarded-User": MEMBER})
        self.assertIn(b"Owner linked", result.data)
        self.assertNotIn(b"Verify with GitHub", result.data)
