import base64
import hashlib
import importlib
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlencode, urlsplit


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "service-accounts" / "app"))
from keycloak_portal import AUDIENCE, CALLBACK_PATH, COOKIE, ISSUER, TokenServiceRequestHandler


CLIENT = "fixture-token-portal"
ORIGIN = "https://token.test"
CALLBACK = ORIGIN + CALLBACK_PATH
ENV = {
    "AUTH0_CLIENT_ID": "fixture-legacy-client",
    "AUTH0_CLIENT_SECRET": "fixture-legacy-secret",
    "PORTAL_KEYCLOAK_CLIENT_ID": CLIENT,
    "PORTAL_KEYCLOAK_CLIENT_SECRET": "fixture-portal-secret",
    "PORTAL_KEYCLOAK_CALLBACK": CALLBACK,
}


def app(env):
    with patch.dict(os.environ, env, clear=True):
        module = importlib.reload(importlib.import_module("token_service"))
    return module.app


def grant(**overrides):
    claims = {
        "exp": 2_000_000_000, "aud": ["account", AUDIENCE], "iss": ISSUER,
        "azp": CLIENT, "sub": "synthetic-person", "groups": ["/lab-web"],
        "email": "synthetic@example.org", "email_verified": True,
        **overrides,
    }
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return {"access_token": f"fixture.{payload}.signature", "token_type": "Bearer",
            "refresh_token": "never-return-this", "expires_in": 7200}


