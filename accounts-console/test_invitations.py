from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from unittest import TestCase
from unittest.mock import Mock, patch

from audit import Audit
from invitations import INVITATION_LIFETIME, Invitations, InvitationUnavailable, token_digest


INVITER = {"id": "inviter-id", "email": "approver@example.test"}
INVITEE = {"id": "invitee-id", "email": "guest@example.test"}


class InvitationsTest(TestCase):
    def setUp(self):
        state = TemporaryDirectory()
        self.addCleanup(state.cleanup)
        self.audit = Audit(Path(state.name) / "audit.sqlite")
        self.invitations = Invitations(self.audit)

    def issue(self, address=INVITEE["email"]):
        return token_digest(self.invitations.create(address, INVITER))

    def test_token_fingerprint_expiry_and_queue_state_are_persisted(self):
        with patch("invitations.time", return_value=1_000):
            raw = self.invitations.create("  GUEST@EXAMPLE.TEST  ", INVITER)
            digest = token_digest(raw)
            pending = self.invitations.lookup(digest)
            self.assertEqual(pending["digest"], digest)
            self.assertNotIn(raw, tuple(pending))
            self.assertNotIn(raw, tuple(self.invitations.pending()[0]))
            self.assertIsNone(self.invitations.lookup(raw))
            self.assertEqual(pending["email"], INVITEE["email"])
            self.assertEqual(pending["expires_at"], 1_000 + INVITATION_LIFETIME)
            self.assertEqual(pending["delivery"], "Unknown")
            self.invitations.mark_delivery(digest)
            self.invitations.mark_delivery(digest, queued=False)
            self.assertEqual(self.invitations.lookup(digest)["delivery"], "Queued")

        with patch("invitations.time", return_value=1_000 + INVITATION_LIFETIME):
            apply = Mock()
            self.assertIsNone(self.invitations.lookup(digest))
            with self.assertRaises(InvitationUnavailable):
                self.invitations.redeem(digest, INVITEE, apply)
            apply.assert_not_called()
        self.assertEqual(self.audit.latest(), [])

    def test_concurrent_creation_reserves_one_live_invitation_per_address(self):
        second_worker = Invitations(Audit(self.audit.path))
        ready = Barrier(2)

        def create(invitations, address):
            ready.wait(3)
            try:
                return token_digest(invitations.create(address, INVITER))
            except InvitationUnavailable:
                return None

        with ThreadPoolExecutor(max_workers=2) as workers:
            first = workers.submit(create, self.invitations, "GUEST@EXAMPLE.TEST")
            second = workers.submit(create, second_worker, INVITEE["email"])
            winners = [digest for digest in (first.result(timeout=4), second.result(timeout=4)) if digest]
        [pending] = self.invitations.pending()
        self.assertEqual(winners, [pending["digest"]])
        self.assertEqual(pending["email"], INVITEE["email"])

    def test_existing_records_keep_native_verification_when_column_is_added(self):
        legacy_digest = self.issue()
        with self.audit.connection() as connection:
            connection.execute("ALTER TABLE invitations DROP COLUMN mailbox_proof")
        upgraded = Invitations(self.audit)
        self.assertEqual(upgraded.lookup(legacy_digest)["mailbox_proof"], 0)
        fresh = upgraded.create("new@example.test", INVITER, mailbox_proof=True)
        self.assertEqual(upgraded.lookup(token_digest(fresh))["mailbox_proof"], 1)

    def test_uncertain_queue_result_remains_active_until_definite_rejection(self):
        digest = self.issue()
        self.invitations.mark_delivery(digest, queued=False, uncertain=True)
        self.assertEqual(self.invitations.lookup(digest)["delivery"], "Unknown")
        with self.assertRaises(InvitationUnavailable):
            self.issue()
        self.invitations.mark_delivery(digest, queued=False)
        self.assertIsNone(self.invitations.lookup(digest))
        with self.audit.connection() as connection:
            rejected = connection.execute("SELECT * FROM invitations WHERE digest = ?", (digest,)).fetchone()
        self.assertEqual(rejected["delivery"], "Rejected")
        self.assertIsNotNone(rejected["invalidated_at"])
        self.assertNotEqual(self.issue(), digest)

    def test_revocation_of_bound_invitation_preserves_unknown_audit_and_allows_reissue(self):
        digest = self.issue()
        with self.assertRaises(TimeoutError):
            self.invitations.redeem(digest, INVITEE, Mock(side_effect=TimeoutError()))
        with self.assertRaises(InvitationUnavailable):
            self.issue()
        [event] = self.audit.latest()
        self.assertTrue(self.invitations.revoke(digest))
        self.assertFalse(self.invitations.revoke(digest))
        self.assertIsNone(self.invitations.lookup(digest))
        self.assertEqual(self.invitations.pending(), [])
        self.assertEqual(self.audit.latest(), [event])
        apply = Mock()
        with self.assertRaises(InvitationUnavailable):
            self.invitations.redeem(digest, INVITEE, apply)
        apply.assert_not_called()
        self.assertNotEqual(self.issue(), digest)

    def test_wrong_address_cannot_bind_or_apply(self):
        digest = self.issue()
        apply = Mock()
        with self.assertRaises(InvitationUnavailable):
            self.invitations.redeem(digest, dict(INVITEE, email="another@example.test"), apply)
        self.assertIsNone(self.invitations.lookup(digest)["bound_subject"])
        self.assertEqual(self.audit.latest(), [])
        apply.assert_not_called()

    def test_invitation_cannot_bind_while_account_removal_is_unresolved(self):
        digest = self.issue()
        event = self.audit.start(INVITER, INVITEE, "Lab access", "delete pending account")
        apply = Mock(return_value=True)
        with self.assertRaises(InvitationUnavailable):
            self.invitations.redeem(digest, INVITEE, apply)
        apply.assert_not_called()
        self.assertIsNone(self.invitations.lookup(digest)["bound_subject"])
        self.audit.finish(event, "Rejected")
        self.invitations.redeem(digest, INVITEE, apply)
        apply.assert_called_once_with()

    def test_consumed_invitation_cannot_regrant_revoked_membership(self):
        digest = self.issue()
        apply = Mock(return_value=True)
        self.invitations.redeem(digest, INVITEE, apply)
        self.assertIsNone(self.invitations.lookup(digest))
        self.assertFalse(self.invitations.revoke(digest))
        with self.assertRaises(InvitationUnavailable):
            self.invitations.redeem(digest, INVITEE, apply)
        apply.assert_called_once_with()
        [event] = self.audit.latest()
        self.assertEqual((event["actor"], event["actor_email"]), (INVITER["id"], INVITER["email"]))
        self.assertEqual((event["subject"], event["subject_email"]), (INVITEE["id"], INVITEE["email"]))
        self.assertEqual((event["action"], event["group_name"], event["outcome"]),
                         ("accept invitation", "Lab access", "Applied"))
        self.assertIsNotNone(event["finished_at"])

    def test_ambiguous_write_keeps_a_single_audit_event_and_same_subject_retry(self):
        digest = self.issue()
        remote_members = set()

        def uncertain_grant():
            self.assertEqual(self.invitations.lookup(digest)["bound_subject"], INVITEE["id"])
            self.assertEqual(self.audit.latest()[0]["outcome"], "Unknown")
            remote_members.add(INVITEE["id"])
            raise TimeoutError()

        with self.assertRaises(TimeoutError):
            self.invitations.redeem(digest, INVITEE, uncertain_grant)
        [event] = self.audit.latest()
        self.assertEqual(event["outcome"], "Unknown")
        self.assertIsNone(event["finished_at"])

        # An independent worker recovers the saved binding after the first request ends.
        recovered = Invitations(Audit(self.audit.path))
        forbidden_apply = Mock()
        with self.assertRaises(InvitationUnavailable):
            recovered.redeem(digest, dict(INVITEE, id="different-id"), forbidden_apply)
        forbidden_apply.assert_not_called()

        def verify_grant():
            self.assertIn(INVITEE["id"], remote_members)
            return False

        recovered.redeem(digest, INVITEE, verify_grant)
        self.assertIsNone(recovered.lookup(digest))
        [finished] = self.audit.latest()
        self.assertEqual(finished["id"], event["id"])
        self.assertEqual(finished["outcome"], "Already applied")

    def test_concurrent_redemptions_apply_only_once(self):
        digest = self.issue()
        second_worker = Invitations(Audit(self.audit.path))
        apply_started = Event()
        apply_continue = Event()
        second_started = Event()
        duplicate_apply = Mock()

        def apply_first():
            apply_started.set()
            self.assertTrue(apply_continue.wait(3))

        def second_redeem():
            second_started.set()
            second_worker.redeem(digest, INVITEE, duplicate_apply)

        with ThreadPoolExecutor(max_workers=2) as workers:
            first = workers.submit(self.invitations.redeem, digest, INVITEE, apply_first)
            try:
                self.assertTrue(apply_started.wait(3))
                second = workers.submit(second_redeem)
                self.assertTrue(second_started.wait(3))
            finally:
                apply_continue.set()
            first.result(timeout=4)
            with self.assertRaises(InvitationUnavailable):
                second.result(timeout=4)
        duplicate_apply.assert_not_called()
        self.assertEqual(len(self.audit.latest()), 1)
