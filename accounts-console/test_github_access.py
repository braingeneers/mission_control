import base64
import hashlib
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from app import ORIGIN
from github_client import GitHubError, GitHubLogin
from github_web import CALLBACK, COOKIE
import membership
from test_app import ADMIN, GUEST, MEMBER
from test_membership import Fixture


class LinkingTests(Fixture):
    def setUp(self):
        super().setUp()
        self.grant()
        self.github.authorize_url = GitHubLogin("login-test", "dummy").authorize_url
        self.github.identify = Mock(return_value={"id": 71, "login": "Researcher"})

    def start(self, actor=GUEST, username="researcher"):
        response = self.post("/connect/github", actor, login=username)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
        url = urlsplit(response.location)
        self.assertEqual((url.scheme, url.netloc, url.path), ("https", "github.com", "/login/oauth/authorize"))
        query = parse_qs(url.query, keep_blank_values=True)
        self.assertEqual(query["redirect_uri"], [ORIGIN + CALLBACK])
        self.assertEqual(query["scope"], [""])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertEqual(query["login"], [username])
        cookie = response.headers["Set-Cookie"]
        for flag in ("Secure", "HttpOnly", "SameSite=Lax", "Path=/", COOKIE):
            self.assertIn(flag, cookie)
        self.challenge = query["code_challenge"][0]
        return CALLBACK + "?state=" + query["state"][0] + "&code=fixture-code"

    def test_oauth_verifies_account_and_stores_only_the_link(self):
        location = self.start()
        response = self.get(location)
        self.assertEqual((response.status_code, response.location), (303, "/users/" + GUEST))
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
        code, redirect_uri, verifier = self.github.identify.call_args.args
        self.assertEqual((code, redirect_uri), ("fixture-code", ORIGIN + CALLBACK))
        self.assertEqual(self.challenge,
                         base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode())
        row = self.access()
        self.assertEqual((row["account_id"], row["login"], row["state"]), (71, "Researcher", "check"))
        self.assertIsNotNone(row["due"])
        self.assertFalse(row["managed"])
        with self.audit.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM github_authorizations").fetchone()[0], 0)
        self.assertIn(self.get(location).status_code, (403, 409))
        self.github.identify.assert_called_once()
        self.assertEqual(self.post("/connect/github", GUEST, login="other").status_code, 409)
        self.assertNotIn(b"Researcher", self.get(f"/users/{GUEST}", MEMBER).data)
        self.assertNotIn("fixture-code", repr([dict(row) for row in self.audit.latest()]))

    def test_reject_forged_or_ambiguous_requests_and_wrong_browser(self):
        self.assertEqual(self.post("/connect/github", GUEST, origin="null", login="me").status_code, 403)
        self.assertEqual(self.post("/connect/github", GUEST, login="fake/name").status_code, 400)
        self.assertEqual(self.post("/connect/github", MEMBER, login="me").status_code, 403)
        location = self.start()
        self.assertEqual(self.get(location, MEMBER).status_code, 403)
        other = self.app.test_client()
        self.assertEqual(other.get(location, base_url=ORIGIN, headers={"X-Forwarded-User": GUEST}).status_code, 403)
        self.assertEqual(self.get(location + "&state=bogus").status_code, 403)
        self.assertEqual(self.get(CALLBACK + "?state=bad&code=test").status_code, 403)
        self.github.identify.assert_not_called()
        self.assertEqual(self.get(location + "&code=duplicate").status_code, 400)
        self.assertEqual(self.get(location).status_code, 403)
        self.github.identify.assert_not_called()

    def test_wrong_user_expired_state_and_provider_denial(self):
        location = self.start()
        with patch("github_web.time", return_value=2**34):
            self.assertEqual(self.get(location).status_code, 403)
        self.github.identify.assert_not_called()
        location = self.start()
        self.github.identify.return_value = {"id": 12, "login": "someone-else"}
        self.assertEqual(self.get(location).status_code, 409)
        self.assertEqual(self.get(location).status_code, 403)
        self.github.identify.side_effect = GitHubError(400)
        self.assertEqual(self.get(self.start()).status_code, 502)
        self.assertIsNone(self.access()["account_id"])

    def test_one_github_account_cannot_be_linked_to_two_users(self):
        self.assertEqual(self.get(self.start()).status_code, 303)
        with self.audit.connection() as db:
            membership.set_level(db, MEMBER, "full", github=True)
        location = self.start(MEMBER)
        self.assertEqual(self.get(location, MEMBER).status_code, 409)
        self.assertIsNone(self.access(MEMBER)["account_id"])

    def test_removal_blocks_in_flight_callbacks(self):
        def revoke_and_reply(*_):
            with self.audit.connection() as db:
                membership.set_level(db, GUEST, "guest")
            return {"id": 71, "login": "researcher"}
        self.github.identify.side_effect = revoke_and_reply
        self.assertEqual(self.get(self.start()).status_code, 403)
        self.assertIsNone(self.access()["account_id"])
        self.assertFalse(self.access()["wanted"])

    def test_admin_can_remove_and_regrant_without_reusing_oauth_state(self):
        location = self.start()
        path = f"/users/{GUEST}/github"
        revision = self.access()["revision"]
        self.assertEqual(self.post(path, GUEST, action="remove", revision=revision).status_code, 403)
        self.assertEqual(self.post(path, ADMIN, origin="null", action="remove", revision=revision).status_code, 403)
        self.assertEqual(self.post(path, action="remove", revision=revision).status_code, 303)
        self.assertFalse(self.access()["wanted"])
        self.assertEqual(self.post(path, action="grant", revision=revision).status_code, 409)
        self.assertEqual(self.post(path, action="grant", revision=self.access()["revision"]).status_code, 303)
        self.assertTrue(self.access()["wanted"])
        self.assertEqual(self.get(location).status_code, 403)
        self.github.identify.assert_not_called()
