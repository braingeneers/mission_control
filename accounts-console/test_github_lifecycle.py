"""One email through verified GitHub access and settled withdrawal."""
from pathlib import Path
import sqlite3
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from app import ORIGIN, create_app
from accounts_admin import main as admin, set_github_pause
from audit import Audit
import github_store
from github_client import GitHubLogin
from github_web import CALLBACK
from github_worker import Worker
from test_app import ADMIN, APPROVER, GUEST, LAB, ROLE
from test_membership import Fixture


class Lifecycle(Fixture):
    def setUp(self):
        super().setUp()
        self.org = Mock()
        self.worker = Worker(self.audit, self.directory, LAB, self.org)
        self.user = {"id": 71, "login": "Researcher"}
        self.github.authorize_url = GitHubLogin("test-client", "test-secret").authorize_url
        self.github.identify.return_value = self.user
        self.org.user.return_value = self.user
        self.org.membership.return_value = None
        self.org.members.return_value = []
        self.org.invitations.return_value = []
        self.org.invite.return_value = 4901

    def approve_and_link(self):
        self.assertEqual(self.post("/invitations", email="guest@example.org").status_code, 303)
        self.assertIn(b"Includes GitHub", self.get("/?tab=invitations", ADMIN).data)
        self.assertIsNone(self.access())
        self.assertEqual(self.client.get(self.sent[0]).status_code, 302)
        self.assertEqual(self.client.get("/invite/callback?state=fixture&code=test", base_url=ORIGIN).status_code, 303)
        self.assertIn(b"Connect GitHub", self.get("/").data)
        self.assertEqual(self.get("/activity").status_code, 403)
        begin = self.post("/connect/github", GUEST, login="researcher")
        state = parse_qs(urlsplit(begin.location).query)["state"][0]
        verified = self.get(f"{CALLBACK}?code=synthetic&state={state}")
        self.assertEqual(verified.status_code, 303)
        self.assertEqual(self.access()["state"], "check")
        self.assertIsNone(self.access()["invitation_id"])
        self.assertTrue(self.worker.run_one())
        self.org.invite.assert_called_once_with(71)
        self.assertEqual(self.access()["state"], "pending")
        self.assertIn(b"Open GitHub to accept", self.get("/").data)
        pending = self.get(f"/users/{GUEST}").data
        self.assertIn(b"Last checked", pending)
        self.assertIn(b"https://github.com/braingeneers", pending)
        self.assertEqual(self.client.get(self.sent[0]).status_code, 410)

    def accept(self):
        self.org.membership.return_value = {
            "state": "active", "user": self.user, "role": "member", "direct_membership": True,
            "enterprise_teams_providing_indirect_membership": [],
        }
        self.assertEqual(self.post(f"/users/{GUEST}/github", action="check",
                                   revision=self.access()["revision"]).status_code, 303)
        self.assertTrue(self.worker.run_one())
        self.assertIn(b"Accounts manages this GitHub", self.get(f"/users/{GUEST}").data)
        self.assertTrue(self.access()["managed"])

    def settle(self):
        self.assertTrue(self.worker.run_one())
        self.org.remove.assert_called_once_with("Researcher")
        self.assertEqual(self.access()["state"], "confirming")
        self.org.membership.return_value = None
        with self.audit.connection() as db:
            db.execute("UPDATE github_access SET due=0 WHERE subject=?", (GUEST,))
        self.assertTrue(self.worker.run_one())
        self.assertEqual(self.access()["state"], "removed")
        self.assertFalse(self.access()["managed"])
        self.org.members.assert_called_once()
        self.assertIn("Removed", [e["outcome"] for e in self.audit.latest()])

    def test_invite_connect_accept_revoke_and_archive(self):
        self.approve_and_link()
        self.accept()
        self.assertEqual(self.revoke().status_code, 303)
        self.assertEqual(self.get("/").status_code, 403)
        self.settle()
        self.assertEqual(self.post(f"/users/{GUEST}/archive", action="archive", email="guest@example.org").status_code,
                         303)
        self.assertEqual(len(self.sent), 1)
        self.org.invite.assert_called_once()
        self.assertEqual(self.directory.writes, [(GUEST, LAB, True), (GUEST, LAB, False)])

    def test_service_only_revoke_while_paused_survives_restart(self):
        self.approve_and_link()
        self.accept()
        # Roll back to the same image without the login volume or running worker.
        paused = create_app(self.directory, self.audit, (LAB, APPROVER, {ROLE: "Researcher"}))
        self.client = paused.test_client()
        self.assertIn(b"GitHub is paused", self.get(f"/users/{GUEST}", ADMIN).data)
        self.assertEqual(self.post(f"/users/{GUEST}/github", action="remove",
                                   revision=self.access()["revision"]).status_code, 303)
        self.assertEqual(self.post("/connect/github", GUEST, login="researcher").status_code, 403)
        self.assertEqual(self.access()["state"], "removing")
        self.assertIn(LAB, self.directory.memberships[GUEST])
        self.org.remove.assert_not_called()
        self.worker = Worker(self.audit, self.directory, LAB, self.org)
        self.settle()
        self.assertEqual(self.get("/").status_code, 200)

    def test_audited_pause_survives_backup_and_still_processes_removals(self):
        self.approve_and_link()
        self.accept()
        with patch("accounts_admin.configured_audit", return_value=self.audit), patch(
                "sys.argv", ["accounts_admin", "pause-github", "--by", "lab-operator"]):
            admin()
        self.assertIn(b"New GitHub grants are paused", self.get("/").data)
        self.assertEqual(self.post("/invitations", email="new@example.org").status_code, 303)
        self.assertNotIn(b"Includes GitHub", self.get("/?tab=invitations", ADMIN).data)
        self.assertEqual(self.revoke().status_code, 303)
        backup = Path(self.audit.path).with_name("backup.sqlite")
        with sqlite3.connect(Path(self.audit.path).absolute().as_uri() + "?mode=ro", uri=True) as source:
            with sqlite3.connect(backup) as dest:
                source.backup(dest)
        self.audit = Audit(backup)
        with self.audit.connection() as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertTrue(github_store.paused(db))
            self.assertEqual(github_store.get(db, GUEST)["state"], "removing")
        self.worker = Worker(self.audit, self.directory, LAB, self.org)
        self.settle()
        self.assertIn("pause grants", [e["action"] for e in self.audit.latest()])
        self.assertIn("operator/lab-operator", [e["actor"] for e in self.audit.latest()])

    def test_pausing_before_connection_blocks_it_until_resume(self):
        self.grant()
        set_github_pause(self.audit, "operator", True)
        self.assertEqual(self.post("/connect/github", GUEST, login="researcher").status_code, 403)
        self.assertNotIn(b"Connect GitHub", self.get(f"/users/{GUEST}").data)
        set_github_pause(self.audit, "operator", False)
        self.assertIn(b"Connect GitHub", self.get(f"/users/{GUEST}").data)
