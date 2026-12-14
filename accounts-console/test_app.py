import tempfile
import unittest
from pathlib import Path
from uuid import UUID

from app import HOST, ORIGIN, PILOT_HOST, create_app
from audit import Audit
from keycloak import KeycloakError


ADMIN, MEMBER, GUEST, UNVERIFIED, UNLINKED = [str(UUID(int=n)) for n in range(1, 6)]
LAB, APPROVER, ROLE = [str(UUID(int=n)) for n in range(6, 9)]


class Directory:
    def __init__(self):
        self.records = {}
        for user_id, name in [(ADMIN, "Admin"), (MEMBER, "Member"), (GUEST, "Guest"),
                              (UNVERIFIED, "Unverified"), (UNLINKED, "Unlinked")]:
            self.records[user_id] = dict(
                id=user_id, username=name.lower(), firstName=name, email=name.lower() + "@example.test",
                enabled=True, emailVerified=user_id != UNVERIFIED,
            )
        self.memberships = {ADMIN: {LAB, APPROVER}, MEMBER: {LAB}, GUEST: set(),
                            UNVERIFIED: set(), UNLINKED: set()}
        self.writes = []
        self.fail = None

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
        self.assertIn(b"guest@example.test", page.data)
        self.assertIn(b"Email unverified", page.data)
        self.assertNotIn(b"unlinked@example.test", page.data)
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
        self.assertIn(b"guest@example.test", self.get("/activity", ADMIN).data)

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

    def test_uncertain_remote_outcome_is_not_recorded_as_rejected(self):
        self.directory.fail = KeycloakError()
        self.assertEqual(self.change().status_code, 503)
        [uncertain] = self.audit.latest()
        self.assertEqual(uncertain["outcome"], "Unknown")
        self.assertIsNone(uncertain["finished_at"])
        self.directory.fail = KeycloakError(403)
        self.assertEqual(self.change().status_code, 503)
        self.assertEqual(self.audit.latest()[0]["outcome"], "Rejected")


if __name__ == "__main__":
    unittest.main()
