"""In-memory fixtures only. No scheduler, network, wake client or disk writes."""
import io
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    from nrp_monitor import migration as m
finally:
    sys.path.pop(0)


class Migration(unittest.TestCase):
    def setUp(self):
        self.root = Path("/synthetic/state")
        self.files = {
            "config.json": dict(nrp_username="PRIVATE", nrp_user_annotation="PRIVATE"),
            "tasks/a/task.json": dict(name="a", status="WITH_COORDINATOR",
                                      origin=dict(link="t3-thread://v2/mac/PRIVATE"),
                                      stages=[dict(manifest="/mac/job.yaml")]),
            "tasks/b/task.json": dict(name="b", status="done",
                                      continuation=dict(state="closed", status="WAITING")),
        }
        self.args = SimpleNamespace(bin_dir=None, inventory=False, target_home="/server", peer=False)
        self.inv = dict(version="1", hashes={"cli.py": "abc"}, missing=[],
                        configured=["nrp_username", "nrp_user_annotation"])

    def run_report(self):
        def exists(p):
            return p in (self.root / "tasks", Path("/mac/job.yaml"), self.root / "heartbeat") or (
                p.is_relative_to(self.root) and str(p.relative_to(self.root)) in self.files)

        out = io.StringIO()
        with patch.object(Path, "home", return_value=Path("/mac")), \
                patch.object(m.state, "STATE", self.root), patch.object(m, "scheduler", return_value={}), \
                patch.object(m, "inventory", return_value=self.inv), patch.object(m.time, "time", return_value=100), \
                patch.object(Path, "exists", exists), patch.object(Path, "is_dir", return_value=True), \
                patch.object(Path, "iterdir", return_value=[self.root / "tasks" / n for n in "ab"]), \
                patch.object(Path, "glob", return_value=[]), patch.object(Path, "stat", return_value=SimpleNamespace(st_mtime=95)), \
                patch.object(Path, "read_text", lambda p: json.dumps(self.files[str(p.relative_to(self.root))])), \
                patch("sys.stdout", out), patch("sys.stderr", io.StringIO()):
            rc = m.command(self.args)
        self.assertNotIn("PRIVATE", out.getvalue())
        return rc, json.loads(out.getvalue() or "{}")

    def test_held_and_closed(self):
        rc, report = self.run_report()
        self.assertEqual(rc, 0)
        self.assertEqual(len(report["routes"]), 1)
        self.assertEqual(report["routes"][0]["environment"], "mac")
        self.assertEqual(report["paths"][0]["proposed"], "/server/job.yaml")
        self.assertIsNone(report["differences"])

    def test_terminal_outbox(self):
        self.files["tasks/b/task.json"].update(webhook_outbox=[{}], origin=dict(link="t3-thread://v2/mac/b"))
        rc, report = self.run_report()
        self.assertEqual((rc, report["queued"]), (1, 1))

    def test_missing_route(self):
        del self.files["tasks/a/task.json"]["origin"]
        self.assertEqual(self.run_report()[0], 1)

    def test_missing_config(self):
        self.inv["configured"] = []
        self.assertEqual(self.run_report()[0], 1)

    def test_missing_manifest(self):
        self.files["tasks/a/task.json"]["stages"][0]["manifest"] = "/gone"
        self.assertEqual(self.run_report()[0], 1)

    def test_unreadable_task(self):
        del self.files["tasks/a/task.json"]
        self.assertEqual(self.run_report()[0], 2)

    def test_same_version_different_modules(self):
        self.assertEqual(m.differences(self.inv, self.inv), [])
        other = dict(self.inv, hashes={"cli.py": "def", "extra.py": "ghi"})
        self.assertEqual(m.differences(self.inv, other), ["cli.py", "extra.py"])
