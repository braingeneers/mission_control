"""Exercise the files materialized by secret-fetcher without any live credentials."""
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from joserfc.jwk import RSAKey

from github_web import configured_login
from github_worker import configured_org, main


class SetupTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name) / "accounts-github"
        self.directory.mkdir()
        self.client = self.directory / "oauth-client-id"
        self.secret = self.directory / "oauth-client-secret"
        self.key = self.directory / "private-key.pem"
        self.login = {"ACCOUNTS_GITHUB_CLIENT_ID_FILE": str(self.client),
                      "ACCOUNTS_GITHUB_CLIENT_SECRET_FILE": str(self.secret)}
        self.worker = {"ACCOUNTS_GITHUB_APP_ID": "6370276", "ACCOUNTS_GITHUB_INSTALLATION_ID": "196750759",
                       "ACCOUNTS_GITHUB_KEY_FILE": str(self.key)}
        clean = patch.dict(os.environ, {}, clear=True)
        self.addCleanup(clean.stop)
        clean.start()

    def test_base_configuration_ignores_available_files(self):
        self.client.write_text("client")
        self.secret.write_text("secret")
        self.assertIsNone(configured_login())

    def test_web_reads_only_oauth_files_and_handles_final_newlines(self):
        os.environ.update(self.login)
        self.client.write_bytes(b"fixture-client\r\n")
        self.secret.write_bytes(b"fixture-secret\n")
        login = configured_login()
        self.assertEqual(login.client_id, "fixture-client")
        self.assertEqual(login._client_secret, "fixture-secret")
        self.assertFalse(self.key.exists())

    def test_missing_partial_or_invalid_login_settings_fail_closed(self):
        os.environ["ACCOUNTS_GITHUB_CLIENT_ID_FILE"] = str(self.client)
        with self.assertRaisesRegex(ValueError, "incomplete"):
            configured_login()
        os.environ.update(self.login)
        self.client.write_text("client")
        with self.assertRaises(FileNotFoundError):
            configured_login()
        for bad in (b"", b"\n", b" ", b"one\ntwo", b"token\x00", b"\xff", b"a" * 513):
            self.secret.write_bytes(bad)
            with self.assertRaisesRegex(ValueError, "single nonempty line"):
                configured_login()

    def test_worker_uses_public_ids_and_private_pem_without_login_files(self):
        os.environ.update(self.worker)
        self.key.write_bytes(RSAKey.generate_key(2048).as_pem(private=True))
        org = configured_org()
        self.assertEqual((org.app_id, org.installation_id, org.organization_id), (6370276, 196750759, 44212691))
        self.assertFalse(self.secret.exists())
        for bad in ("not-a-number", "0", "-1"):
            os.environ["ACCOUNTS_GITHUB_INSTALLATION_ID"] = bad
            with self.assertRaises(ValueError):
                configured_org()

    def test_worker_missing_private_key_fails_before_network(self):
        os.environ.update(self.worker)
        with self.assertRaises(FileNotFoundError):
            configured_org()

    def test_check_requires_no_console_session_and_never_changes_membership(self):
        with patch.object(sys, "argv", ["github_worker", "--check"]), \
                patch("github_worker.configured_org") as provider, \
                patch("github_worker.configured_audit") as audit:
            main()
            self.assertEqual([call[0] for call in provider.return_value.method_calls], ["invitations", "members"])
            provider.return_value.members.assert_called_once_with(role="admin", read_only=True)
            audit.assert_not_called()
