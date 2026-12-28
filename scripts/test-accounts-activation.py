#!/usr/bin/env python3
"""Exercise the GI handoff using simulated Compose, HTTPS and disposable SQLite."""
import importlib.util
from contextlib import closing
from io import StringIO
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location("activate", Path(__file__).with_name("activate-accounts-github.py"))
activate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(activate)


class ActivationTests(unittest.TestCase):
    def setUp(self):
        quiet = patch("sys.stdout", new_callable=StringIO)
        self.addCleanup(quiet.stop)
        quiet.start()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.database = self.home / "source.sqlite"
        self.db = sqlite3.connect(self.database)
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE membership_events(outcome TEXT)")
        self.db.execute("INSERT INTO membership_events VALUES('Applied')")
        self.db.commit()
        self.files = [str(activate.ROOT / name) for name in (
            "docker-compose.yaml", "docker-compose.keycloak-browser.yaml", "docker-compose.keycloak-token-portal.yaml")]
        self.worker = ""
        self.image = "running"
        self.actions = []
        for obj, name, value in ((activate, "output", self.output), (subprocess, "run", self.run_command),
                                 (Path, "home", lambda: self.home), (activate.time, "sleep", lambda delay: None)):
            replacement = patch.object(obj, name, value)
            self.addCleanup(replacement.stop)
            replacement.start()
        https = patch.object(activate, "HTTPSConnection")
        self.addCleanup(https.stop)
        self.response = https.start().return_value.getresponse.return_value
        self.response.status = 401
        self.headers = {"Referrer-Policy": "no-referrer"}
        self.response.getheader.side_effect = self.headers.get

    def output(self, *args):
        if "{{json .Config.Labels}}" in args:
            return json.dumps({"com.docker.compose.project": "fixture",
                               "com.docker.compose.project.config_files": ",".join(self.files)})
        if "config" in args:
            return json.dumps({"services": {args[-1]: {"image": "pin"}}})
        if "ps" in args:
            return self.worker if args[-1] == activate.WORKER else "fixture"
        if "inspect" in args:
            return self.image if args[1] == "image" else "running"
        self.fail(args)

    def run_command(self, command, **kwargs):
        self.assertTrue(kwargs["check"])
        self.actions.append(command)
        if "exec" in command:
            self.assertEqual(command[-4:], [activate.CONSOLE, "python", "-c", activate.SNAPSHOT])
            kwargs["stdout"].write(self.database.read_bytes())
            kwargs["stdout"].flush()

    def updates(self):
        return [command for command in self.actions if "up" in command]

    def test_first_activation_preserves_edge_layers_and_takes_verified_backup(self):
        activate.main()
        self.assertEqual([action[-1] for action in self.updates()],
                         [activate.GATEWAY, activate.EDGE, activate.CONSOLE, activate.WORKER])
        edge = self.updates()[1]
        self.assertEqual([edge[i + 1] for i, arg in enumerate(edge) if arg == "-f"], self.files)
        for command in self.updates():
            self.assertIn("--no-deps", command)
            self.assertIn("--wait", command)
            self.assertEqual(command[command.index("--pull") + 1], "never")
        self.assertEqual(self.actions[2][-5:], [activate.WORKER, "python", "-m", "github_worker", "--check"])
        self.assertNotIn("--pull", self.actions[2])
        backup, = self.home.rglob("before-github-*.sqlite")
        self.assertEqual(backup.stat().st_mode & 0o077, 0)
        with closing(sqlite3.connect(backup)) as copy:
            self.assertEqual(copy.execute("SELECT outcome FROM membership_events").fetchall(), [("Applied",)])

    def test_redirect_or_stale_edge_blocks_activation_after_proxy_update(self):
        for status, headers in ((302, {"Location": "/login"}), (401, {"Location": "/login"}),
                                (401, {"Referrer-Policy": "strict-origin"})):
            self.actions.clear()
            self.response.status = status
            self.response.getheader.side_effect = (self.headers | headers).get
            with self.assertRaisesRegex(SystemExit, "callback"):
                activate.main()
            self.assertEqual([action[-1] for action in self.updates()], [activate.GATEWAY, activate.EDGE])

    def test_existing_worker_or_proxy_image_change_stops_before_pull(self):
        self.worker = "running"
        with self.assertRaisesRegex(SystemExit, "worker"):
            activate.main()
        self.worker, self.image = "", "different"
        with self.assertRaisesRegex(SystemExit, "image"):
            activate.main()
        self.assertEqual(self.actions, [])

    def test_failed_provider_preflight_leaves_all_services_running_unchanged(self):
        def check(command, **kwargs):
            self.run_command(command, **kwargs)
            if "--check" in command:
                raise subprocess.CalledProcessError(1, command)

        with patch.object(subprocess, "run", check), self.assertRaises(subprocess.CalledProcessError):
            activate.main()
        self.assertEqual(self.updates(), [])

    def test_unfinished_accounts_change_stops_activation(self):
        self.db.execute("UPDATE membership_events SET outcome='Unknown'")
        self.db.commit()
        with self.assertRaisesRegex(SystemExit, "unfinished"):
            activate.main()
        self.assertEqual(self.updates(), [])

    def test_existing_github_state_blocks_first_activation(self):
        self.db.execute("CREATE TABLE github_access(subject TEXT)")
        self.db.execute("INSERT INTO github_access VALUES('fixture')")
        self.db.commit()
        with self.assertRaisesRegex(SystemExit, "state already exists"):
            activate.main()
        self.assertEqual(self.updates(), [])


if __name__ == "__main__":
    unittest.main()