class KeycloakTokenPortalTest(unittest.TestCase):
    def setUp(self):
        self.client = app(ENV).test_client()

    def start(self):
        first = self.client.get("/generate_token/keycloak", base_url=ORIGIN)
        self.assertEqual(first.status_code, 302)
        self.assertIn(COOKIE, first.headers["Set-Cookie"])
        for attribute in ("Secure", "HttpOnly", "Path=/", "SameSite=Lax"):
            self.assertIn(attribute, first.headers["Set-Cookie"])
        query = parse_qs(urlsplit(first.location).query)
        self.assertTrue(first.location.startswith(ISSUER + "/protocol/openid-connect/auth?"))
        self.assertEqual(query["redirect_uri"], [CALLBACK])
        self.assertEqual(query["kc_idp_hint"], ["cilogon"])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        return {key: values[0] for key, values in query.items()}

    def callback(self, state):
        return self.client.get(CALLBACK_PATH + "?" + urlencode({"state": state, "code": "fixture-code"}), base_url=ORIGIN)

    @patch("werkzeug.serving.WSGIRequestHandler.log_request")
    def test_authorization_code_callback_is_excluded_from_application_access_log(self, log_request):
        handler = TokenServiceRequestHandler.__new__(TokenServiceRequestHandler)
        handler.path = CALLBACK_PATH + "?code=fixture-code&state=fixture-state"
        handler.log_request(200, 100)
        handler.path = "/generate_token/keycloak/call%62ack?code=fixture-code"
        handler.log_request(200, 100)
        log_request.assert_not_called()
        handler.path = "/healthz"
        handler.log_request(200, 100)
        log_request.assert_called_once_with(200, 100)

    @patch("keycloak_portal.requests.post")
    def test_keycloak_callback_preserves_token_wrapper(self, post):
        data = grant()
        post.return_value = Mock(status_code=200, json=Mock(return_value=data))
        query = self.start()
        reply = self.callback(query["state"])
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(reply.json, {"access_token": data["access_token"], "expires_at": "2033-05-18 03:33:20 UTC"})
        self.assertEqual(reply.headers["Cache-Control"], "no-store")
        self.assertEqual(reply.headers["Referrer-Policy"], "no-referrer")
        verifier = post.call_args.kwargs["data"]["code_verifier"]
        expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        self.assertEqual(query["code_challenge"], expected)
        self.assertEqual(post.call_args.args[0], ISSUER + "/protocol/openid-connect/token")
        self.assertFalse(post.call_args.kwargs["allow_redirects"])
        self.assertEqual(self.callback(query["state"]).status_code, 400)
        post.assert_called_once()

    @patch("keycloak_portal.requests.post")
    def test_keycloak_callback_verifies_state_before_exchange(self, post):
        self.start()
        self.assertEqual(self.callback("different").status_code, 400)
        post.assert_not_called()

    @patch("keycloak_portal.requests.post")
    def test_workstation_token_requires_lab_access_and_verified_mailbox(self, post):
        for claims, status in [
            ({"groups": ["/other"]}, 403), ({"email_verified": False}, 403), ({"email": None}, 403), ({"email": " "}, 403),
            ({"iss": "https://elsewhere.test"}, 502), ({"aud": "other-audience"}, 502),
        ]:
            with self.subTest(claims=claims):
                post.return_value = Mock(status_code=200, json=Mock(return_value=grant(**claims)))
                reply = self.callback(self.start()["state"])
                self.assertEqual(reply.status_code, status)
                self.assertNotIn("access_token", reply.json)

    @patch("token_service.requests.post")
    def test_legacy_route_still_uses_the_existing_grant_with_or_without_portal(self, post):
        # Legacy requests retain the caller's advertised expiry and accept the
        # issuer's token as-is until its consumers have been migrated.
        legacy_token = "fixture-legacy-token"
        post.return_value = Mock(status_code=200, json=Mock(return_value={"access_token": legacy_token}))
        legacy = {key: value for key, value in ENV.items() if key.startswith("AUTH0")}
        for config in (legacy, ENV):
            with self.subTest(portal=config is ENV):
                client = app(config).test_client()
                with patch("token_service._utcnow", return_value=datetime(2026, 1, 1, tzinfo=timezone.utc)):
                    default = client.get("/generate_token", base_url=ORIGIN)
                    seven_days = client.get("/generate_token?days=7", base_url=ORIGIN)
                    sixty_days = client.post("/generate_token", json={"days": 60}, base_url=ORIGIN)
                for response, date in (
                    (default, "2026-05-01"), (seven_days, "2026-01-08"), (sixty_days, "2026-03-02"),
                ):
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json, {"access_token": legacy_token, "expires_at": date + " 00:00:00 UTC"})
                    self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.assertEqual(post.call_args.kwargs["json"]["grant_type"], "client_credentials")
                self.assertNotIn("allow_redirects", post.call_args.kwargs)
                self.assertEqual(client.get("/generate_token/keycloak", base_url=ORIGIN).status_code,
                                 302 if config is ENV else 404)

    @patch("keycloak_portal.requests.post")
    def test_portal_reads_an_opt_in_secret_file(self, post):
        data = grant()
        post.return_value = Mock(status_code=200, json=Mock(return_value=data))
        config = {key: value for key, value in ENV.items() if key != "PORTAL_KEYCLOAK_CLIENT_SECRET"}
        with tempfile.TemporaryDirectory() as directory:
            secret_file = Path(directory) / "client-secret"
            config["PORTAL_KEYCLOAK_CLIENT_SECRET_FILE"] = str(secret_file)
            with self.assertRaisesRegex(ValueError, "Could not read.*secret file"):
                app(config)
            secret_file.write_text(" \n")
            with self.assertRaisesRegex(ValueError, "secret file is empty"):
                app(config)
            secret_file.write_text("fixture-file-secret\n")
            with self.assertRaisesRegex(ValueError, "one Keycloak"):
                app(dict(config, PORTAL_KEYCLOAK_CLIENT_SECRET="fixture-direct-secret"))
            self.client = app(config).test_client()
            response = self.callback(self.start()["state"])
            self.assertEqual(response.status_code, 200)
            self.assertEqual(post.call_args.kwargs["auth"], (CLIENT, "fixture-file-secret"))


if __name__ == "__main__":
    unittest.main()
