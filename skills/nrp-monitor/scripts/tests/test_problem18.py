#!/usr/bin/env python3
"""Problem 18 (hschweig-s23-23e-analysis-v3, stage analysis-s43, 2026-12-10 17:58): "Job succeeded but s3://.../s43/_SUCCESS does not exist"
although the marker had been written at 17:51:53. Cause: s3_prepass HEADs the markers/gates once at the START of a pass (the collect stage's
gate named s43/_SUCCESS: 404 then) and kept that "missing" for the whole pass; the pass ran 12 minutes, the stage's own check at 17:58
read the cached 404. Fix under test: a cached "missing" is trusted for S3_NEG_TTL_S only, an outputs failure needs fresh exact HEADs that
bypass the cache (3 retries, 20 s apart), only a definite 404 counts, any other answer is an infra retry, and the failure names the
endpoint, bucket/key and HEAD result. Also the per-pass timing line. Offline."""
from monitor_imports import machinery
import os
import sys
import tempfile
import time
import unittest
import pytest  # noqa: F401
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

HERE_T = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE_T))
import test_tasks as tt
from test_escalation_costs import monitor  # noqa: F401,E402  (fixture)

_TMP = tempfile.mkdtemp(prefix="wds3_p18_")
os.environ["NRP_MONITOR_STATE"] = _TMP
WD = machinery.SourceFileLoader("wd_p18_under_test", tt.SCRIPT).load_module()
U = "s3://braingeneersdev/hschweig/revision_csc/s23/23e_seeds/analysis/s43/_SUCCESS"
E404 = "An error occurred (404) when calling the HeadObject operation: Not Found"
E503 = "An error occurred (503) when calling the HeadObject operation (reached max retries: 2): Service Unavailable"


def cp(rc, out="", err=""):
    return SimpleNamespace(returncode=rc, stdout=out, stderr=err)


EXISTS, MISSING, BUSY = cp(0, '{"ETag": "\\"x\\""}'), cp(254, "", E404), cp(254, "", E503)


class Aws:
    """subprocess.run stand-in: answers each head-object from a script, records the calls."""

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def __call__(self, cmd, *a, **k):
        self.calls.append(cmd)
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


class Cause(unittest.TestCase):
    """The pass cache must not turn an early 404 into a late failure."""

    def tearDown(self):
        WD.S3_PASS = WD.S3_PASS_AT = None

    def test_an_old_cached_missing_is_asked_again_and_finds_the_marker(self):
        WD.S3_PASS, WD.S3_PASS_AT = {U: False}, {U: time.time() - 400}          # the prepass saw it missing 6.5 min ago
        aws = Aws(EXISTS)
        with patch.object(WD.subprocess, "run", aws):
            self.assertIs(WD.s3_exists(U, {}), True)
        self.assertEqual(len(aws.calls), 1)

    def test_a_fresh_cached_missing_is_still_trusted_without_calling_aws(self):
        WD.S3_PASS, WD.S3_PASS_AT = {U: False}, {U: time.time() - 5}
        with patch.object(WD.subprocess, "run") as run:
            self.assertIs(WD.s3_exists(U, {}), False)
            run.assert_not_called()

    def test_a_cached_missing_without_a_timestamp_is_not_trusted(self):
        WD.S3_PASS, WD.S3_PASS_AT = {U: False}, {}
        with patch.object(WD.subprocess, "run", Aws(EXISTS)) as run:
            self.assertIs(WD.s3_exists(U, {}), True)
        self.assertEqual(len(run.calls), 1)

    def test_a_cached_exists_is_kept_for_the_whole_pass(self):
        WD.S3_PASS, WD.S3_PASS_AT = {U: True}, {U: time.time() - 4000}
        with patch.object(WD.subprocess, "run") as run:
            self.assertIs(WD.s3_exists(U, {}), True)
            run.assert_not_called()

    def test_a_gate_only_waits_so_it_accepts_an_old_cached_missing(self):
        WD.S3_PASS, WD.S3_PASS_AT = {U: False}, {U: time.time() - 400}
        with patch.object(WD.subprocess, "run") as run:
            self.assertIs(WD.s3_exists(U, {}, wait_only=True), False)
            run.assert_not_called()

    def test_prepass_stamps_every_answer_it_keeps(self):
        with patch.dict(os.environ, {"NRP_MONITOR_S3_INCLUSTER": "auto"}), patch.object(WD, "fetch_jobs", return_value={}), \
                patch.object(WD, "task_names", return_value=["t"]), \
                patch.object(WD, "task_load", return_value={"name": "t", "status": "running", "namespace": "ns", "stages": [
                    {"id": "g", "state": "pending", "job": "j", "done_s3": [], "after": [], "after_s3": [U]}]}), \
                patch.object(WD.subprocess, "run", Aws(MISSING)):
            WD.s3_prepass(SimpleNamespace(dry_run=False))
            self.assertEqual(WD.S3_PASS, {U: False})
            self.assertLess(abs(WD.S3_PASS_AT[U] - time.time()), 5)

    def test_many_markers_are_checked_in_parallel_and_keep_their_own_answers(self):
        uris = ["s3://b/k%d" % i for i in range(6)]
        seen = {}

        def fake(u, c):
            seen[u] = True
            return {"s3://b/k0": True, "s3://b/k1": False}.get(u)
        with patch.object(WD, "s3_exists", side_effect=fake), patch.object(WD, "s3_incluster_on", return_value=False):
            got = WD.s3_check_many(uris + uris[:2], {})
        self.assertEqual(got, {"s3://b/k0": True, "s3://b/k1": False, **{u: None for u in uris[2:]}})
        self.assertEqual(sorted(seen), sorted(uris))


