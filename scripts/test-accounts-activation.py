#!/usr/bin/env python3
"""Exercise first activation and routine restarts with simulated Compose and HTTPS."""
import importlib.util
from io import StringIO
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location("restart", Path(__file__).with_name("restart-accounts.py"))
restart = importlib.util.module_from_spec(spec)
spec.loader.exec_module(restart)


class RestartTests(unittest.TestCase):
    def setUp(self):
        self.files = [str(restart.ROOT / name) for name in (
            "docker-compose.yaml", "docker-compose.keycloak-browser.yaml", "docker-compose.keycloak-token-portal.yaml")]
        self.console_files = [str(restart.BASE)]
        self.worker_files = self.console_files + [str(restart.GITHUB)]
        self.container = "old-console"
        self.mounts = {"/state": "fixture_accounts-console-state"}
        self.worker = ""
        self.image = "running"
        self.actions = []
        self.fail_on = None
        for obj, name, value in ((restart, "output", self.output), (subprocess, "run", self.run_command),
                                 (restart.os, "execvp", self.follow_logs),
                                 (restart.time, "sleep", lambda delay: None)):
            replacement = patch.object(obj, name, value)
            self.addCleanup(replacement.stop)
            replacement.start()
        quiet = patch("sys.stdout", new_callable=StringIO)
        self.addCleanup(quiet.stop)
        self.stdout = quiet.start()
        https = patch.object(restart, "HTTPSConnection")
        self.addCleanup(https.stop)
        self.response = https.start().return_value.getresponse.return_value
        self.response.status = 401
        self.headers = {"Referrer-Policy": "no-referrer"}
        self.response.getheader.side_effect = self.headers.get

    def output(self, *args):
        if "{{json .Config.Labels}}" in args:
            files = {restart.EDGE: self.files, self.container: self.console_files, self.worker: self.worker_files}
            return json.dumps({"com.docker.compose.project": "fixture",
                               "com.docker.compose.project.config_files": ",".join(files[args[-1]])})
        if "{{json .Mounts}}" in args:
            return json.dumps([{"Destination": k, "Name": v} for k, v in self.mounts.items()])
        if "{{.State.Running}}" in args:
            self.assertEqual(args[-1], self.worker)
            return "true" if self.worker == "active" else "false"
        if "config" in args:
            return json.dumps({"services": {args[-1]: {"image": "pin"}}})
        if "ps" in args:
            return {restart.CONSOLE: self.container, restart.WORKER: self.worker}.get(args[-1], "fixture")
        if "inspect" in args:
            return self.image if args[1] == "image" else "running"
        self.fail(args)

    def run_command(self, command, **kwargs):
        self.assertTrue(kwargs["check"])
        self.actions.append(command)
        if command[-1] == self.fail_on:
            raise subprocess.CalledProcessError(1, command)

    def follow_logs(self, program, args):
        self.assertEqual(program, "docker")
        with Path(restart.__file__).open("r+") as lock:
            restart.fcntl.flock(lock, restart.fcntl.LOCK_EX | restart.fcntl.LOCK_NB)
        self.actions.append(tuple(args))

    def updates(self):
        return [command for command in self.actions if "up" in command]

    def test_first_activation_preserves_edge_layers_and_migrates_after_stop(self):
        restart.main(follow=True)
        self.assertEqual([action[-1] for action in self.updates()],
                         [restart.GATEWAY, restart.EDGE, restart.CONSOLE, restart.WORKER])
        edge = self.updates()[1]
        self.assertEqual([edge[i + 1] for i, arg in enumerate(edge) if arg == "-f"], self.files)
        for command in self.updates():
            self.assertIn("--no-deps", command)
            self.assertIn("--wait", command)
            self.assertEqual(command[command.index("--pull") + 1], "never")
        pull, check, provider, gateway, edge, stop, migrate, console, worker, logs = self.actions
        self.assertEqual(pull[-2:], ("pull", restart.CONSOLE))
        self.assertEqual(provider[-5:], (restart.WORKER, "python", "-m", "github_worker", "--check"))
        self.assertNotIn("--pull", provider)
        self.assertEqual(stop, ("docker", "stop", "--time", "35", self.container))
        for command, action in ((check, "check"), (migrate, "migrate")):
            self.assertEqual(command[-3:], ("-m", "accounts_storage", action))
            self.assertIn("fixture_accounts-console-state:/legacy:ro", command)
        self.assertIn("0:0", migrate)
        self.assertEqual(logs[-3:], ("-f", restart.CONSOLE, restart.WORKER))

    def test_redirect_or_stale_edge_blocks_activation_before_migration(self):
        for status, headers in ((302, {"Location": "/login"}), (401, {"Location": "/login"}),
                                (401, {"Referrer-Policy": "strict-origin"})):
            self.actions.clear()
            self.response.status = status
            self.response.getheader.side_effect = (self.headers | headers).get
            with self.assertRaisesRegex(SystemExit, "callback"):
                restart.main()
            self.assertEqual([action[-1] for action in self.updates()], [restart.GATEWAY, restart.EDGE])
            self.assertFalse(any("stop" in action for action in self.actions))

    def test_existing_worker_or_proxy_image_change_stops_before_pull(self):
        self.worker = "stopped"
        with self.assertRaisesRegex(SystemExit, "worker"):
            restart.main()
        self.worker, self.image = "", "different"
        with self.assertRaisesRegex(SystemExit, "image"):
            restart.main()
        self.assertEqual(self.actions, [])

    def test_failed_database_or_provider_preflight_leaves_all_services_running(self):
        for self.fail_on in ("--check", "check"):
            with self.assertRaises(subprocess.CalledProcessError):
                restart.main()
            self.assertFalse(self.updates())
            self.assertFalse(any("stop" in action for action in self.actions))

    def test_failed_import_restarts_untouched_source_without_enabling_a_worker(self):
        self.fail_on = "migrate"
        with self.assertRaises(subprocess.CalledProcessError):
            restart.main()
        self.assertEqual(self.actions[-1], ("docker", "start", self.container))
        self.assertEqual([action[-1] for action in self.updates()], [restart.GATEWAY, restart.EDGE])

    def test_missing_console_unexpected_mount_or_overlay_aborts_before_pull(self):
        self.container = ""
        with self.assertRaisesRegex(SystemExit, "one running"):
            restart.main()
        self.container = "console"
        self.mounts["/state"] = "other"
        with self.assertRaisesRegex(SystemExit, "legacy"):
            restart.main()
        self.mounts = {}
        with self.assertRaisesRegex(SystemExit, "volume"):
            restart.main()
        self.console_files.append("/other/project.yaml")
        with self.assertRaisesRegex(SystemExit, "checkout"):
            restart.main()
        self.assertFalse(self.actions)

    def test_routine_github_update_preserves_both_services_without_touching_proxies(self):
        self.mounts = {"/local": "fixture_local"}
        self.console_files = self.worker_files
        self.worker = "active"
        restart.main(follow=True)
        pull, up, logs = self.actions
        self.assertIn("pull", pull)
        self.assertIn("up", up)
        self.assertIn("--no-deps", up)
        self.assertIn("--wait", up)
        self.assertIn("logs", logs)
        for command in (pull, up, logs):
            self.assertIn(str(restart.GITHUB), command)
        for command in (up, logs):
            self.assertEqual(command[-2:], (restart.CONSOLE, restart.WORKER))
        self.assertFalse(self.response.getheader.called)

    def test_base_only_and_paused_configs_do_not_start_a_worker(self):
        self.mounts = {"/local": "fixture_local"}
        for enabled in (False, True):
            for self.worker in ("", "stopped"):
                self.console_files = self.worker_files if enabled else [str(restart.BASE)]
                self.actions.clear()
                restart.main()
                pull, up = self.actions
                for command in (pull, up):
                    self.assertEqual(command[-1], restart.CONSOLE)
                    self.assertNotIn(restart.WORKER, command)
                    self.assertEqual(str(restart.GITHUB) in command, enabled)

    def test_orphan_running_worker_aborts_before_pull(self):
        self.mounts = {"/local": "fixture_local"}
        self.worker = "active"
        with self.assertRaisesRegex(SystemExit, "different Compose"):
            restart.main()
        self.assertFalse(self.actions)

    def test_explicit_fresh_activation_checks_the_live_database_without_legacy_mount(self):
        self.mounts = {"/local": "fixture_local"}
        restart.main(activate_github=True)
        self.assertEqual(self.actions[1][-1], "check")
        self.assertNotIn("-v", self.actions[1])
        self.assertFalse(any("migrate" in action for action in self.actions))
        self.assertEqual(self.updates()[-1][-1], restart.WORKER)

    def test_concurrent_first_restart_cannot_resume_the_old_writer(self):
        with patch.object(restart.fcntl, "flock", side_effect=BlockingIOError):
            with self.assertRaisesRegex(SystemExit, "in progress"):
                restart.main()
        self.assertFalse(self.actions)


if __name__ == "__main__":
    unittest.main()
