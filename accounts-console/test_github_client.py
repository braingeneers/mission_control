import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import requests
from joserfc import jwt
from joserfc.jwk import RSAKey

from github_client import GitHubError, GitHubLogin, GitHubOrg, validate_login


def response(status, data=None, headers=None):
    result = requests.Response()
    result.status_code = status
    result.headers.update(headers or {})
    result._content = json.dumps(data).encode()
    return result


class TransportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = RSAKey.generate_key(2048)

    def setUp(self):
        patcher = patch("github_client.requests.Session")
        self.addCleanup(patcher.stop)
        self.session = patcher.start().return_value
        self.request = self.session.__enter__.return_value.request
        self.login = GitHubLogin("oauth-id", "fixture-secret")
        self.org = GitHubOrg(100, 200, 300, self.key.as_pem(private=True))
        self.account = {"id": 101, "login": "Test-Member"}
        self.organization = {"id": 300, "login": "braingeneers"}
        self.installation = {
            "id": 200, "app_id": 100, "target_id": 300, "target_type": "Organization",
            "account": self.organization, "suspended_at": None,
            "permissions": {"members": "write", "metadata": "read"},
        }
        self.token = {
            "token": "fixture-installation-token", "permissions": {"members": "write"},
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=50)).isoformat(),
        }
        self.membership = {
            "state": "active", "role": "member", "direct_membership": True,
            "organization": self.organization, "user": self.account,
        }
        self.invitation = {"id": 600, "login": "Test-Member", "role": "direct_member"}
        self.exchange = {"scope": "", "token_type": "bearer", "access_token": "fixture-user-token"}

    def setup_token(self, *continuation):
        self.request.side_effect = [
            response(200, self.installation), response(201, self.token), *continuation,
        ]

    def test_username(self):
        for login in ("a", "Test-Member", "A" * 39):
            self.assertEqual(validate_login(login), login)
        for login in ("-a", "a-", "a--b", "a/b", "a?b", "a ", "é", "a" * 40, "", None):
            with self.subTest(login=login), self.assertRaises(ValueError):
                validate_login(login)

    def test_oauth_authorization_and_identity(self):
        redirect = "https://accounts.example/connect/github/callback"
        url = self.login.authorize_url("Test-Member", redirect, "state", "challenge")
        self.assertEqual(urlsplit(url).netloc, "github.com")
        self.assertEqual(parse_qs(urlsplit(url).query, keep_blank_values=True), {
            "client_id": ["oauth-id"], "login": ["Test-Member"], "redirect_uri": [redirect],
            "state": ["state"], "scope": [""], "code_challenge": ["challenge"],
            "code_challenge_method": ["S256"],
        })
        self.request.side_effect = [response(200, self.exchange), response(200, self.account)]
        self.assertEqual(self.login.identify("code", redirect, "verifier"), self.account)
        exchange, profile = self.request.call_args_list
        self.assertEqual(exchange.args, ("POST", "https://github.com/login/oauth/access_token"))
        self.assertEqual(exchange.kwargs["data"]["code_verifier"], "verifier")
        self.assertEqual(profile.args, ("GET", "https://api.github.com/user"))
        self.assertEqual(profile.kwargs["headers"]["Authorization"], "Bearer fixture-user-token")
        self.assertFalse(profile.kwargs["allow_redirects"])
        self.assertEqual(self.request.call_count, 2)

    def test_scoped_token_and_malformed_exchange_rejected(self):
        for change in ({"scope": "repo"}, {"scope": None}, {"token_type": "other"},
                       {"access_token": "invalid\r\nvalue"}, {"error": "denied"}):
            with self.subTest(change=change):
                self.request.reset_mock()
                self.request.side_effect = [response(200, self.exchange | change)]
                with self.assertRaises(GitHubError):
                    self.login.identify("code", "redirect", "verifier")
                self.assertEqual(self.request.call_count, 1)

    def test_scopes_on_profile_rejected(self):
        self.request.side_effect = [
            response(200, self.exchange),
            response(200, self.account, {"X-OAuth-Scopes": "repo"}),
        ]
        with self.assertRaises(GitHubError):
            self.login.identify("code", "redirect", "verifier")

    def test_error_does_not_include_payload_and_refuses_redirect(self):
        for status in (302, 403, 429):
            self.request.side_effect = [
                response(status, "fixture-secret", {"Location": "https://other.example", "Retry-After": "120"}),
            ]
            with self.subTest(status=status), self.assertRaises(GitHubError) as raised:
                self.login.identify("code", "redirect", "verifier")
            self.assertEqual(raised.exception.status, status)
            self.assertEqual(raised.exception.retry_after, 120)
            self.assertNotIn("fixture-secret", str(raised.exception))
            self.assertFalse(self.request.call_args.kwargs["allow_redirects"])
            self.assertEqual(self.request.call_args.kwargs["timeout"], (5, 15))
        self.request.side_effect = requests.Timeout("fixture-secret")
        with self.assertRaises(GitHubError) as raised:
            self.login.identify("code", "redirect", "verifier")
        self.assertIsNone(raised.exception.status)
        self.assertNotIn("fixture-secret", str(raised.exception))

    def test_installation_pins_jwt_and_token_cache(self):
        self.setup_token(response(200, self.account), response(200, self.account))
        self.assertEqual(self.org.user(101), self.account)
        self.assertEqual(self.org.user(101), self.account)
        installation, token, user, _ = self.request.call_args_list
        self.assertEqual(installation.args, ("GET", "https://api.github.com/app/installations/200"))
        assertion = installation.kwargs["headers"]["Authorization"].split(" ", 1)[1]
        claims = jwt.decode(assertion, self.key).claims
        self.assertEqual(claims["iss"], "100")
        self.assertEqual(claims["exp"] - claims["iat"], 600)
        self.assertEqual(token.kwargs["json"], {"permissions": {"members": "write"}})
        self.assertEqual(user.args, ("GET", "https://api.github.com/user/101"))
        self.assertEqual(user.kwargs["headers"]["Authorization"], "Bearer fixture-installation-token")

    def test_owner_proof_never_reuses_or_replaces_the_cached_write_token(self):
        read = self.token | {"token": "owner-proof", "permissions": {"members": "read", "metadata": "read"}}
        self.setup_token(response(200, self.account), response(200, self.installation), response(201, read),
                         response(200, self.membership | {"role": "admin"}), response(200, self.account))
        self.org.user(101)
        self.assertEqual(self.org.membership("Test-Member", read_only=True)["role"], "admin")
        self.org.user(101)
        _, _, before, installation, token, proof, after = self.request.call_args_list
        self.assertEqual(installation.args[0], "GET")
        self.assertEqual(token.args, ("POST", "https://api.github.com/app/installations/200/access_tokens"))
        self.assertEqual(token.kwargs["json"], {"permissions": {"members": "read"}})
        self.assertEqual(proof.args, ("GET", "https://api.github.com/orgs/braingeneers/memberships/Test-Member"))
        self.assertEqual(proof.kwargs["headers"]["Authorization"], "Bearer owner-proof")
        self.assertEqual(before.kwargs["headers"]["Authorization"], after.kwargs["headers"]["Authorization"])

    def test_read_only_lookup_fails_closed_on_excess_permissions_or_masked_membership(self):
        for permissions in ({"members": "write"}, {"members": "read", "contents": "read"}, None):
            self.request.reset_mock()
            self.request.side_effect = [
                response(200, self.installation), response(201, self.token | {"permissions": permissions}),
            ]
            with self.subTest(permissions=permissions), self.assertRaises(GitHubError):
                self.org.membership("Test-Member", read_only=True)
            self.assertEqual(self.request.call_count, 2)
        self.request.reset_mock()
        self.request.side_effect = [
            response(200, self.installation), response(201, self.token | {"permissions": {"members": "read"}}),
            response(404),
        ]
        with self.assertRaises(GitHubError):
            self.org.membership("Test-Member", read_only=True)
        self.assertEqual(self.request.call_count, 3)

    def test_read_only_owner_roster_checks_the_scoped_token_once_across_pages(self):
        self.request.side_effect = [
            response(200, self.installation), response(201, self.token | {"permissions": {"members": "read"}}),
            response(200, [self.account], {"Link": '<https://example.net/next>; rel="next"'}), response(200, []),
        ]
        self.assertEqual(self.org.members(role="admin", read_only=True), [self.account])
        self.assertEqual(self.request.call_args_list[1].kwargs["json"], {"permissions": {"members": "read"}})
        self.assertEqual([c.args[0] for c in self.request.call_args_list], ["GET", "POST", "GET", "GET"])

    def test_installation_bad_id_permission_or_suspension_rejected(self):
        for change in ({"id": 201}, {"app_id": 101}, {"target_id": 301},
                       {"target_type": "User"}, {"suspended_at": "time"},
                       {"account": {"id": 301, "login": "braingeneers"}},
                       {"account": {"id": 300, "login": "somebody-else"}},
                       {"permissions": {"members": "read"}},
                       {"permissions": {"members": "write", "contents": "read"}}):
            with self.subTest(change=change):
                self.request.reset_mock()
                self.request.side_effect = [response(200, self.installation | change)]
                with self.assertRaises(GitHubError):
                    self.org.invite(101)
                self.assertEqual(self.request.call_count, 1)

    def test_token_permissions_or_expiry_rejected(self):
        for change in ({"permissions": {"members": "read"}}, {"expires_at": "2020-01-01T00:00:00Z"},
                       {"permissions": {"members": "write", "contents": "read"}}):
            with self.subTest(change=change):
                self.request.reset_mock()
                self.request.side_effect = [
                    response(200, self.installation), response(201, self.token | change),
                ]
                with self.assertRaises(GitHubError):
                    self.org.invite(101)
                self.assertEqual(self.request.call_count, 2)

    def test_user_id_mismatch(self):
        self.setup_token(response(200, self.account | {"id": 102}))
        with self.assertRaises(GitHubError):
            self.org.user(101)

    def test_membership_preserves_protected_fields(self):
        self.setup_token(response(200, self.membership | {
            "role": "admin", "enterprise_teams_providing_indirect_membership": ["team"],
        }))
        self.assertEqual(self.org.membership("test-member"), {
            "state": "active", "role": "admin", "direct_membership": True,
            "enterprise_teams_providing_indirect_membership": ["team"], "user": self.account,
        })

    def test_membership_requires_matching_identity_and_org_and_typed_fields(self):
        cases = (
            {"user": {"id": 101, "login": "other"}}, {"organization": {"id": 301, "login": "braingeneers"}},
            {"direct_membership": None}, {"state": "other"}, {"role": "owner"},
        )
        self.setup_token(*(response(200, self.membership | change) for change in cases))
        for change in cases:
            with self.subTest(change=change), self.assertRaises(GitHubError):
                self.org.membership("test-member")

    def test_membership_404_requires_private_read_and_org_identity(self):
        self.setup_token(
            response(404), response(200, self.organization), response(200, []),
            response(404), response(200, self.organization), response(404),
            response(404), response(200, self.organization | {"id": 301}),
        )
        self.assertIsNone(self.org.membership("test-member"))
        with self.assertRaises(GitHubError):
            self.org.membership("test-member")
        with self.assertRaises(GitHubError):
            self.org.membership("test-member")

    def test_installation_404_is_not_membership_absence(self):
        self.request.side_effect = [response(404)]
        with self.assertRaises(GitHubError):
            self.org.membership("test-member")
        self.assertEqual(self.request.call_count, 1)

    def test_members_pagination_uses_fixed_path_and_role(self):
        owner = {"id": 102, "login": "Second-Owner"}
        self.setup_token(
            response(200, [self.account], {"Link": '<https://example.net/evil>; rel="next"'}),
            response(200, [owner]),
            response(200, [owner], {"Link": '<https://example.net/evil>; rel="next"'}),
            response(200, [self.account]),
        )
        self.assertEqual(self.org.members(), [self.account, owner])
        self.assertEqual(self.org.members(role="admin"), [owner, self.account])
        for call, (role, page) in zip(self.request.call_args_list[2:], (
            ("all", 1), ("all", 2), ("admin", 1), ("admin", 2),
        )):
            self.assertEqual(call.args, ("GET", "https://api.github.com/orgs/braingeneers/members"))
            self.assertEqual(call.kwargs["params"], {"role": role, "page": page, "per_page": 100})
            self.assertEqual(call.kwargs["headers"]["Authorization"], "Bearer fixture-installation-token")

    def test_members_rejects_duplicate_malformed_and_failed_pages(self):
        self.setup_token(
            response(200, [self.account], {"Link": '<https://example.net/next>; rel="next"'}),
            response(200, [self.account]),
            response(200, [{"id": True, "login": "test"}]),
            response(200, [self.account], {"Link": '<https://example.net/next>; rel="next"'}),
            response(403),
        )
        for _ in range(3):
            with self.assertRaises(GitHubError):
                self.org.members()

    def test_invitation_pagination_uses_fixed_path(self):
        email_invite = {"id": 601, "login": None, "role": "admin"}
        self.setup_token(
            response(200, [self.invitation], {"Link": '<https://example.net/evil>; rel="next"'}),
            response(200, [email_invite]),
        )
        self.assertEqual(self.org.invitations(), [self.invitation, email_invite])
        self.assertEqual(self.request.call_args.args, ("GET", "https://api.github.com/orgs/braingeneers/invitations"))
        self.assertEqual(self.request.call_args.kwargs["params"], {"page": 2, "per_page": 100})

    def test_invitation_and_removal_endpoints(self):
        self.setup_token(response(201, self.invitation), response(204), response(204))
        self.assertEqual(self.org.invite(101), 600)
        self.org.cancel(600)
        self.org.remove("Test-Member")
        invite, cancel, remove = self.request.call_args_list[2:]
        self.assertEqual(invite.args, ("POST", "https://api.github.com/orgs/braingeneers/invitations"))
        self.assertEqual(invite.kwargs["json"], {"invitee_id": 101, "role": "direct_member"})
        self.assertEqual(cancel.args, ("DELETE", "https://api.github.com/orgs/braingeneers/invitations/600"))
        self.assertEqual(remove.args, ("DELETE", "https://api.github.com/orgs/braingeneers/memberships/Test-Member"))
        self.assertFalse(remove.kwargs["allow_redirects"])

    def test_mutation_failure_is_not_replayed(self):
        self.setup_token(response(401))
        with self.assertRaises(GitHubError):
            self.org.invite(101)
        self.assertEqual(self.request.call_count, 3)
        self.setup_token(response(200, self.account))
        self.assertEqual(self.org.user(101), self.account)
        self.assertEqual(self.request.call_count, 6)


if __name__ == "__main__":
    unittest.main()