class Recheck(unittest.TestCase):
    """The exact-HEAD check that stands between a succeeded Job and an outputs failure."""

    def setUp(self):
        WD.S3_PASS, WD.S3_PASS_AT = {U: False}, {U: time.time()}              # a fresh cached "missing": the check must not use it
        self.sleeps = []
        p = patch.object(WD.time, "sleep", side_effect=self.sleeps.append)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(setattr, WD, "S3_PASS", None)
        self.addCleanup(setattr, WD, "S3_PASS_AT", None)

    def check(self, *answers, gap=20):
        aws = Aws(*answers)
        with patch.object(WD.subprocess, "run", aws), patch.object(WD, "S3_RECHECK_GAP_S", gap), patch.object(WD, "log"):
            return WD.s3_outputs_check([U], {}), aws

    def test_missing_only_after_four_exact_404s_twenty_seconds_apart(self):
        (verdict, text, _), aws = self.check(MISSING)
        self.assertEqual(verdict, "missing")
        self.assertEqual((len(aws.calls), self.sleeps), (4, [20, 20, 20]))
        for part in (WD.DEFAULT_S3, "bucket braingeneersdev", "key hschweig/revision_csc/s23/23e_seeds/analysis/s43/_SUCCESS", "404 Not Found"):
            self.assertIn(part, text)

    def test_the_cached_missing_is_bypassed(self):
        (verdict, _, _u), aws = self.check(EXISTS)
        self.assertEqual((verdict, len(aws.calls), self.sleeps), ("present", 1, []))

    def test_a_marker_that_appears_during_the_retries_is_present(self):
        (verdict, _, _u), aws = self.check(MISSING, MISSING, EXISTS)
        self.assertEqual((verdict, len(aws.calls), self.sleeps), ("present", 3, [20, 20]))

    def test_a_non_404_error_is_unknown_never_missing(self):
        for first in (BUSY, cp(254, "", "An error occurred (403) when calling the HeadObject operation: Forbidden"),
                      cp(255, "", "Could not connect to the endpoint URL"), cp(0, "<html>proxy login</html>")):
            self.sleeps.clear()
            (verdict, text, _), aws = self.check(first)
            self.assertEqual((verdict, len(aws.calls), self.sleeps), ("unknown", 1, []), msg=repr(first))
            self.assertIn("could not tell", text)
            self.assertIn("key hschweig/", text)

    def test_an_error_after_a_404_is_still_unknown(self):
        (verdict, text, _), aws = self.check(MISSING, BUSY)
        self.assertEqual((verdict, len(aws.calls)), ("unknown", 2))
        self.assertIn("503", text)

    def test_a_timeout_is_unknown(self):
        with patch.object(WD.subprocess, "run", side_effect=WD.subprocess.TimeoutExpired("aws", 120)), patch.object(WD, "log"):
            self.assertEqual(WD.s3_outputs_check([U], {})[0], "unknown")


