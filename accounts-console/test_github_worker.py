from unittest.mock import Mock, patch

from accounts_admin import set_github_pause
from github_client import GitHubError
from github_worker import Worker
import membership
from test_app import ADMIN, GUEST, LAB, MEMBER
from test_membership import Fixture


class WorkerTests(Fixture):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.grant().status_code, 303)
        with self.audit.connection() as db:
            db.execute("UPDATE github_access SET account_id=91, login='old', state='check', due=0 WHERE subject=?",
                       (GUEST,))
        self.org = Mock()
        self.identity = {"id": 91, "login": "researcher"}
        self.org.user.return_value = self.identity
        self.org.membership.return_value = None
        self.org.invitations.return_value = []
        self.org.members.return_value = []
        self.org.invite.return_value = 123
        self.worker = Worker(self.audit, self.directory, LAB, self.org)

    def run_check(self, expected):
        with self.audit.connection() as db:
            db.execute("UPDATE github_access SET due=0 WHERE subject=?", (GUEST,))
        self.assertTrue(self.worker.run_one())
        self.assertEqual(self.access()["state"], expected)

    def request(self, action):
        return self.post(f"/users/{GUEST}/github", action=action, revision=self.access()["revision"])

    def existing(self, **fields):
        record = dict(state="active", user=self.identity, role="member", direct_membership=True,
                      enterprise_teams_providing_indirect_membership=[])
        self.org.membership.return_value = dict(record, **fields)

    def pending(self, invite_id=123):
        self.existing(state="pending")
        self.org.invitations.return_value = [
            {"id": invite_id, "login": "Researcher", "role": "direct_member"},
        ]

    def assert_cannot_archive(self):
        result = self.post(f"/users/{GUEST}/archive", action="archive", email="guest@example.org")
        self.assertEqual(result.status_code, 409)

    def test_confirmed_cancellation_is_never_applied_to_a_subsequent_grant(self):
        self.run_check("pending")
        self.pending()
        self.revoke()

        def check_while_cancelling(invitation):
            self.assertEqual(self.request("check").status_code, 303)

        self.org.cancel.side_effect = check_while_cancelling
        self.run_check("confirming")
        self.existing()
        self.run_check("review")
        self.assert_cannot_archive()
        self.org.cancel.assert_called_once_with(123)
        self.org.remove.assert_not_called()

    def test_rename_during_negative_read_cannot_be_archived_as_removed(self):
        self.run_check("pending")
        self.existing()
        self.run_check("active")
        self.revoke()
        self.org.membership.return_value = None
        self.org.user.side_effect = [dict(self.identity), {"id": 91, "login": "newname"}]
        self.run_check("removing")
        self.assertEqual(self.access()["failures"], 1)
        self.assertTrue(self.access()["managed"])
        self.assert_cannot_archive()
        self.org.remove.assert_not_called()
        self.org.user.side_effect = None
        self.identity["login"] = "newname"
        self.existing()
        self.run_check("confirming")
        self.org.remove.assert_called_once_with("newname")

    def test_masked_404_cannot_clear_member_still_in_roster(self):
        self.run_check("pending")
        self.existing()
        self.run_check("active")
        self.revoke()
        self.org.membership.return_value = None
        self.org.members.return_value = [self.identity]
        self.run_check("removing")
        self.assertTrue(self.access()["managed"])
        self.assert_cannot_archive()

    def test_cancellation_timeout_retries_only_same_pending_id(self):
        self.run_check("pending")
        self.pending()
        self.revoke()
        self.org.cancel.side_effect = [GitHubError(503), None]
        self.run_check("deleting")
        self.run_check("confirming")
        self.assertEqual([args.args[0] for args in self.org.cancel.call_args_list], [123, 123])
        self.org.remove.assert_not_called()

    def test_confirmed_removal_followed_by_independent_regrant_is_not_replayed(self):
        self.run_check("pending")
        self.existing()
        self.run_check("active")
        self.revoke()
        self.run_check("confirming")
        self.worker = Worker(self.audit, self.directory, LAB, self.org)
        self.run_check("review")
        self.run_check("review")
        self.org.remove.assert_called_once_with("researcher")
        self.assert_cannot_archive()

    def test_crash_while_deleting_needs_review_if_same_member_is_active(self):
        self.run_check("pending")
        self.existing()
        self.run_check("active")
        self.revoke()
        self.org.remove.side_effect = RuntimeError("simulated abrupt exit")
        with self.assertRaises(RuntimeError):
            self.worker.run_one()
        self.worker = Worker(self.audit, self.directory, LAB, self.org)
        self.run_check("review")
        self.org.remove.assert_called_once_with("researcher")
        self.assert_cannot_archive()

    def test_unknown_invitation_becoming_active_never_becomes_an_unmanaged_success(self):
        self.org.invite.side_effect = GitHubError(503)
        self.run_check("uncertain")
        self.existing()
        self.run_check("review")
        self.revoke()
        self.run_check("review")
        self.assert_cannot_archive()
        self.org.remove.assert_not_called()
        self.org.cancel.assert_not_called()
        self.org.membership.return_value = None
        self.run_check("removed")

    def test_operator_appointment_is_required_for_adoption(self):
        self.waive(MEMBER)
        self.existing()
        self.run_check("existing")
        path = f"/users/{GUEST}"
        self.assertNotIn(b"Manage this membership", self.get(path, MEMBER).data)
        self.assertIn(b"Manage this membership", self.get(path, ADMIN).data)
        self.assertEqual(self.post(path + "/github", MEMBER, action="adopt",
                                   revision=self.access()["revision"]).status_code, 409)
        self.assertFalse(self.access()["managed"])

    def test_lost_waiver_even_if_the_member_never_connected_github(self):
        self.waive(MEMBER)
        self.assertIsNone(self.access(MEMBER))
        self.directory.memberships[MEMBER].discard(LAB)
        while self.worker.check_one_member():
            pass
        self.assertEqual(self.profile(MEMBER).level, "revoked")
        self.assertFalse(self.profile(MEMBER).early)
        self.directory.memberships[MEMBER].add(LAB)
        self.assertEqual(self.get("/activity", MEMBER).status_code, 403)

    def test_regrant_waits_for_confirmation_before_writing_keycloak(self):
        self.run_check("pending")
        self.revoke()
        self.assertEqual(self.grant().status_code, 409)
        self.assertNotIn(LAB, self.directory.memberships[GUEST])
        self.assertEqual(self.profile().level, "revoked")
        self.assertEqual(self.access()["state"], "removing")
        self.assertEqual(self.post("/invitations", email="guest@example.org").status_code, 303)
        self.client.get(self.sent[-1])
        response = self.client.get("/invite/callback?state=fixture&code=test",
                                   base_url="https://accounts.braingeneers.gi.ucsc.edu")
        self.assertEqual(response.status_code, 403)
        self.assertNotIn(LAB, self.directory.memberships[GUEST])
        self.run_check("removed")
        self.assertEqual(self.grant().status_code, 303)

    def test_new_invitation_can_be_cancelled_before_acceptance(self):
        self.run_check("pending")
        self.assertTrue(self.access()["managed"])
        self.assertEqual(self.access()["invitation_id"], 123)
        self.org.invite.assert_called_once_with(91)
        self.pending()
        self.run_check("pending")
        self.org.invite.assert_called_once()
        self.assertEqual(self.request("remove").status_code, 303)
        self.run_check("confirming")
        self.org.cancel.assert_called_once_with(123)
        self.org.membership.return_value = None
        self.org.invitations.return_value = []
        self.run_check("removed")
        self.assertFalse(self.access()["managed"])
        self.assertIsNone(self.access()["due"])
        self.assertEqual(self.profile().level, "full")
        self.org.remove.assert_not_called()

    def test_admission_rename_and_revoke_verify_absence_before_archive(self):
        self.run_check("pending")
        self.existing()
        self.run_check("active")
        self.assertEqual(self.access()["login"], "researcher")
        self.identity["login"] = "renamed"
        self.assertEqual(self.revoke().status_code, 303)
        path = f"/users/{GUEST}/archive"
        self.assertEqual(self.post(path, action="archive", email="guest@example.org").status_code, 409)
        self.run_check("confirming")
        self.org.remove.assert_called_once_with("renamed")
        self.org.membership.return_value = None
        self.run_check("removed")
        self.assertEqual(self.post(path, action="archive", email="guest@example.org").status_code, 303)
        self.assertFalse(self.worker.run_one())
        self.assertIn("Removed", [r["outcome"] for r in self.audit.latest()])

    def test_existing_direct_membership_is_unmanaged_until_explicit_adoption(self):
        self.existing()
        self.run_check("existing")
        self.org.invite.assert_not_called()
        self.assertFalse(self.access()["managed"])
        self.assertEqual(self.request("adopt").status_code, 303)
        self.assertFalse(self.access()["managed"])
        self.run_check("active")
        self.assertTrue(self.access()["managed"])
        self.revoke()
        self.run_check("confirming")
        self.org.remove.assert_called_once_with("researcher")

    def test_existing_member_and_pending_invitation_are_left_alone(self):
        self.existing()
        self.run_check("existing")
        self.assertEqual(self.request("remove").status_code, 303)
        self.assertIsNone(self.access()["due"])
        self.org.remove.assert_not_called()
        self.assertEqual(self.request("grant").status_code, 303)
        self.pending(447)
        self.run_check("outside")
        self.assertEqual(self.revoke().status_code, 303)
        self.assertFalse(self.worker.run_one())
        self.org.cancel.assert_not_called()
        self.org.invite.assert_not_called()

    def test_owner_promotion_during_adoption_and_indirect_access_protected(self):
        self.existing()
        self.run_check("existing")
        self.assertEqual(self.request("adopt").status_code, 303)
        self.existing(role="admin")
        self.run_check("protected")
        self.assertEqual(self.request("adopt").status_code, 409)
        self.existing(direct_membership=False)
        self.run_check("protected")
        self.existing(enterprise_teams_providing_indirect_membership=["enterprise"])
        self.run_check("protected")
        self.assertEqual(self.request("remove").status_code, 303)
        self.org.remove.assert_not_called()
        self.org.invite.assert_not_called()

    def test_never_remove_new_owner_or_wrong_numeric_id(self):
        self.run_check("pending")
        self.revoke()
        self.existing(user={"id": 944, "login": "researcher"})
        self.run_check("removing")
        self.assertEqual(self.access()["failures"], 1)
        self.existing(role="admin")
        self.run_check("protected")
        self.assertTrue(self.access()["managed"])
        self.assertEqual(self.access()["invitation_id"], 123)
        self.assert_cannot_archive()
        self.org.remove.assert_not_called()
        self.org.cancel.assert_not_called()

    def test_lost_invitation_and_new_invitation_from_another_owner(self):
        self.run_check("pending")
        self.pending(777)
        self.revoke()
        self.run_check("review")
        self.assertEqual(self.access()["invitation_id"], 123)
        self.assert_cannot_archive()
        self.org.cancel.assert_not_called()
        self.org.remove.assert_not_called()

    def test_external_removal_or_expiry_requires_intentional_new_invitation(self):
        self.run_check("pending")
        self.run_check("missing")
        self.assertIsNone(self.access()["due"])
        self.org.invite.assert_called_once()
        self.assertEqual(self.request("retry").status_code, 303)
        self.run_check("pending")
        self.existing()
        self.run_check("active")
        self.org.membership.return_value = None
        self.run_check("missing")
        self.assertEqual(self.org.invite.call_count, 2)
        self.assertFalse(self.access()["managed"])

    def test_revocation_racing_invite_preserves_id_for_cleanup(self):
        def send(account_id):
            self.assertEqual(self.revoke().status_code, 303)
            return 123
        self.org.invite.side_effect = send
        self.run_check("removing")
        self.assertEqual(self.access()["invitation_id"], 123)
        self.pending()
        self.run_check("confirming")
        self.org.cancel.assert_called_once_with(123)

    def test_acceptance_during_cancel_is_reconciled(self):
        self.run_check("pending")
        self.pending()
        self.revoke()
        self.org.cancel.side_effect = GitHubError(404)
        self.run_check("cancel_race")
        self.existing()
        self.run_check("confirming")
        self.org.remove.assert_called_once_with("researcher")
        self.org.membership.return_value = None
        self.org.invitations.return_value = []
        self.run_check("removed")

    def test_cancelled_approval_cannot_send_or_adopt(self):
        def revoke_while_reading(login):
            self.revoke()
            return None
        self.org.membership.side_effect = revoke_while_reading
        self.run_check("off")
        self.org.invite.assert_not_called()

    def test_pause_during_provider_read_prevents_queued_post_until_explicit_resume(self):
        def pause(login):
            set_github_pause(self.audit, "operator", True)
            return None
        self.org.membership.side_effect = pause
        self.run_check("check")
        self.assertFalse(self.worker.run_one())
        self.org.invite.assert_not_called()
        self.org.membership.side_effect = None
        set_github_pause(self.audit, "operator", False)
        self.run_check("pending")
        self.org.invite.assert_called_once_with(91)

    def test_provider_outage_does_not_drop_removal_or_retry_writes_blindly(self):
        self.run_check("pending")
        self.existing()
        self.run_check("active")
        self.revoke()
        self.org.remove.side_effect = GitHubError()
        self.run_check("deleting")
        self.assertGreater(self.access()["due"], 0)
        self.assertEqual(self.access()["failures"], 1)
        self.org.membership.return_value = None
        self.run_check("removed")
        self.org.remove.assert_called_once()
        self.assertEqual(self.access()["failures"], 0)

    def test_rate_limit_delays_all_reads(self):
        self.org.user.side_effect = GitHubError(403, retry_after=900)
        with patch("github_worker.time.time", return_value=5_000):
            self.run_check("check")
            self.assertEqual(self.worker.blocked_until, 5_900)
            self.assertEqual(self.access()["due"], 5_900)
            self.assertFalse(self.worker.run_one())
        self.org.invite.assert_not_called()

    def test_uncertain_invite_not_resent_or_adopted(self):
        self.org.invite.side_effect = GitHubError(503)
        self.run_check("uncertain")
        self.worker = Worker(self.audit, self.directory, LAB, self.org)
        self.pending()
        self.run_check("review")
        self.assertFalse(self.access()["managed"])
        self.org.invite.assert_called_once()
        self.revoke()
        self.assert_cannot_archive()
        self.org.cancel.assert_not_called()

    def test_crash_in_sending_never_repeats_invitation_on_recovery(self):
        self.org.invite.side_effect = RuntimeError("simulated abrupt exit")
        with self.assertRaises(RuntimeError):
            self.worker.run_one()
        self.assertEqual(self.access()["state"], "sending")
        self.worker = Worker(self.audit, self.directory, LAB, self.org)
        self.run_check("uncertain")
        self.run_check("missing")
        self.org.invite.assert_called_once()

    def test_disabled_keycloak_identity_triggers_removal(self):
        self.run_check("pending")
        self.existing()
        self.run_check("active")
        self.directory.records[GUEST]["enabled"] = False
        self.run_check("removing")
        self.assertEqual(self.profile().level, "revoked")
        self.run_check("confirming")
        self.org.remove.assert_called_once_with("researcher")

    def test_demotion_to_guest_and_recovery_after_role_change(self):
        self.run_check("pending")
        self.existing()
        self.assertEqual(self.post(f"/users/{GUEST}/level", previous="full", level="guest").status_code, 303)
        self.assertEqual(self.profile().level, "guest")
        self.run_check("confirming")
        self.assertEqual(self.post(f"/users/{GUEST}/level", previous="guest", level="full").status_code, 409)
        self.org.membership.return_value = None
        self.run_check("removed")
        self.assertEqual(self.post(f"/users/{GUEST}/level", previous="guest", level="full").status_code, 303)
        self.assertEqual(self.access()["state"], "check")
