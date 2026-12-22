import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from joserfc.jwk import RSAKey

from app import configured_keycloak, group_settings, share_worker_settings
from github_setup import install, provision, receive
from github_web import configured_login
from github_worker import configured_org
from test_app import LAB, APPROVER


class SetupTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.oauth = dict(client_id="test-app", client_secret="fake-secret")

    def test_installing_login_is_idempotent_and_requires_explicit_rotation(self):
        for _ in range(2):
            install(self.directory, "login", self.oauth)
        path = self.directory / "login.json"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(path.read_text()), self.oauth)
        changed = dict(self.oauth, client_secret="rotated")
        with self.assertRaises(ValueError):
            install(self.directory, "login", changed)
        self.assertEqual(json.loads(path.read_text()), self.oauth)
        install(self.directory, "login", changed, replace=True)
        with patch.dict(os.environ, {"ACCOUNTS_GITHUB_LOGIN_FILE": str(path)}):
            self.assertEqual(configured_login().client_id, self.oauth["client_id"])
        self.assertEqual(json.loads(path.read_text()), changed)
        self.assertEqual(list(self.directory.iterdir()), [path])

    def test_malformed_input_produces_no_credential_output(self):
        with patch("sys.stdin") as stream, patch("sys.stdout", new_callable=io.StringIO) as output:
            stream.buffer.read.return_value = b'{"client_secret": "synthetic-private-data"'
            with self.assertRaises(SystemExit) as error:
                receive("login", False)
        self.assertNotIn("synthetic-private-data", str(error.exception))
        self.assertEqual(output.getvalue(), "")

    def test_members_key_and_ids_can_be_loaded_without_login_secret(self):
        key = RSAKey.generate_key(2048).as_pem(private=True).decode()
        settings = dict(app_id=100, installation_id=200, private_key=key)
        install(self.directory, "members", settings)
        path = self.directory / "app.json"
        pem = self.directory / "private-key.pem"
        self.assertEqual(json.loads(path.read_text()), dict(app_id=100, installation_id=200))
        self.assertEqual(0o600, pem.stat().st_mode & 0o777)
        self.assertEqual({path, pem}, set(self.directory.iterdir()))
        with patch.dict(os.environ, {"ACCOUNTS_GITHUB_APP_FILE": str(path), "ACCOUNTS_GITHUB_KEY_FILE": str(pem)}):
            org = configured_org()
        self.assertEqual((org.app_id, org.installation_id, org.organization_id), (100, 200, 44212691))
        with self.assertRaises(ValueError):
            install(self.directory, "members", dict(settings, installation_id="not-numeric"))
        self.assertEqual(pem.read_text(), key)

    def test_keycloak_worker_receives_only_its_client_and_group_settings(self):
        secret = self.directory / "client-secret"
        groups = self.directory / "groups.json"
        old = self.directory / "old-secret"
        old.write_text("synthetic-client")
        with patch.dict(os.environ, {
                "ACCOUNTS_KEYCLOAK_ISSUER": "https://example.test/realms/braingeneers-web",
                "ACCOUNTS_ADMIN_SECRET_FILE": str(old), "ACCOUNTS_ADMIN_CLIENT_ID": "test",
                "ACCOUNTS_GROUPS_FILE": str(groups)}):
            client = configured_keycloak()
            share_worker_settings(self.directory, client, LAB, APPROVER)
            self.assertEqual(group_settings(), (LAB, APPROVER, {}))
            self.assertEqual(secret.stat().st_mode & 0o777, 0o600)
            self.assertEqual(groups.stat().st_mode & 0o777, 0o600)
            self.assertEqual(set(self.directory.iterdir()), {groups, old, secret})
            os.environ["ACCOUNTS_ADMIN_SECRET_FILE"] = str(secret)
            self.assertEqual(configured_keycloak().client_secret, "synthetic-client")

    def test_provision_uses_stdin_and_private_single_volume_only(self):
        with patch("github_setup.subprocess.run") as run, patch("sys.stdout", new_callable=io.StringIO) as output:
            provision("fixture", "login", self.oauth, replace=False)
        command = run.call_args.args[0]
        self.assertNotIn(self.oauth["client_secret"], repr(command) + output.getvalue())
        self.assertEqual(json.loads(run.call_args.kwargs["input"]), self.oauth)
        self.assertEqual(command[:4], ["docker", "--host", "ssh://braingeneers", "run"])
        self.assertEqual(command[command.index("--network") + 1], "none")
        self.assertEqual(command[command.index("--volume") + 1], "braingeneers-accounts-github-login:/run/github-login")
        self.assertNotIn("members", repr(command))
        self.assertNotIn("--replace", command)