class Stage(unittest.TestCase):
    """observe_task on a stage whose Job succeeded: the decision, end to end through the monitor's own functions."""

    def setUp(self):
        self.t = {"name": "tn", "namespace": "braingeneers", "status": "running", "stages": [
            {"id": "analysis-s43", "job": "j-s43", "state": "running", "done_s3": [U], "after": [], "attempt": 1}]}
        self.fails, self.events = [], []
        self.stack = [patch.object(WD, "task_load", side_effect=lambda n: self.t),
                      patch.object(WD, "task_txn", side_effect=lambda n, fn: fn(self.t)),
                      patch.object(WD, "tev", side_effect=lambda t, m: self.events.append(m)),
                      patch.object(WD, "save_task_logs", return_value=("/log", None)),
                      patch.object(WD, "task_fail", side_effect=lambda *a, **k: self.fails.append(a)),
                      patch.object(WD, "delete_owned_job", return_value=SimpleNamespace(returncode=0, stderr="")),
                      patch.object(WD, "propagate_resources"), patch.object(WD, "digest"), patch.object(WD, "log"),
                      patch.object(WD.time, "sleep")]
        for p in self.stack:
            p.start()
            self.addCleanup(p.stop)
        WD.S3_PASS, WD.S3_PASS_AT = {U: False}, {U: time.time() - 400}       # the early 404 from the start of a 12 minute pass
        self.addCleanup(setattr, WD, "S3_PASS", None)
        self.addCleanup(setattr, WD, "S3_PASS_AT", None)

    def observe(self, aws):
        with patch.object(WD.subprocess, "run", aws):
            WD.observe_task("tn", {"j-s43": {"state": "ok", "succeeded": 1}})

    def test_the_incident_marker_written_after_the_early_404_completes_the_stage(self):
        self.observe(Aws(EXISTS))
        self.assertEqual((self.fails, self.t["stages"][0]["state"]), ([], "done"))

    def test_a_real_missing_marker_fails_as_outputs_and_names_endpoint_key_and_head_result(self):
        aws = Aws(MISSING)
        self.observe(aws)
        self.assertEqual(len(aws.calls), 5)                     # the stale cached 404 is re-asked, then the four exact HEADs
        (n, sid, cls, sig, detail, logs), = self.fails
        self.assertEqual((n, sid, cls, sig, logs), ("tn", "analysis-s43", "outputs", "outputs-missing:" + U, "/log"))
        for part in ("Job succeeded but " + U + " does not exist", WD.DEFAULT_S3, "bucket braingeneersdev", "404 Not Found", "key hschweig/"):
            self.assertIn(part, detail)

    def test_a_503_is_an_infra_retry_not_an_outputs_failure_and_the_fifth_pass_is_infra(self):
        self.observe(Aws(BUSY))
        self.assertEqual((self.fails, self.t["stages"][0]["state"], self.t["stages"][0]["s3_errors"]), ([], "running", 1))
        self.assertTrue(any("could not tell" in e and "503" in e for e in self.events), self.events)
        self.t["stages"][0]["s3_errors"] = 4
        self.observe(Aws(BUSY))
        self.assertEqual([(f[2], f[3]) for f in self.fails], [("infra", "s3-check")])
        self.assertIn("503", self.fails[0][4])


class PassTiming(unittest.TestCase):
    def test_one_line_with_total_counters_and_the_three_slowest_steps_and_tasks(self):
        WD.PASS.clear()
        WD.PASS["tasks"] = 25
        WD.PASS_TASK_S.clear()
        WD.PASS_TASK_S.update({"a": 400.2, "b": 10, "c": 99, "d": 1})
        self.addCleanup(WD.PASS.clear)
        self.addCleanup(WD.PASS_TASK_S.clear)
        line = WD.pass_timing_line([("s3_prepass", 50.4), ("check_pods", 14), ("process_tasks", 600), ("prune_clones", 0.2), ("due_nrp_stops", 70)], 731.2)
        self.assertEqual(line, "pass-ok 731s tasks=25; slowest steps: process_tasks 600s, due_nrp_stops 70s, s3_prepass 50s; "
                               "slowest tasks: a 400s, c 99s, b 10s")
        self.assertNotIn("\n", line)


def test_fresh_ledger_is_reused_for_30s_within_a_pass_until_the_namespace_changes(monitor):
    """Nine held stages in a row each paid a ~3 s nrp-util-check read; one read now serves them while nothing has been created/deleted."""
    from test_sizing_rollout import mod
    sizing, cluster = mod(monitor, 'sizing'), mod(monitor, 'cluster')
    monitor.USER_ANN = 'http://cilogon.org/serverE/users/1'
    clock = [1000.0]
    calls = []

    def run(argv, *a, **k):
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout='{"ramping": [], "starting": 0}', stderr='')
    with patch('subprocess.run', run), \
            patch.object(sizing.time, 'monotonic', lambda: clock[0]):
        sizing.account_ledger('ns', fresh=True)                      # outside a pass: always a new read
        sizing.account_ledger('ns', fresh=True)
        assert len(calls) == 2
        calls.clear()
        with cluster.pass_snapshot():
            for _ in range(3):
                sizing.account_ledger('ns', fresh=True)
            assert len(calls) == 1
            clock[0] += 31                                           # older than LEDGER_REUSE_S
            sizing.account_ledger('ns', fresh=True)
            assert len(calls) == 2
            cluster.kubectl('-n', 'ns', 'create', '-f', 'x.json')    # a submit outdates the account's pods
            calls.clear()
            sizing.account_ledger('ns', fresh=True)
            assert [c[0] for c in calls] == ['nrp-util-check']
            sizing.account_ledger('other', fresh=True)               # another namespace has its own read
            assert len(calls) == 2


if __name__ == "__main__":
    unittest.main()
