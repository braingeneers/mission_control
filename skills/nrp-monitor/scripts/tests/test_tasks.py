#!/usr/bin/env python3
"""Tests for nrp-monitor v2 tasks (task add, pass, classification, fix agent via nrp-task, escalation, one push).
No cluster, S3, Slack or model: a fake kubectl / aws / osascript / claude sit first on PATH, a scratch state dir is used,
and NRP_MONITOR_NO_PUSH routes pushes to the fake banner log. The fake agent runs the real `nrp-task` commands listed
in fake/agent_plan.json. Run: python3 tests/test_tasks.py"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import time
import tempfile
import unittest
from pathlib import Path

from test_isolation import wake_env

HERE = Path(__file__).resolve().parent.parent
SCRIPT = os.environ.get("MONITOR", str(HERE / "nrp-monitor"))
USER = "http://cilogon.org/serverE/users/100000"

TEST_ORIGIN = {"title": "test chat", "link": "https://example.test/chat/test-thread"}

FAKE_KUBECTL = r'''#!/usr/bin/env python3
import json, os, sys, time
d = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "fake"); a = sys.argv[1:]
if a[:1] == ["--context"]: a = a[2:]
open(d + "/kubectl.log", "a").write(" ".join(a) + "\n")
if a[:1] == ["-n"]: a = a[2:]
cl = json.load(open(d + "/cluster.json"))
def save(): json.dump(cl, open(d + "/cluster.json", "w"))
def ts(x): return time.strftime("%%Y-%%m-%%dT%%H:%%M:%%SZ", time.gmtime(x))
def jobobj(n, j):
    st = {"ok": {"succeeded": 1}, "FAILED": {"failed": 1}, "running": {"active": 1}, "pending": {"active": 1}}[j["state"]]
    st = dict(st, startTime=ts(j.get("start", time.time() - 600)))
    if "succeeded" in j: st["succeeded"] = j["succeeded"]                      # partial Indexed Job: running pods + finished shards
    if j.get("reason"): st["conditions"] = [{"type": "Failed", "status": "True", "reason": j["reason"]}]
    meta = {"name": n, "uid": n + "-uid", "annotations": {"nrp.ai/username": "%s"}, "creationTimestamp": ts(j.get("created", j.get("start", time.time() - 600)))}
    if j.get("labels"): meta["labels"] = j["labels"]
    return {"metadata": meta, "spec": dict({"activeDeadlineSeconds": j.get("deadline", 3600)}, **({"completions": j["completions"]} if "completions" in j else {})), "status": st}
def pods(n, j):
    if not any(k in j for k in ("term", "started", "wait", "node", "pod_status")): return []
    cs = {"state": {}}
    if j.get("term"): cs["state"]["terminated"] = dict(j["term"], startedAt=ts(j.get("started", time.time() - 300)))
    elif j.get("wait"): cs["state"]["waiting"] = {"reason": j["wait"], "message": "fake"}
    elif j.get("started"): cs["state"]["running"] = {"startedAt": ts(j["started"])}
    pod = {"metadata": {"name": n + "-abc"}, "spec": {"nodeName": j["node"]} if j.get("node") else {}, "status": {"containerStatuses": [cs]}}
    pod["status"].update(j.get("pod_status", {}))
    return [pod]
if a[:2] == ["get", "jobs"]:
    print(json.dumps({"items": [jobobj(n, j) for n, j in cl["jobs"].items()]}))
elif a[:2] == ["get", "job"]:
    j = cl["jobs"].get(a[2])
    if not j and "--ignore-not-found" in a: sys.exit(0)
    if not j: sys.stderr.write('Error from server (NotFound): jobs "%%s" not found\n' %% a[2]); sys.exit(1)
    if "-o" in a and a[a.index("-o") + 1] == "json": print(json.dumps(jobobj(a[2], j)))
    else: print("{}/{}/{}/{}/".format(j.get("succeeded", 1 if j["state"] == "ok" else ""), 1 if j["state"] == "FAILED" else "", 1 if j["state"] == "running" else "", j.get("completions", "")), end="")
elif a[:2] == ["get", "pods"]:
    if "-l" in a:
        n = a[a.index("-l") + 1].split("=", 1)[1]; j = cl["jobs"].get(n)
        print(json.dumps({"items": pods(n, j) if j else []}))
    else: print(json.dumps({"items": []}))
elif a[:2] == ["get", "events"]:                                              # events by involvedObject (cluster.json "events": [...])
    want = dict(x.split("=", 1) for x in a[a.index("--field-selector") + 1].split(","))
    print(json.dumps({"items": [e for e in cl.get("events", []) if all((e.get("involvedObject") or {}).get(k.split(".", 1)[1]) == v for k, v in want.items())]}))
elif a[0] == "logs":
    n = a[1].split("/", 1)[1]; j = cl["jobs"].get(n)
    if not j: sys.stderr.write("NotFound\n"); sys.exit(1)
    print(j.get("log", "fake log for " + n))
elif a[0] == "describe":
    print("fake describe " + " ".join(a[1:]))
elif a[0] == "delete":
    n = a[2].rsplit("/", 1)[-1]
    if "--raw" in a: assert json.load(sys.stdin)["preconditions"]["uid"] == n + "-uid"
    if n in cl["jobs"]: del cl["jobs"][n]; save(); open(d + "/deleted.log", "a").write(n + "\n")
    else: sys.stderr.write('Error from server (NotFound): jobs "%%s" not found\n' %% n); sys.exit(1)
elif a[0] == "wait":
    assert a[2].split("/")[-1] not in cl["jobs"]
elif a[0] in ("apply", "create") and "-" not in a:
    f = a[a.index("-f") + 1]
    if os.path.exists(d + "/apply_block"): sys.stderr.write("admission webhook denied the request: Your pods resources utilization is too low\n"); sys.exit(1)
    import yaml
    m = yaml.safe_load(open(f)); n = m.get("metadata", {}).get("name", "probe")
    if "--dry-run=server" in a: print("job.batch/%%s created (server dry run)" %% n); sys.exit(0)
    if n in cl["jobs"]: sys.stderr.write("field is immutable\n"); sys.exit(1)
    cl["jobs"][n] = {"state": "running", "start": time.time()}; save()
    open(d + "/applied.log", "a").write(n + " " + open(f).read().replace("\n", " ") + "\n"); print("job.batch/%%s created" %% n)
elif a[0] == "create" and "--dry-run=server" in a:                          # the RED ALERT admission probe
    if os.path.exists(d + "/apply_block"): sys.stderr.write("admission webhook denied the request: Your pods resources utilization is too low\n"); sys.exit(1)
    print("job.batch/probe created (server dry run)")
elif a[:2] == ["get", "--raw"] and "/configmaps?" in a[2]:
    from urllib.parse import parse_qs, urlsplit
    params = parse_qs(urlsplit(a[2]).query)
    limit = int(params["limit"][0])
    assert limit == 50
    offset = int(params.get("continue", ["0+"])[0][:-1])
    items = cl.get("configmaps", [])
    end = offset + limit
    print(json.dumps({"metadata": {"continue": str(end) + "+" if end < len(items) else ""},
                      "items": items[offset:end]}))
else:
    sys.stderr.write("fake kubectl: unsupported %%s\n" %% a); sys.exit(2)
''' % USER
FAKE_AWS = r'''#!/usr/bin/env python3
import hashlib, json, os, sys
d = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "fake"); uri = sys.argv[-1]; a = sys.argv[1:]
if "head-object" in sys.argv:                                          # exact object check (what the monitor uses)
    u = "s3://%s/%s" % (a[a.index("--bucket") + 1], a[a.index("--key") + 1])
    open(d + "/aws.log", "a").write(" ".join(a) + "\n")
    if os.path.exists(d + "/aws_fail"): sys.stderr.write("Could not connect to the endpoint URL\n"); sys.exit(255)
    if os.path.exists(d + "/aws_403"): sys.stderr.write("An error occurred (403) when calling the HeadObject operation: Forbidden\n"); sys.exit(254)
    if os.path.exists(d + "/aws_garbage"): print("<html>proxy page</html>"); sys.exit(0)
    if u in json.load(open(d + "/s3.json")) or os.path.exists(d + "/store/" + hashlib.md5(u.encode()).hexdigest()): print(json.dumps({"ETag": '"x"', "ContentLength": 0, "LastModified": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()})); sys.exit(0)   # EXACT, never a prefix
    sys.stderr.write("An error occurred (404) when calling the HeadObject operation: Not Found\n"); sys.exit(254)
have = json.load(open(d + "/s3.json"))
if "cp" in sys.argv:                                                   # upload / download against a content store (reship tests)
    src, dst = sys.argv[sys.argv.index("cp") + 1:][:2]
    store = d + "/store"; os.makedirs(store, exist_ok=True)
    key = lambda u: store + "/" + hashlib.md5(u.encode()).hexdigest()
    if dst.startswith("s3://"):
        required_ref = os.environ.get("TEST_REQUIRE_PUSHED_REF")
        if required_ref:
            ref = open(required_ref).read().strip()
            expected_file = os.environ.get("TEST_REQUIRE_PUSHED_COMMIT_FILE")
            expected = open(expected_file).read().strip() if expected_file else None
            if expected and ref != expected:
                sys.exit("task branch did not contain the expected commit before S3 upload")
        open(d + "/uploads.log", "a").write(src + " " + dst + "\n")
        try: open(key(dst), "wb").write(sys.stdin.buffer.read() if src == "-" else open(src, "rb").read())
        except OSError: pass
        sys.exit(0)
    if src.startswith("s3://"):
        if not os.path.exists(key(src)): sys.stderr.write("NoSuchKey\n"); sys.exit(1)
        data = open(key(src), "rb").read()
        if dst == "-": sys.stdout.buffer.write(data)
        else: open(dst, "wb").write(data)
        sys.exit(0)
if uri.startswith("s3://nosuchbucket"): sys.stderr.write("An error occurred (NoSuchBucket)\n"); sys.exit(255)
if uri.count("/") == 3 and uri.endswith("/"): sys.exit(0)            # bucket listing
if any(h.startswith(uri) for h in have): print("2026-11-05 12:00:00 12 x"); sys.exit(0)
sys.exit(1)
'''
FAKE_OSA = '#!/bin/sh\necho "$@" >> "$(dirname "$0")/../fake/notifications.log"\n'
FAKE_CLAUDE = r'''#!/usr/bin/env python3
"""Fake agent: for a task prompt, run the next plan entry's commands (real nrp-task), then print claude -p JSON."""
import json, os, subprocess, sys
d = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "fake"); prompt = sys.stdin.read()
n = len([f for f in os.listdir(d) if f.startswith("prompt_")])
open("%s/prompt_%03d.txt" % (d, n), "w").write(prompt)
open(d + "/claude_args.log", "a").write(json.dumps(sys.argv[1:]) + "\n")
if "nrp-monitor" not in prompt or "TASK" not in prompt and "NRP task" not in prompt:
    print(open(d + "/claude_out").read() if os.path.exists(d + "/claude_out") else "ok: fake"); sys.exit(0)
plan = json.load(open(d + "/agent_plan.json")) if os.path.exists(d + "/agent_plan.json") else []
step = plan.pop(0) if plan else {"cmds": [], "result": "STOPPED: no plan"}
json.dump(plan, open(d + "/agent_plan.json", "w"))
outs = []
for c in step.get("cmds", []):
    if c[0] == "sh":
        r = subprocess.run(c[1], shell=True, capture_output=True, text=True)
    else:
        r = subprocess.run(c, capture_output=True, text=True)
    outs.append([c, r.returncode, (r.stdout + r.stderr)[-500:]])
open(d + "/agent_outs.log", "a").write(json.dumps(outs) + "\n")
print(json.dumps({"result": step.get("result", "done"), "permission_denials": step.get("denials", []), "total_cost_usd": 0.12, "num_turns": 5}))
'''

MANIFEST = """apiVersion: batch/v1
kind: Job
metadata: {name: %(job)s}
spec:
  backoffLimit: 0
  activeDeadlineSeconds: 3600
  ttlSecondsAfterFinished: 86400
  template:
    spec:
      restartPolicy: Never
      containers:
      - name: main
        image: python:3.11-slim
        command: ["python", "-c", "print(1)"]
        resources:
          requests: {cpu: "500m", memory: %(mem)s, ephemeral-storage: 1Gi}
          limits: {cpu: "500m", memory: %(mem)s, ephemeral-storage: 1Gi}
"""


class T(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wdtask_"))
        self.fake, self.state, self.bin = self.tmp / "fake", self.tmp / "state", self.tmp / "bin"
        for p in (self.fake, self.state, self.bin):
            p.mkdir()
        for n, body in (("kubectl", FAKE_KUBECTL), ("aws", FAKE_AWS), ("osascript", FAKE_OSA), ("claude", FAKE_CLAUDE)):
            (self.bin / n).write_text(body)
            os.chmod(self.bin / n, 0o755)
        (self.bin / "python3").symlink_to(sys.executable)
        shutil.copy(SCRIPT, self.bin / "nrp-monitor")
        shutil.copytree(Path(SCRIPT).parent / "nrp_monitor", self.bin / "nrp_monitor", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(HERE / "nrp-task", self.bin / "nrp-task")
        shutil.copytree(HERE / "templates", self.state / "templates")
        # Preserve coverage of the switchable pre-deputy ladder; batch A tests exercise default-on separately.
        stub = self.tmp / "nrp_preflight.py"                                    # `task add` refuses without a preflight script
        stub.write_text("print('RESULT=ok')\n")
        (self.state / "config.json").write_text(json.dumps({"nrp_username": "alice", "nrp_user_annotation": USER, "deputy_enabled": False, "ladder": {"triage_judge": True},
                                                            "preflight_path": str(stub)}))
        (self.fake / "cluster.json").write_text('{"jobs": {}}')
        (self.fake / "s3.json").write_text("[]")
        self.env = {"PATH": "%s:/usr/bin:/bin" % self.bin, "HOME": str(self.tmp), "NRP_MONITOR_OWNER_NAME": "Sam", "FAKE_DIR": str(self.fake),
                    "NRP_MONITOR_STATE": str(self.state), "NRP_MONITOR_NRP_USERNAME": "alice", "NRP_MONITOR_USER_ANNOTATION": USER, "NRP_TASK_CACHE": str(self.tmp / "cache"),
                    "NRP_MONITOR_NO_PUSH": "1", "NRP_MONITOR_SLACK_URL": "http://127.0.0.1:9/never", "NRP_PREFLIGHT_PATH": str(stub)}
        self.env.update(wake_env(self.tmp))
        # a code repo with a bug
        self.repo = self.tmp / "repo"
        (self.repo / "job").mkdir(parents=True)
        (self.repo / "job" / "run.py").write_text("x = {'size': 1}\nprint(x['sise'])\n")
        for c in (["init", "-q"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"]):
            subprocess.run(["git", *c], cwd=self.repo, check=True, capture_output=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def wd(self, *args):
        r = subprocess.run([str(self.bin / "nrp-monitor"), *args], capture_output=True, text=True, env=self.env, timeout=120)
        return r.returncode, r.stdout.strip(), r.stderr.strip()

    def tool(self, task, *args):
        e = dict(self.env, NRP_TASK=task)
        r = subprocess.run([str(self.bin / "nrp-task"), *args], capture_output=True, text=True, env=e, timeout=120)
        return r.returncode, (r.stdout + r.stderr).strip()

    def manifest(self, job, mem="512Mi", **over):
        p = self.tmp / ("%s.yaml" % job)
        text = MANIFEST % {"job": job, "mem": mem}
        for k, v in over.items():
            text = text.replace(k, v)
        p.write_text(text)
        return str(p)

    def add(self, name="alice-t1", stages=None, **kw):
        stages = stages or [{"id": "a", "job": name + "-a", "manifest": self.manifest(name + "-a"),
                             "done_s3": ["s3://braingeneersdev/alice/test/%s/a.txt" % name]}]
        kw.setdefault("origin", TEST_ORIGIN)                 # v3: `task add` refuses a task without an origin chat
        spec = dict({"name": name, "goal": "test task " + name, "approved": "Sam 2026-11-05 in chat: go",
                     "notes": "a fake task", "stages": stages}, **kw)
        f = self.tmp / (name + ".json")
        f.write_text(json.dumps(spec))
        return self.wd("task", "add", str(f))

    def add_unattributed(self, name="alice-t1", **kw):
        """A task registered before v3 (no origin): add with one, then strip it, since `task add` now refuses a missing origin."""
        rc, out, err = self.add(name, **kw)
        p = self.state / "tasks" / name / "task.json"
        t = json.loads(p.read_text())
        t["origin"] = None
        p.write_text(json.dumps(t))
        return rc, out, err

    def task(self, n="alice-t1"):
        return json.loads((self.state / "tasks" / n / "task.json").read_text())

    def cl(self):
        return json.loads((self.fake / "cluster.json").read_text())["jobs"]

    def set_job(self, name, **kw):
        c = json.loads((self.fake / "cluster.json").read_text())
        c["jobs"][name] = dict(c["jobs"].get(name, {}), **kw)
        (self.fake / "cluster.json").write_text(json.dumps(c))

    def plan(self, *steps):
        (self.fake / "agent_plan.json").write_text(json.dumps(list(steps)))

    def pushes(self):
        p = self.fake / "notifications.log"
        return [l for l in p.read_text().splitlines()] if p.exists() else []

    def prompts(self):
        return sorted(self.fake.glob("prompt_*.txt"))

    def run_pass(self):
        rc, out, err = self.wd("run", "--tasks-only")
        self.assertEqual(rc, 0, err)
        return out

    def age_submit(self, n="alice-t1"):
        """Make 'submitted' old enough for the vanished-Job grace."""
        p = self.state / "tasks" / n / "task.json"
        t = json.loads(p.read_text())
        for s in t["stages"]:
            if "submitted" in s:
                s["submitted"] -= 3600
        p.write_text(json.dumps(t))

    # ---------------------------------------------------------------- add / validation
    def test_add_refuses_missing_fields_and_bad_bucket(self):
        rc, _, err = self.add(approved="")
        self.assertNotEqual(rc, 0)
        self.assertIn("approved", err)
        rc, _, err = self.add(stages=[{"id": "a", "job": "alice-t1-a", "manifest": self.manifest("alice-t1-a"), "done_s3": ["s3://nosuchbucket/x/y"]}])
        self.assertIn("bucket nosuchbucket", err)
        rc, _, err = self.add(stages=[{"id": "a", "job": "alice-t1-a", "manifest": self.manifest("alice-t1-a"), "done_s3": []}])
        self.assertIn("done_s3", err)

    def test_existing_legacy_clone_branch_remains_usable(self):
        self.assertEqual(self.add(code={"repo": str(self.repo), "subdir": "job"})[0], 0)
        t = self.task()
        clone = t["code"]["clone"]
        subprocess.run(["git", "branch", "-m", "watchdog/alice-t1"], cwd=clone, check=True)
        t["code"]["branch"] = "watchdog/alice-t1"
        (self.state / "tasks/alice-t1/task.json").write_text(json.dumps(t))
        (Path(clone) / "job/run.py").write_text("value = 1\n")
        rc, out = self.tool("alice-t1", "commit", "legacy branch fix")
        self.assertEqual(rc, 0, out)
        self.assertIn("on watchdog/alice-t1", out)

    def test_smoke_cap_reads_custom_shared_policy(self):
        shutil.copy(HERE / "nrp-util-check", self.bin / "nrp-util-check")
        policy = self.tmp / "policy.json"
        policy.write_text(json.dumps({"gpu_floor": .4, "max_concurrent_jobs": 400, "smoke_max_jobs": 1}))
        self.env["NRP_UTIL_POLICY"] = str(policy)
        m = self.manifest("alice-t1-a")
        p = Path(m)
        p.write_text(p.read_text().replace("backoffLimit: 0", "backoffLimit: 0\n  completions: 2"))
        rc, _, err = self.add(stages=[dict(id="a", job="alice-t1-a", manifest=m, done_s3=["s3://braingeneersdev/t/a"], purpose="smoke")])
        self.assertNotEqual(rc, 0)
        self.assertIn("1..1 (smoke_max_jobs)", err)

    def test_smoke_profile_caps_total_completions_and_parallelism(self):
        for mark in ({"purpose": "smoke"}, {"purpose": "profile"}, {"smoke": True}, {"profile": True}):
            for key in ("parallelism", "completions"):
                m = self.manifest("alice-t1-a")
                p = Path(m)
                p.write_text(p.read_text().replace("backoffLimit: 0", "backoffLimit: 0\n  %s: 4" % key))
                stage = dict(id="a", job="alice-t1-a", manifest=m, done_s3=["s3://braingeneersdev/t/a"], **mark)
                rc, _, err = self.add(stages=[stage])
                self.assertNotEqual(rc, 0, err)
                self.assertIn("smoke_max_jobs", err)

    def test_profile_accepts_three_and_preserves_intent(self):
        m = self.manifest("alice-t1-a")
        p = Path(m)
        p.write_text(p.read_text().replace("backoffLimit: 0", "backoffLimit: 0\n  completions: 3\n  parallelism: 2"))
        stage = dict(id="a", job="alice-t1-a", manifest=m, done_s3=["s3://braingeneersdev/t/a"], purpose="profile")
        rc, _, err = self.add(stages=[stage])
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.task()["stages"][0]["purpose"], "profile")

    def test_add_refuses_manifest_breaking_house_rules(self):
        m = self.manifest("alice-t1-a", **{"backoffLimit: 0": "backoffLimit: 3", 'print(1)': 'import time; time.sleep(1)", "sleep 99999'})
        rc, _, err = self.add(stages=[{"id": "a", "job": "alice-t1-a", "manifest": m, "done_s3": ["s3://braingeneersdev/x/a"]}])
        self.assertNotEqual(rc, 0)
        self.assertIn("backoffLimit must be 0", err)
        self.assertIn("no trailing or long sleep", err)
        rc, _, err = self.add(stages=[{"id": "a", "job": "alice-t1-a", "manifest": self.manifest("other"), "done_s3": ["s3://braingeneersdev/x/a"]}])
        self.assertIn("metadata.name", err)

    def test_add_warns_on_existing_output(self):
        (self.fake / "s3.json").write_text(json.dumps(["s3://braingeneersdev/alice/test/alice-t1/a.txt"]))
        rc, _, err = self.add()
        self.assertEqual(rc, 0, err)
        self.assertIn("ALREADY exists", err)

    # ---------------------------------------------------------------- happy path
    def test_two_stages_submit_success_chain_silent(self):
        stages = [{"id": "a", "job": "alice-t1-a", "manifest": self.manifest("alice-t1-a"), "done_s3": ["s3://braingeneersdev/t/a.txt"]},
                  {"id": "b", "job": "alice-t1-b", "manifest": self.manifest("alice-t1-b"), "after": ["a"], "done_s3": ["s3://braingeneersdev/t/b.txt"]}]
        self.assertEqual(self.add(stages=stages)[0], 0)
        self.run_pass()
        self.assertIn("alice-t1-a", self.cl())
        self.assertNotIn("alice-t1-b", self.cl())
        self.set_job("alice-t1-a", state="ok")
        (self.fake / "s3.json").write_text(json.dumps(["s3://braingeneersdev/t/a.txt"]))
        self.run_pass()
        self.assertNotIn("alice-t1-a", self.cl(), "finished Job deleted after its logs were saved")
        self.assertTrue((self.state / "tasks/alice-t1/logs/alice-t1-a-a1.txt").exists())
        self.assertIn("alice-t1-b", self.cl(), "next stage submitted by the script, no agent")
        self.set_job("alice-t1-b", state="ok")
        (self.fake / "s3.json").write_text(json.dumps(["s3://braingeneersdev/t/a.txt", "s3://braingeneersdev/t/b.txt"]))
        self.run_pass()
        self.assertEqual(self.task()["status"], "done")
        self.assertEqual(self.pushes(), [], "success is silent")
        self.assertEqual(self.prompts(), [])
        rc, out, _ = self.wd("digest")
        self.assertIn("all 2 stage(s) done", out)

    def test_success_without_output_is_a_failure(self):
        self.add(stages=[{"id": "a", "job": "alice-t1-a", "manifest": self.manifest("alice-t1-a"), "done_s3": ["s3://braingeneersdev/t/a.txt"]}],
                 max_retries=0)
        self.run_pass()
        self.set_job("alice-t1-a", state="ok")
        self.run_pass()
        t = self.task()
        self.assertEqual(t["status"], "NEEDS_OWNER")
        self.assertIn("does not exist", t["reason"])

    # ---------------------------------------------------------------- the e2e story (fake): OOM -> code bug -> repeated -> 1 push
    def test_oom_then_code_bug_then_repeated_failure_pushes_once(self):
        import yaml

        remote = self.tmp / "git-upstream"
        subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "remote", "add", "origin", str(remote)], check=True)
        self.add(code={"repo": str(self.repo), "subdir": "job"})
        t = self.task()
        clone = t["code"]["clone"]
        man = t["stages"][0]["manifest"]
        doc = yaml.safe_load(Path(man).read_text())
        doc["spec"]["template"]["spec"]["containers"][0]["env"] = [{"name": "NRP_CODE_URI", "value": ""}]
        Path(man).write_text(yaml.safe_dump(doc))
        rc, out = self.tool("alice-t1", "reship", "alice-t1-a")
        self.assertEqual(rc, 0, out)
        self.run_pass()
        # 1) OOM -> resources -> agent doubles memory and resubmits (silent)
        self.set_job("alice-t1-a", state="FAILED", term={"reason": "OOMKilled", "exitCode": 137})
        self.plan({"cmds": [["sh", "sed -i.bak 's/512Mi/1Gi/g' %s" % man], ["nrp-task", "submit", "alice-t1-a", "--reason", "OOM at 512Mi -> 1Gi"],
                            ["nrp-task", "report", "RESUBMITTED", "OOM at 512Mi -> 1Gi"]], "result": "RESUBMITTED: OOM -> 1Gi"})
        self.run_pass()
        t = self.task()
        self.assertEqual(t["status"], "retrying")
        self.assertEqual(t["attempts"][0]["cls"], "resources")
        self.assertEqual(t["attempts"][0]["sig"], "oom@512Mi")
        self.assertIn("class resources", self.prompts()[0].read_text())
        self.assertIn("1Gi", (self.fake / "applied.log").read_text().splitlines()[-1])
        # 2) code bug -> agent fixes in the clone, commits, ships the code to S3, resubmits (silent)
        self.set_job("alice-t1-a", state="FAILED", term={"reason": "Error", "exitCode": 1},
                     log="Traceback (most recent call last):\n  File \"run.py\", line 2\nKeyError: 'sise'")
        self.plan({"cmds": [["sh", "sed -i.bak s/sise/size/ %s/job/run.py" % clone], ["nrp-task", "commit", "fix KeyError sise -> size"],
                            ["nrp-task", "reship", "alice-t1-a"],
                            ["nrp-task", "submit", "alice-t1-a", "--reason", "KeyError typo -> fixed"],
                            ["nrp-task", "report", "RESUBMITTED", "KeyError typo fixed"]], "result": "RESUBMITTED: typo"})
        self.run_pass()
        t = self.task()
        self.assertEqual([x["cls"] for x in t["attempts"]], ["resources", "code"])
        self.assertTrue(t["attempts"][1]["sig"].startswith("code:keyerror"))
        log = subprocess.run(["git", "log", "--oneline", "monitor/alice-t1"], cwd=clone, capture_output=True, text=True).stdout
        self.assertIn("monitor fix (alice-t1)", log)
        uri = t["stages"][0]["submitted_code"]["NRP_CODE_URI"]
        uploads = (self.fake / "uploads.log").read_text().splitlines()
        self.assertEqual(len(uploads), 2)
        self.assertTrue(uploads[-1].endswith(uri))
        self.assertEqual(self.pushes(), [], "retries are silent")
        # 3) transient error -> agent resubmits unchanged; the same error again -> escalate, no agent, ONE push
        err = "Traceback...\nbotocore.exceptions.EndpointConnectionError: Could not connect to the endpoint URL"
        self.set_job("alice-t1-a", state="FAILED", term={"reason": "Error", "exitCode": 1}, log=err)
        self.plan({"cmds": [["nrp-task", "submit", "alice-t1-a", "--reason", "transient S3 error -> resubmit unchanged"]], "result": "RESUBMITTED"})
        self.run_pass()
        self.assertEqual(self.task()["attempts"][-1]["cls"], "infra")
        self.set_job("alice-t1-a", state="FAILED", term={"reason": "Error", "exitCode": 1}, log=err)
        n_prompts = len(self.prompts())
        self.run_pass()
        self.run_pass()
        t = self.task()
        self.assertEqual(t["status"], "NEEDS_OWNER")
        self.assertIn("same way again", t["reason"])
        self.assertEqual(len(self.prompts()), n_prompts, "no agent for a repeated failure")
        self.assertEqual(len(self.pushes()), 1, self.pushes())
        self.assertIn("needs you", self.pushes()[0])
        rc, out, _ = self.wd("status", "--quiet")
        self.assertIn("global notices are in `nrp-monitor digest`", out, "no main chat: the hook points to the digest")
        self.env = dict(self.env, T3CODE_THREAD_ID="main-chat-id")
        self.assertEqual(self.wd("main-chat", "--here")[0], 0)
        rc, out, _ = self.wd("status", "--quiet")
        self.assertIn("1 task(s) need the owner", out)

    def test_slow_deadline_enters_the_ladder_not_the_owner(self):
        """v3: a timeout is never a direct page. It goes Tier 1 (Haiku) -> Tier 2 (Sonnet); with no coordinator webhook the end of the
        ladder falls back to NEEDS_OWNER (see test_ladder.py for the coordinator path)."""
        self.add()
        self.run_pass()
        import time
        self.set_job("alice-t1-a", started=time.time() - 3500)
        self.run_pass()                                                   # records pod_started
        self.set_job("alice-t1-a", state="FAILED", reason="DeadlineExceeded", deadline=3600, start=time.time() - 3700)
        self.run_pass()
        t = self.task()
        self.assertEqual(t["status"], "NEEDS_OWNER")
        self.assertIn("no coordinator webhook", t["reason"])
        self.assertEqual(len(self.prompts()), 2, "a triage prompt, then the fix agent")
        self.assertIn("class slow", self.prompts()[1].read_text())
        self.assertEqual(len(self.pushes()), 1)

    def test_queue_deadline_is_retryable(self):
        self.add()
        self.run_pass()
        self.set_job("alice-t1-a", state="FAILED", reason="DeadlineExceeded")
        self.plan({"cmds": [["nrp-task", "report", "STOPPED", "need more info"]], "result": "STOPPED: need more info"})
        self.run_pass()
        self.assertIn("class queue", self.prompts()[0].read_text())

    def fix_prompt(self):
        self.add()
        self.run_pass()
        self.set_job("alice-t1-a", state="FAILED", reason="DeadlineExceeded")
        self.plan({"cmds": [["nrp-task", "report", "STOPPED", "need more info"]], "result": "STOPPED: need more info"})
        self.run_pass()
        return self.prompts()[0].read_text()

    def test_skip_limit_defaults_to_5_percent(self):
        txt = self.fix_prompt()
        self.assertIn("more than 5% of items", txt)
        self.assertNotIn("{skip_limit}", txt)

    def test_skip_limit_is_a_setting(self):
        (self.state / "config.json").write_text(json.dumps({"skip_limit_fraction": 0.02}))
        self.assertIn("more than 2% of items", self.fix_prompt())

    def test_skip_limit_env_overrides_config_and_bad_values_fall_back(self):
        (self.state / "config.json").write_text(json.dumps({"skip_limit_fraction": 0.02}))
        self.env["NRP_MONITOR_SKIP_LIMIT_FRACTION"] = "0.1"
        self.assertIn("more than 10% of items", self.fix_prompt())

    def test_skip_limit_bad_value_falls_back_to_the_default(self):
        self.env["NRP_MONITOR_SKIP_LIMIT_FRACTION"] = "1.5"
        self.assertIn("more than 5% of items", self.fix_prompt())

    def test_agent_stop_pushes_its_diagnosis_once(self):
        self.add()
        self.run_pass()
        self.set_job("alice-t1-a", state="FAILED", term={"reason": "Error", "exitCode": 1}, log="ValueError: input shape mismatch")
        self.plan({"cmds": [["nrp-task", "report", "STOPPED", "input file has 3 channels, code expects 4: Sam decides which"]],
                   "result": "STOPPED: input has 3 channels"})
        self.run_pass()
        self.run_pass()
        self.assertEqual(self.task()["status"], "NEEDS_OWNER")
        self.assertEqual(len(self.pushes()), 1)
        self.assertIn("3 channels", self.pushes()[0])

    def test_watch_mode_pushes_on_failure(self):
        self.add(mode="watch")
        self.run_pass()
        self.set_job("alice-t1-a", state="FAILED", term={"reason": "OOMKilled", "exitCode": 137})
        self.run_pass()
        self.assertEqual(self.prompts(), [])
        self.assertEqual(len(self.pushes()), 1)

    def test_denials_are_monitor_faults(self):
        self.add()
        self.run_pass()
        self.set_job("alice-t1-a", state="FAILED", term={"reason": "Error", "exitCode": 1}, log="KeyError: x")
        self.plan({"cmds": [], "result": "could not run kubectl", "denials": [{"tool_name": "Bash", "tool_input": {"command": "kubectl get job"}}]})
        self.run_pass()
        dig = (self.state / "digest.log").read_text()
        self.assertIn("monitor fault", dig)
        self.assertIn("denied 1 tool call", self.task()["reason"])

    # ---------------------------------------------------------------- nrp-task guards
    def test_tool_guards(self):
        self.add(code={"repo": str(self.repo), "subdir": "job"})
        self.run_pass()
        self.set_job("someone-else", state="ok")
        rc, out = self.tool("alice-t1", "logs", "someone-else")
        self.assertNotEqual(rc, 0)
        self.assertIn("one of this task's Jobs", out)
        rc, out = self.tool("alice-t1", "delete", "alice-t1-a")                       # running, no failure
        self.assertNotEqual(rc, 0)
        rc, out = self.tool("alice-t1", "ship", "other-name")
        self.assertIn("must be alice-t1-", out)
        rc, out = self.tool("alice-t1", "submit", "alice-t1-a", "--reason", "x")      # running
        self.assertIn("nothing to submit", out)
        rc, out = self.tool("nope", "show")
        self.assertIn("NRP_TASK", out)
        rc, out = self.tool("alice-t1", "show")
        self.assertEqual(rc, 0)

    def test_generic_reship_recovers_expired_bundle_and_tags_success(self):
        import yaml
        from nrp_monitor import code_shipping

        remote = self.tmp / "upstream.git"
        subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "remote", "add", "origin", str(remote)], check=True)

        manifest = Path(self.manifest("alice-t1-a"))
        doc = yaml.safe_load(manifest.read_text())
        containers = doc["spec"]["template"]["spec"]["containers"]
        containers[0]["env"] = [{"name": "NRP_CODE_URI", "value": ""},
                                {"name": "OTHER", "value": "untouched"}]
        manifest.write_text(yaml.safe_dump(doc))
        marker = "s3://braingeneersdev/generic/DONE"
        stage = {"id": "a", "job": "alice-t1-a", "manifest": str(manifest), "done_s3": [marker]}
        rc, _, err = self.add(stages=[stage], code={"repo": str(self.repo), "subdir": "job",
                              "dirs": ["job"], "bundle_prefix": "s3://test-cache/code",
                              "branch_prefix": "test-tasks"})
        self.assertEqual(rc, 0, err)
        task = self.task()
        clone = Path(task["code"]["clone"])
        local_ref = clone / ".git/refs/heads/monitor/alice-t1"
        branch = remote / "refs/heads/test-tasks/alice/alice-t1"
        self.env["TEST_REQUIRE_PUSHED_REF"] = str(branch)
        self.env["TEST_REQUIRE_PUSHED_COMMIT_FILE"] = str(local_ref)
        (clone / "job/new-script.sh").write_text("echo test\n")
        rc, out = self.tool("alice-t1", "reship", "alice-t1-a", "--add", "job/new-script.sh")
        self.assertEqual(rc, 0, out)
        recorded = self.task()["code_bundles"]["alice-t1-a"]
        sha = recorded["NRP_CODE_SHA256"]
        uri = "s3://test-cache/code/" + sha + ".tgz"
        commit = recorded["NRP_CODE_COMMIT"]
        self.assertEqual(recorded["NRP_CODE_URI"], uri)
        self.assertNotIn("NRP_CODE_REPO", recorded)
        self.assertEqual(recorded["NRP_CODE_REMOTE"], str(remote.resolve()))
        self.assertEqual(recorded["NRP_CODE_PUSHED"], "true")
        self.assertEqual(recorded["NRP_CODE_DIRTY"], "false")
        self.assertEqual(branch.read_text().strip(), commit)
        self.assertEqual(local_ref.read_text().strip(), commit)
        updated = yaml.safe_load(Path(task["stages"][0]["manifest"]).read_text())
        env = updated["spec"]["template"]["spec"]["containers"][0]["env"]
        self.assertIn({"name": "OTHER", "value": "untouched"}, env)
        self.assertIn({"name": "NRP_CODE_SHA256", "value": sha}, env)
        stored = self.fake / "store" / hashlib.md5(uri.encode()).hexdigest()
        with tarfile.open(stored) as archive:
            self.assertEqual(archive.extractfile("job/new-script.sh").read(), b"echo test\n")
        rebuilt = self.tmp / "rebuilt.tgz"
        self.assertEqual(code_shipping.pack(clone, commit, [Path("job")], rebuilt), (sha, recorded["NRP_CODE_TAR_SHA256"]))
        self.assertEqual(rebuilt.read_bytes(), stored.read_bytes())
        # An expired archive is recovered from Git even after the working tree changes.
        stored.unlink()
        (clone / "job/new-script.sh").write_text("echo uncommitted\n")
        self.run_pass()
        self.assertEqual(self.task()["stages"][0]["submitted_code"], recorded)
        self.assertEqual(stored.read_bytes(), rebuilt.read_bytes())
        self.assertIn("restored expired code bundle", json.dumps(self.task()["events"]))
        self.set_job("alice-t1-a", state="ok")
        (self.fake / "s3.json").write_text(json.dumps([marker]))
        self.run_pass()
        self.assertEqual(self.task()["stages"][0]["done_code"], recorded)
        rc, out, err = self.wd("task", "code-cleanup", "alice-t1", "--dry-run")
        self.assertEqual(rc, 0, err)
        tag = remote / "refs/tags/nrp-run/alice/alice-t1/a"
        self.assertIn("refs/tags/nrp-run/alice/alice-t1/a", out)
        self.assertIn("refs/heads/test-tasks/alice/alice-t1", out)
        self.assertTrue(branch.exists())
        self.assertFalse(tag.exists())
        self.assertEqual(self.wd("task", "code-cleanup", "alice-t1")[0], 0)
        self.assertFalse(branch.exists())
        self.assertEqual(tag.read_text().strip(), commit)
        self.assertEqual(self.wd("task", "code-cleanup", "alice-t1")[0], 0)

    def test_unpushed_debug_code_marks_completion_record(self):
        import yaml

        manifest = Path(self.manifest("alice-t1-a"))
        doc = yaml.safe_load(manifest.read_text())
        doc["spec"]["template"]["spec"]["containers"][0]["env"] = [{"name": "NRP_CODE_URI", "value": ""}]
        manifest.write_text(yaml.safe_dump(doc))
        marker = "s3://braingeneersdev/debug/DONE"
        stages = [{"id": "a", "job": "alice-t1-a", "manifest": str(manifest), "done_s3": [marker]}]
        self.assertEqual(self.add(stages=stages, code={"repo": str(self.repo), "dirs": ["job"]})[0], 0)
        rc, out = self.tool("alice-t1", "reship", "alice-t1-a", "--allow-unpushed")
        self.assertEqual(rc, 0, out)
        self.assertIn("DEBUG ONLY", out)
        self.run_pass()
        self.set_job("alice-t1-a", state="ok")
        (self.fake / "s3.json").write_text(json.dumps([marker]))
        self.run_pass()
        done = self.task()["stages"][0]["done_code"]
        self.assertEqual(done["NRP_CODE_PUSHED"], "false")
        self.assertEqual(done["NRP_CODE_DIRTY"], "true")
        self.assertIn("unpushed, debug only", self.wd("task", "show", "alice-t1")[1])

    def test_ship_archive_and_retired_configmap_command(self):
        self.assertEqual(self.add(code={"repo": str(self.repo), "subdir": "job"})[0], 0)
        clone = Path(self.task()["code"]["clone"])
        source = clone / "job"
        (source / "weights.pt").write_bytes(b"excluded")
        (source / "large.py").write_bytes(os.urandom(1024 * 1024))
        rc, out = self.tool("alice-t1", "ship", "alice-t1-bundle", "--from", "job")
        self.assertNotEqual(rc, 0)
        self.assertIn("no push remote", out)
        self.assertFalse((self.fake / "uploads.log").exists())
        rc, out = self.tool("alice-t1", "ship", "alice-t1-bundle", "--from", "job", "--allow-unpushed", "--add", "job/large.py")
        self.assertEqual(rc, 0, out)
        uri = out.splitlines()[0]
        self.assertRegex(uri, r"^s3://braingeneerscache/nrp-monitor/code/[^/]+/[0-9a-f]{64}\.tgz$")
        self.assertIn('s3 cp "$NRP_CODE_URI"', out)
        self.assertIn("DEBUG ONLY", out)
        record = self.task()["code_bundles"]["alice-t1-bundle"]
        self.assertEqual(record["NRP_CODE_PUSHED"], "false")
        self.assertEqual(record["NRP_CODE_DIRTY"], "true")
        self.assertIn("tar -xzf", out)
        stored = self.fake / "store" / hashlib.md5(uri.encode()).hexdigest()
        self.assertGreater(stored.stat().st_size, 900 * 1024)
        with tarfile.open(stored) as bundle:
            names = set(bundle.getnames())
            self.assertEqual(names, {"job/run.py", "job/large.py"})
            self.assertFalse(any("weights.pt" in name for name in names))
        work = self.tmp / "work"
        work.mkdir()
        snippet = out[out.index("code_dir=$(mktemp"):]
        snippet = snippet.replace("/work", str(work)).replace("YOUR_JOB_COMMAND", "python3 job/run.py")
        # The fixture starts with a typo. Verify the shell ran the extracted script.
        if not shutil.which("sha256sum", path=self.env["PATH"]):
            snippet = snippet.replace("sha256sum -c -", "shasum -a 256 -c -")
        result = subprocess.run(["sh", "-c", snippet], env=dict(self.env, **record), capture_output=True, text=True, timeout=30)
        self.assertIn("KeyError: 'sise'", result.stderr)
        self.assertEqual(next(work.glob("nrp-code.*/job/run.py")).read_bytes(), (source / "run.py").read_bytes())
        self.assertIn("shipped code alice-t1-bundle", json.dumps(self.task()))
        with (source / "large.py").open("wb") as f:
            f.truncate(129 * 1024 * 1024)
        rc, out = self.tool("alice-t1", "ship", "alice-t1-oversized", "--allow-unpushed")
        self.assertNotEqual(rc, 0)
        self.assertIn("exceeds 128 MiB", out)
        self.assertIn("inside the clone", self.tool("alice-t1", "ship", "alice-t1-bundle", "--from", "..")[1])
        rc, out = self.tool("", "configmap", "alice-t1-bundle")
        self.assertNotEqual(rc, 0)
        self.assertEqual(out, "Code bundles in ConfigMaps are banned on NRP. Use nrp-task ship.")
        self.assertEqual(len((self.fake / "uploads.log").read_text().splitlines()), 1)
        self.assertNotIn("create configmap", (self.fake / "kubectl.log").read_text() if (self.fake / "kubectl.log").exists() else "")

    def test_configmap_guard_checks_archive_keys_and_combined_size(self):
        manifest = Path(self.manifest("alice-t1-a"))
        original = manifest.read_text()
        stage = dict(id="a", job="alice-t1-a", manifest=str(manifest), done_s3=["s3://braingeneersdev/t/done"])
        cm = dict(kind="ConfigMap", apiVersion="v1", metadata={"name": "bad-bundle"})
        cases = [{"binaryData": {"code" + suffix: "YQ=="}} for suffix in (".tgz", ".tar", ".tar.gz", ".zip")]
        cases.append({"data": {"text": "x" * 9000}, "binaryData": {"blob": "YQ==" * 2000}})
        for fields in cases:
            with self.subTest(fields=list(fields)):
                manifest.write_text(original + "\n---\n" + json.dumps(dict(cm, **fields)))
                rc, _, err = self.add(stages=[stage])
                self.assertNotEqual(rc, 0)
                self.assertIn("ConfigMap bad-bundle", err)
                self.assertIn("nrp-task ship", err)
        manifest.write_text(original)
        self.assertEqual(self.add(stages=[stage])[0], 0)
        registered = Path(self.task()["stages"][0]["manifest"])
        registered.write_text(original + "\n---\n" + json.dumps(dict(cm, **cases[-1])))
        rc, out = self.tool("alice-t1", "submit", "alice-t1-a", "--reason", "test guard")
        self.assertNotEqual(rc, 0)
        self.assertIn("ConfigMap bad-bundle", out)
        self.assertIn("nrp-task ship", out)
        self.assertFalse((self.fake / "applied.log").exists())

    def test_existing_code_configmap_volume_still_submits(self):
        import yaml
        manifest = Path(self.manifest("alice-t1-a"))
        doc = yaml.safe_load(manifest.read_text())
        pod = doc["spec"]["template"]["spec"]
        pod["volumes"] = [{"name": "code", "configMap": {"name": "old-code-bundle", "items": [{"key": "code.tgz", "path": "code.tgz"}]}}]
        pod["containers"][0]["volumeMounts"] = [{"name": "code", "mountPath": "/code"}]
        manifest.write_text(json.dumps(doc))
        stage = dict(id="a", job="alice-t1-a", manifest=str(manifest), done_s3=["s3://braingeneersdev/t/done"])
        self.assertEqual(self.add(stages=[stage])[0], 0)
        self.run_pass()
        self.assertIn("old-code-bundle", (self.fake / "applied.log").read_text())

    def test_namespace_configmap_scan_paginates_and_reports_ten_largest_hourly(self):
        cluster = self.fake / "cluster.json"
        configmaps = [{"metadata": {"name": ("bundle-%02d-" % i) + "x" * 54},
                       "data": {"text": "x" * (80000 + i * 1000)}} for i in range(51)]
        cluster.write_text(json.dumps({"jobs": {}, "configmaps": configmaps}))
        self.run_pass()
        self.run_pass()
        calls = [line for line in (self.fake / "kubectl.log").read_text().splitlines() if "/configmaps?" in line]
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(line.startswith("get --raw ") and "limit=50" in line for line in calls))
        self.assertIn("continue=50%2B", calls[-1])
        total = sum(len(json.dumps(cm, separators=(",", ":")).encode()) for cm in configmaps)
        rc, out, err = self.wd("digest")
        self.assertEqual(rc, 0, err)
        self.assertIn("51 ConfigMaps totaling %d serialized JSON bytes" % total, out)
        for cm in configmaps[-10:]:
            self.assertIn(cm["metadata"]["name"], out)
        self.assertNotIn(configmaps[-11]["metadata"]["name"], out)

    def test_retry_cap_enforced_in_submit(self):
        self.add(max_retries=1)
        self.run_pass()
        self.set_job("alice-t1-a", state="FAILED", term={"reason": "OOMKilled", "exitCode": 137})
        self.plan({"cmds": [["nrp-task", "submit", "alice-t1-a", "--reason", "alice-r1"]], "result": "RESUBMITTED"})
        self.run_pass()
        self.set_job("alice-t1-a", state="FAILED", term={"reason": "Error", "exitCode": 1}, log="KeyError: y")
        self.run_pass()                                                   # cap 1 used -> escalate without agent
        self.assertEqual(self.task()["status"], "NEEDS_OWNER")
        self.assertIn("retry cap", self.task()["reason"])

    def test_blocked_submit_waits_silently_then_goes_on(self):
        self.add()
        (self.fake / "apply_block").write_text("1")
        self.run_pass()
        self.assertEqual(self.task()["status"], "blocked")
        self.run_pass()
        self.assertEqual(len(self.pushes()), 1)                              # the account RED ALERT, once
        self.assertIn("NRP RED ALERT", self.pushes()[0])
        (self.fake / "apply_block").unlink()
        self.run_pass()                                                      # probe not due yet: still held
        self.assertNotIn("alice-t1-a", self.cl())
        ra = self.state / "red_alert.json"
        ra.write_text(json.dumps(dict(json.loads(ra.read_text()), probed={})))
        self.run_pass()                                                      # the probe passes: cleared, the held submit goes
        self.assertIn("alice-t1-a", self.cl())
        self.assertEqual(self.task()["status"], "running")

    def test_resume_after_hunter(self):
        self.add(mode="watch")
        self.run_pass()
        self.set_job("alice-t1-a", state="FAILED", term={"reason": "OOMKilled", "exitCode": 137})
        self.run_pass()
        rc, out, err = self.wd("task", "resume", "alice-t1", "--note", "raised memory by hand")
        self.assertEqual(rc, 0, err)
        self.run_pass()
        self.assertEqual(self.cl()["alice-t1-a"]["state"], "running")
        self.assertEqual(self.task()["status"], "running")
        self.assertIn("the next pass resubmits", out)

    # ---- problem 11: a same-name Job must never leave a stage pending without a reason
    def _failed_then_resumed(self, **add_kw):
        """A watch-mode task whose only stage failed and was resumed: the stage is pending (attempt 2), the Failed Job still stands."""
        self.add(mode="watch", **add_kw)
        self.run_pass()
        self.set_job("alice-t1-a", state="FAILED", term={"reason": "Error", "exitCode": 1}, log="KeyError: x")
        self.run_pass()
        self.assertEqual(self.task()["stages"][0]["state"], "failed")
        rc, out, err = self.wd("task", "resume", "alice-t1", "--decide", "resubmit", "--note", "again")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.task()["stages"][0]["state"], "pending")
        self.assertIn("alice-t1-a", self.cl())

    def kubectl_log(self):
        p = self.fake / "kubectl.log"
        return p.read_text().splitlines() if p.exists() else []

    def test_resubmit_deletes_own_terminal_job_then_submits(self):
        self._failed_then_resumed()
        self.run_pass()
        t = self.task()
        self.assertEqual((t["stages"][0]["state"], t["stages"][0]["attempt"]), ("running", 2))
        self.assertEqual((self.fake / "deleted.log").read_text().split(), ["alice-t1-a"])
        self.assertEqual(self.cl()["alice-t1-a"]["state"], "running")                      # the new attempt, not the Failed one
        self.assertNotIn("job_wait", t["stages"][0])
        deleted = [e for e in t["events"] if "deleted old Failed Job alice-t1-a (attempt 1" in e]
        self.assertEqual(len(deleted), 1, t["events"])
        self.assertIn("alice-t1-a-a1.txt", deleted[0])
        self.assertIn("deleted old Failed Job alice-t1-a", (self.state / "monitor.log").read_text())
        self.assertTrue(any("submitted alice-t1-a (attempt 2)" in e for e in t["events"]))

    def test_logs_and_evidence_are_saved_before_the_old_job_is_deleted(self):
        self._failed_then_resumed()
        log = self.state / "tasks/alice-t1/logs/alice-t1-a-a1.txt"
        self.assertTrue(log.exists())
        log.unlink()                                                    # the monitor has not saved attempt 1 yet
        (self.fake / "kubectl.log").write_text("")
        self.run_pass()
        self.assertEqual((self.fake / "deleted.log").read_text().split(), ["alice-t1-a"])
        self.assertTrue(log.exists(), "attempt 1's log was saved before the Job was deleted")
        self.assertEqual(log.read_text().splitlines()[0], "nrp-monitor-archive-format: 2")
        self.assertIn("attempt 1", log.read_text().splitlines()[1])
        self.assertFalse((self.state / "tasks/alice-t1/logs/alice-t1-a-a2.txt").exists(), "the old Job's logs are not filed under attempt 2")
        calls = self.kubectl_log()
        saved = next(i for i, c in enumerate(calls) if " logs job/alice-t1-a" in c)
        deleted = next(i for i, c in enumerate(calls) if " delete --raw" in c)
        self.assertLess(saved, deleted)

    def test_resubmit_waits_with_a_reason_while_the_old_job_is_running(self):
        self._failed_then_resumed()
        self.set_job("alice-t1-a", state="running")
        self.run_pass()
        t = self.task()
        reason = "waiting: Job alice-t1-a still exists (running)"
        self.assertEqual(t["stages"][0]["state"], "pending")
        self.assertEqual(t["stages"][0]["job_wait"], reason)
        self.assertFalse((self.fake / "deleted.log").exists(), "a running Job is never deleted")
        self.assertEqual(t["status"], "running", "waiting does not fail the task")
        self.assertIsNone(t.get("failure"))
        self.run_pass()                                                 # logged once per change, not once per pass
        events = [e for e in self.task()["events"] if reason in e]
        self.assertEqual(len(events), 1, events)
        self.assertEqual((self.state / "monitor.log").read_text().count(reason), 1)
        rc, out, _ = self.wd("task", "show", "alice-t1")
        self.assertIn("pending because: " + reason, out)
        self.assertIn("waiting for Job", out)
        rc, out, _ = self.wd("status")
        self.assertIn(reason, out)
        self.set_job("alice-t1-a", state="FAILED", term={"reason": "Error", "exitCode": 1})   # it ends: the wait resolves by itself
        self.run_pass()
        t = self.task()
        self.assertEqual((t["stages"][0]["state"], t["stages"][0]["attempt"]), ("running", 2))
        self.assertNotIn("job_wait", t["stages"][0])

    # ---- problem 12: reship in a task that reuses another task's bundle
    def _no_clone_task_with_pins(self, uri="s3://braingeneerscache/nrp-monitor/code/alice/" + "e" * 64 + ".tgz", sha="e" * 64, commit="0257a6fb" + "0" * 32):
        import yaml
        self.add()
        man = self.task()["stages"][0]["manifest"]
        doc = yaml.safe_load(Path(man).read_text())
        doc["spec"]["template"]["spec"]["containers"][0]["env"] = [
            {"name": "NRP_CODE_URI", "value": uri}, {"name": "NRP_CODE_SHA256", "value": sha}, {"name": "NRP_CODE_COMMIT", "value": commit}]
        Path(man).write_text(yaml.safe_dump(doc))
        self.assertIsNone(self.task().get("code"))

    def test_reship_in_a_task_without_a_clone_but_with_literal_pins_says_it_is_not_needed(self):
        self._no_clone_task_with_pins()
        rc, out = self.tool("alice-t1", "reship", "alice-t1-a")
        self.assertEqual(rc, 0, out)
        self.assertIn("reship is not needed for Job alice-t1-a", out)
        self.assertIn("already literal", out)
        self.assertIn("from bundle s3://braingeneerscache/nrp-monitor/code/alice/" + "e" * 64 + ".tgz", out)
        self.assertFalse((self.fake / "applied.log").exists())

    def test_reship_in_a_task_without_a_clone_and_with_empty_pins_still_refuses_and_says_what_to_do(self):
        self._no_clone_task_with_pins(uri="", sha="", commit="")
        rc, out = self.tool("alice-t1", "reship", "alice-t1-a")
        self.assertNotEqual(rc, 0)
        self.assertIn("no code clone", out)
        self.assertIn("NRP_CODE_URI", out)
        self.assertNotIn("not needed", out)

    # ---- problem 13: `task add` fills the code pins itself; an unfilled pin is never submitted
    PIN_NAMES = ("NRP_CODE_URI", "NRP_CODE_SHA256", "NRP_CODE_COMMIT", "NRP_CODE_REMOTE", "NRP_CODE_BRANCH", "NRP_CODE_PUSHED",
                 "NRP_CODE_DIRTY", "NRP_CODE_DIRS")

    def _empty_pin_stage(self, job="alice-t1-a", sid="a", **pins):
        """A stage whose manifest declares the eight NRP_CODE_* pins empty (a template that waits for the reship), or filled from `pins`."""
        import yaml
        manifest = Path(self.manifest(job))
        doc = yaml.safe_load(manifest.read_text())
        doc["spec"]["template"]["spec"]["containers"][0]["env"] = [{"name": n, "value": pins.get(n, "")} for n in self.PIN_NAMES]
        manifest.write_text(yaml.safe_dump(doc))
        return {"id": sid, "job": job, "manifest": str(manifest), "done_s3": ["s3://braingeneersdev/alice/test/%s.txt" % sid]}

    def _pins(self, n="alice-t1", stage=0):
        import yaml
        doc = yaml.safe_load(Path(self.task(n)["stages"][stage]["manifest"]).read_text())
        return {e["name"]: e["value"] for e in doc["spec"]["template"]["spec"]["containers"][0]["env"]}

    def _add_pin_task(self, remote=True, stages=1, **kw):
        if remote:
            upstream = self.tmp / "upstream.git"
            subprocess.run(["git", "init", "--bare", "-q", str(upstream)], check=True)
            subprocess.run(["git", "-C", str(self.repo), "remote", "add", "origin", str(upstream)], check=True)
        ids = "abcdefgh"[:stages]
        return self.add(stages=[self._empty_pin_stage("alice-t1-" + i, i) for i in ids], code={"repo": str(self.repo), "subdir": "job", "dirs": ["job"],
                                                                "bundle_prefix": "s3://test-cache/code", "branch_prefix": "test-tasks"}, **kw)

    def test_task_add_fills_the_code_pins_before_it_returns(self):
        rc, out, err = self._add_pin_task()
        self.assertEqual(rc, 0, err)
        self.assertIn("reshipped alice-t1-a at task add", out)
        pins = self._pins()
        self.assertTrue(all(pins[n] for n in ("NRP_CODE_URI", "NRP_CODE_SHA256", "NRP_CODE_COMMIT", "NRP_CODE_REMOTE", "NRP_CODE_BRANCH", "NRP_CODE_DIRS")), pins)
        self.assertEqual(pins["NRP_CODE_URI"], "s3://test-cache/code/%s.tgz" % pins["NRP_CODE_SHA256"])
        self.assertIn("reshipped code for alice-t1-a", json.dumps(self.task()["events"]))
        self.assertEqual(self.task()["stages"][0]["state"], "pending")
        self.run_pass()                                              # nobody ran `nrp-task reship`: the first pass submits the filled pins
        self.assertEqual(self.task()["stages"][0]["state"], "running")
        applied = (self.fake / "applied.log").read_text()
        self.assertIn(pins["NRP_CODE_SHA256"], applied)
        self.assertNotIn("value: ''", applied)

    def test_task_add_fills_the_pins_of_every_stage_not_just_the_first(self):
        rc, out, err = self._add_pin_task(stages=4)
        self.assertEqual(rc, 0, err)
        for job in ("alice-t1-a", "alice-t1-b", "alice-t1-c", "alice-t1-d"):
            self.assertIn("reshipped %s at task add" % job, out)
            self.assertIn("reshipped code for %s" % job, json.dumps(self.task()["events"]))
        for i in range(4):
            pins = self._pins(stage=i)
            self.assertTrue(all(pins[n] for n in self.PIN_NAMES), (i, pins))
            self.assertEqual(pins["NRP_CODE_URI"], "s3://test-cache/code/%s.tgz" % pins["NRP_CODE_SHA256"])
        self.run_pass()
        self.assertEqual([s["state"] for s in self.task()["stages"]], ["running"] * 4)
        self.assertNotIn("value: ''", (self.fake / "applied.log").read_text())

    def test_the_reship_hold_names_every_stage_with_unfilled_pins_and_one_command_fills_them_all(self):
        rc, out, err = self._add_pin_task(remote=False, stages=3)       # no push remote: every reship at add fails
        self.assertEqual(rc, 0, err)
        self.assertIn("nrp-task reship --all", err)
        self.run_pass()
        t = self.task()
        self.assertEqual([s["state"] for s in t["stages"]], ["pending"] * 3)
        for s in t["stages"]:
            reason = s["reship_wait"]
            self.assertIn("3 stages of this task have unfilled code pins", reason)
            for job in ("alice-t1-a", "alice-t1-b", "alice-t1-c"):
                self.assertIn(job, reason)
            self.assertIn("NRP_TASK=alice-t1 nrp-task reship --all", reason)
        shown = self.wd("task", "show", "alice-t1")[1]
        self.assertIn("alice-t1-c", shown.split("pending because:", 1)[1])
        self.assertIn("nrp-task reship --all", shown)
        rc, out = self.tool("alice-t1", "reship")                         # neither a JOB nor --all
        self.assertEqual(rc, 1, out)
        self.assertIn("--all", out)
        rc, out = self.tool("alice-t1", "reship", "--all", "--allow-unpushed")
        self.assertEqual(rc, 0, out)
        self.assertIn("reship --all: 3 of 3 stage(s) filled", out)
        for i in range(3):
            self.assertTrue(self._pins(stage=i)["NRP_CODE_SHA256"])
        rc, out = self.tool("alice-t1", "reship", "--all")                 # nothing left to do
        self.assertEqual(rc, 0, out)
        self.assertIn("nothing to reship", out)
        self.run_pass()
        self.assertEqual([s["state"] for s in self.task()["stages"]], ["running"] * 3)
        self.assertNotIn("reship_wait", self.task()["stages"][0])

    def test_a_failed_reship_at_task_add_is_said_and_the_stage_stays_held_with_the_reason(self):
        rc, out, err = self._add_pin_task(remote=False)               # no push remote: the reship cannot publish
        self.assertEqual(rc, 0, err)
        self.assertIn("reship FAILED for alice-t1-a at task add", err)
        self.assertIn("code pins not yet filled (reship pending)", err)
        self.assertEqual(self._pins()["NRP_CODE_SHA256"], "")
        self.assertIn("reship at task add FAILED for alice-t1-a", json.dumps(self.task()["events"]))
        for _ in range(2):
            self.run_pass()
        t = self.task()
        self.assertEqual(t["stages"][0]["state"], "pending")
        self.assertFalse((self.fake / "applied.log").exists())
        self.assertEqual(t["failure"], None)
        shown = self.wd("task", "show", "alice-t1")[1]
        self.assertIn("pending because: code pins not yet filled (reship pending)", shown)
        self.assertIn("nrp-task reship alice-t1-a", shown)
        rc, out = self.tool("alice-t1", "reship", "alice-t1-a", "--allow-unpushed")      # the manual reship then releases it
        self.assertEqual(rc, 0, out)
        self.run_pass()
        self.assertEqual(self.task()["stages"][0]["state"], "running")

    def test_no_submit_path_sends_an_unfilled_pin(self):
        self._add_pin_task(remote=False)
        self.run_pass()
        self.assertFalse((self.fake / "applied.log").exists())                           # the monitor's own first submit
        rc, out = self.tool("alice-t1", "submit", "alice-t1-a", "--reason", "x")         # `nrp-task submit`
        self.assertEqual(rc, 1, out)
        self.assertIn("code pins not yet filled (reship pending)", out)
        rc, out = self.tool("alice-t1", "restart", "--stage", "a", "--mem", "2Gi")       # restart / resize
        self.assertEqual(rc, 1, out)
        self.assertIn("code pins not yet filled (reship pending)", out)
        p = self.state / "tasks/alice-t1/task.json"                                      # a failed stage: retry, resubmit, OOM bump
        t = json.loads(p.read_text())
        t["stages"][0]["state"] = "failed"
        t["failure"] = {"stage": "a", "job": "alice-t1-a", "cls": "resources", "sig": "oom@512Mi", "detail": "OOMKilled", "ts": 1}
        t["status"] = "retrying"
        p.write_text(json.dumps(t))
        rc, out = self.tool("alice-t1", "submit", "alice-t1-a", "--reason", "retry")
        self.assertEqual(rc, 1, out)
        self.assertIn("code pins not yet filled (reship pending)", out)
        self.set_job("alice-t1-a", state="FAILED", term={"reason": "OOMKilled", "exitCode": 137})
        self.run_pass()                                                                  # Tier 0 / agents / decisions run in the pass
        self.assertFalse((self.fake / "applied.log").exists())
        self.assertFalse((self.fake / "deleted.log").exists())                         # the failed Job was not deleted for a resubmit that cannot go out

    def test_a_task_that_reuses_a_bundle_with_literal_pins_is_left_exactly_as_written_at_add(self):
        uri, sha = "s3://braingeneerscache/nrp-monitor/code/alice/" + "e" * 64 + ".tgz", "e" * 64
        stage = self._empty_pin_stage(NRP_CODE_URI=uri, NRP_CODE_SHA256=sha, NRP_CODE_COMMIT="0257a6fb" + "0" * 32, NRP_CODE_REMOTE="https://example.test/r.git",
                                      NRP_CODE_BRANCH="refs/heads/x", NRP_CODE_PUSHED="true", NRP_CODE_DIRTY="false", NRP_CODE_DIRS='["job"]')
        source = Path(stage["manifest"]).read_text()
        rc, out, err = self.add(stages=[stage])
        self.assertEqual(rc, 0, err)
        self.assertNotIn("reshipped", out)
        self.assertIsNone(self.task().get("code"))
        self.assertEqual(Path(self.task()["stages"][0]["manifest"]).read_text(), source)
        rc, out = self.tool("alice-t1", "reship", "alice-t1-a")
        self.assertEqual(rc, 0, out)
        self.assertIn("reship is not needed", out)

    def test_a_task_with_empty_pins_and_no_clone_keeps_the_refusal_and_submits_nothing(self):
        rc, out, err = self.add(stages=[self._empty_pin_stage()])
        self.assertEqual(rc, 0, err)
        self.assertNotIn("reshipped", out)
        self.run_pass()
        self.assertFalse((self.fake / "applied.log").exists())
        t = self.task()
        self.assertIn("code bundle refused", json.dumps(t["events"]))
        self.assertIn("this task has no code", json.dumps(t["events"]))

    def test_resubmit_never_deletes_a_job_that_is_not_ours(self):
        self.add(mode="watch")
        self.set_job("alice-t1-a", state="FAILED", term={"reason": "Error", "exitCode": 1})   # made by hand: the monitor never submitted this stage
        self.run_pass()
        t = self.task()
        reason = "waiting: Job alice-t1-a still exists (Failed)"
        self.assertEqual(t["stages"][0]["state"], "pending")
        self.assertTrue(t["stages"][0]["job_wait"].startswith(reason), t["stages"][0].get("job_wait"))
        self.assertIn("not provably this task's own", t["stages"][0]["job_wait"])
        self.assertFalse((self.fake / "deleted.log").exists())
        self.assertFalse((self.fake / "applied.log").exists())
        self.assertIn(reason, self.wd("task", "show", "alice-t1")[1])
        # a same-name Job made by hand AFTER the monitor's own Job was removed is not ours either
        self.set_job("alice-t1-a", state="FAILED", labels={}, created=time.time() + 3600)
        self.task_edit(lambda t: t["stages"][0].update(submitted=time.time() - 60, job_wait=None))
        self.run_pass()
        self.assertFalse((self.fake / "deleted.log").exists())
        self.assertIn("created at", self.task()["stages"][0]["job_wait"])

    def test_job_with_the_monitor_label_is_ours_even_without_a_recorded_submit(self):
        self.add(mode="watch")
        self.set_job("alice-t1-a", state="FAILED", term={"reason": "Error", "exitCode": 1}, labels={"nrp-monitor/owner": "alice"})
        self.run_pass()
        self.assertEqual((self.fake / "deleted.log").read_text().split(), ["alice-t1-a"])
        self.assertEqual(self.cl()["alice-t1-a"]["state"], "running")
        self.assertTrue(any("carries the monitor's nrp-monitor/owner label" in e for e in self.task()["events"]))

    def task_edit(self, fn):
        p = self.state / "tasks/alice-t1/task.json"
        t = json.loads(p.read_text())
        fn(t)
        p.write_text(json.dumps(t))

    def test_pending_stage_always_says_why(self):
        self.add(mode="watch", stages=[
            {"id": "a", "job": "alice-t1-a", "manifest": self.manifest("alice-t1-a"), "done_s3": ["s3://braingeneersdev/alice/test/t1/a.txt"]},
            {"id": "b", "job": "alice-t1-b", "manifest": self.manifest("alice-t1-b"), "done_s3": ["s3://braingeneersdev/alice/test/t1/b.txt"], "after": ["a"]}])
        t = self.task()
        self.assertIn("waiting for stage(s) a", __import__("nrp_monitor.state", fromlist=["x"]).stage_wait_reason(t, t["stages"][1]) if False else self.wd("task", "show", "alice-t1")[1])
        self.run_pass()
        self.set_job("alice-t1-a", state="FAILED", term={"reason": "Error", "exitCode": 1}, log="KeyError: x")
        self.run_pass()                                                  # a failed: the task is held, b is pending behind it
        out = self.wd("task", "show", "alice-t1")[1]
        self.assertIn("pending because: waiting for stage(s) a to finish", out)

    def test_resume_skip_says_skipped_not_resubmitted(self):
        self.add(mode="watch")
        self.run_pass()
        self.set_job("alice-t1-a", state="FAILED", term={"reason": "OOMKilled", "exitCode": 137})
        self.run_pass()
        sid = self.task()["stages"][0]["id"]
        rc, out, err = self.wd("task", "resume", "alice-t1", "--skip", sid, "--note", "outputs verified by hand")
        self.assertEqual(rc, 0, err)
        self.assertIn("skipped (marked done): %s" % sid, out)
        self.assertNotIn("resubmits", out)
        self.assertEqual(self.task()["stages"][0]["state"], "done")

    def test_vanished_job_without_outputs_is_infra(self):
        self.add()
        self.run_pass()
        c = json.loads((self.fake / "cluster.json").read_text())
        del c["jobs"]["alice-t1-a"]
        (self.fake / "cluster.json").write_text(json.dumps(c))
        self.age_submit()
        self.plan({"cmds": [["nrp-task", "submit", "alice-t1-a", "--reason", "vanished -> resubmit"]], "result": "RESUBMITTED"})
        self.run_pass()
        self.assertEqual(self.task()["attempts"][0]["cls"], "infra")
        self.assertIn("alice-t1-a", self.cl())

    # ---- problem 14: manifest paths, ramp warnings, excluded code paths, the handoff check
    def _add_from(self, cwd, name="alice-t1", **kw):
        """`task add` run from `cwd`, with the task file and its relative manifest written in self.tmp."""
        manifest = Path(self.manifest(name + "-a"))
        stages = [{"id": "a", "job": name + "-a", "manifest": manifest.name, "done_s3": ["s3://braingeneersdev/alice/test/a.txt"]}]
        kw.setdefault("origin", TEST_ORIGIN)
        f = self.tmp / (name + ".json")
        f.write_text(json.dumps(dict({"name": name, "goal": "test task " + name, "approved": "Sam 2026-11-05 in chat: go",
                                      "notes": "a fake task", "stages": stages}, **kw)))
        r = subprocess.run([str(self.bin / "nrp-monitor"), "task", "add", str(f)], capture_output=True, text=True, env=self.env,
                           timeout=120, cwd=cwd)
        return r.returncode, r.stdout.strip(), r.stderr.strip()

    def test_a_relative_manifest_resolves_beside_the_task_file_whatever_the_cwd(self):
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        rc, out, err = self._add_from(str(elsewhere))
        self.assertEqual(rc, 0, err + out)
        self.assertTrue(Path(self.task()["stages"][0]["manifest"]).is_file())

    def _ramp_stage(self, ramp, **extra):
        manifest = Path(self.manifest("alice-t1-a"))
        manifest.write_text(manifest.read_text().replace('command: ["python", "-c", "print(1)"]',
                            'command: ["python", "memory_peak.py", "--sizing", "--ramp-seconds", "%d", "--", "python", "-c", "print(1)"]' % ramp))
        return dict({"id": "a", "job": "alice-t1-a", "manifest": str(manifest), "done_s3": ["s3://braingeneersdev/alice/test/a.txt"]}, **extra)

    def test_task_add_warns_about_a_short_ramp_with_large_inputs_but_registers_the_task(self):
        rc, out, err = self.add(stages=[self._ramp_stage(120, input_gb=30)])
        self.assertEqual(rc, 0, err)
        self.assertIn("ramp 120 s (--ramp-seconds) is under 600 s and the declared input is large (30.0 GB per pod)", err)
        self.assertEqual(self.task()["stages"][0]["input_bytes"], 30 * 10**9)
        rc, out, err = self.add(name="alice-t2", stages=[dict(self._ramp_stage(120, input_gb=30), job="alice-t2-a", manifest=self.manifest("alice-t2-a"))])
        self.assertEqual(rc, 0, err)
        rc, out, err = self.add(name="alice-t3", stages=[dict(self._ramp_stage(120), job="alice-t3-a", manifest=self.manifest("alice-t3-a"))])
        self.assertNotIn("ramp 120", err)                                   # no declared input size: the large-input part is skipped

    def test_task_add_keeps_per_index_input_bytes_and_checks_the_work_unit(self):
        rc, out, err = self.add(stages=[self._ramp_stage(120, input_gb=[50, 50, 20])])
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.task()["stages"][0]["input_bytes"], [50 * 10**9, 50 * 10**9, 20 * 10**9])
        rc, out, err = self.add(name="alice-t2", stages=[dict(self._ramp_stage(120), job="alice-t2-a", manifest=self.manifest("alice-t2-a"),
                                                              input_gb=[50, 0])])
        self.assertNotEqual(rc, 0)
        self.assertIn("input_gb must be a positive number", err + out)
        sizing = {"canary": "a", "record": "s3://braingeneersdev/alice/test/rec.json", "input_tier": "t", "process_count": 1, "work_unit": "files"}
        rc, out, err = self.add(name="alice-t3", stages=[dict(self._ramp_stage(120), job="alice-t3-a", manifest=self.manifest("alice-t3-a"),
                                                              sizing=sizing)])
        self.assertNotEqual(rc, 0)
        self.assertIn("sizing.work_unit must be", err + out)

    def test_task_add_refuses_a_command_that_names_an_excluded_path_inside_the_checkout(self):
        (self.repo / "job" / "results" / "NUP").mkdir(parents=True)
        (self.repo / "job" / "results" / "NUP" / "pod.py").write_text("print(1)\n")
        (self.repo / "job" / "weights.pt").write_bytes(b"x")
        manifest = Path(self.manifest("alice-t1-a"))
        base = manifest.read_text()
        code = {"repo": str(self.repo), "subdir": "job"}
        for argv, word, rule in ((["python", "results/NUP/pod.py"], "results/NUP/pod.py", "`results`"),
                                 (["sh", "-c", "cd job && python results/NUP/pod.py --out results/new"], "results/NUP/pod.py", "`results`"),
                                 (["python", "run.py", "--weights=weights.pt"], "weights.pt", ".pt")):
            manifest.write_text(base.replace('["python", "-c", "print(1)"]', json.dumps(argv)))
            rc, out, err = self.add(stages=[{"id": "a", "job": "alice-t1-a", "manifest": str(manifest),
                                             "done_s3": ["s3://braingeneersdev/alice/test/a.txt"]}], code=code)
            self.assertNotEqual(rc, 0)
            self.assertIn("task refused", err + out)
            self.assertIn("references " + word, err + out)
            self.assertIn(rule, err + out)
            self.assertIn("code.subdir", err + out)
            self.assertFalse((self.state / "tasks" / "alice-t1").exists())          # nothing registered
        manifest.write_text(base.replace('["python", "-c", "print(1)"]', '["python", "run.py", "--out", "results/new", "--in", "s3://b/results/x.npz"]'))
        rc, out, err = self.add(stages=[{"id": "a", "job": "alice-t1-a", "manifest": str(manifest),
                                         "done_s3": ["s3://braingeneersdev/alice/test/a.txt"]}], code=code)
        self.assertEqual(rc, 0, err + out)                                           # an output path that does not exist, and a URI, are not references

    HANDOFF_TEXT = "## Registrar\n\n%s\n"

    def _handoff(self, body):
        p = self.tmp / "handoff.md"
        p.write_text(self.HANDOFF_TEXT % body)
        return str(p)

    def test_a_handoff_without_the_failure_paragraph_is_refused_before_anything_is_registered(self):
        body = ("We are extracting waveforms from raw NWB files for the P3 plan; each stage produces one npz per recording under the P3 prefix, "
                "the finished ones are reused on rerun, and nothing here should touch the P1 outputs or the stimulation guard.")
        rc, out, err = self.add(handoff=self._handoff(body))
        self.assertNotEqual(rc, 0)
        self.assertIn("task refused: the handoff does not say how failures are handled", err + out)
        self.assertIn("In the Registrar, say in your own words how failures are handled", err + out)
        self.assertFalse((self.state / "tasks" / "alice-t1").exists())
        self.assertEqual(self.cl(), {})
        rc, out, err = self.add(handoff=self._handoff(body + " Failures go to the monitor's subagents first; this chat is the last resort, "
                                                      "then the owner."))
        self.assertEqual(rc, 0, err + out)
        self.assertNotIn("does not say how failures are handled", err + out)
        self.assertTrue((self.state / "tasks" / "alice-t1" / "handoff.md").is_file())

    # ---------------------------------------------------------------- v2.1: WIP clone, GPU approval, pv3 reship
    def test_clone_carries_untracked_source_files(self):
        (self.repo / "job" / "new_mod.py").write_text("print('wip')\n")
        (self.repo / "job" / "blob.bin").write_bytes(b"x" * 10)
        (self.repo / "job" / "run.py").write_text("x = {'size': 1}\nprint(x['size'])\n")      # tracked, modified
        rc, out, err = self.add(code={"repo": str(self.repo), "subdir": "job"})
        self.assertEqual(rc, 0, err)
        clone = Path(self.task()["code"]["clone"])
        self.assertEqual((clone / "job" / "new_mod.py").read_text(), "print('wip')\n")
        self.assertIn("x['size']", (clone / "job" / "run.py").read_text())
        self.assertFalse((clone / "job" / "blob.bin").exists())
        self.assertIn("1 untracked source file(s)", err)
        self.assertIn("1 untracked file(s)", err)                   # blob.bin reported, not silent
        log = subprocess.run(["git", "log", "--oneline"], cwd=clone, capture_output=True, text=True).stdout
        self.assertNotIn("untracked source files at task add", log)

    def gpu_manifest(self, job):
        p = self.manifest(job)
        text = Path(p).read_text().replace("memory: 512Mi,", 'memory: 512Mi, nvidia.com/gpu: "1",')
        Path(p).write_text(text)
        return p

    def test_gpu_stage_needs_an_approval_date(self):
        st = {"id": "a", "job": "alice-t1-a", "manifest": self.gpu_manifest("alice-t1-a"), "done_s3": ["s3://braingeneersdev/t/a"]}
        rc, _, err = self.add(stages=[st])
        self.assertNotEqual(rc, 0)
        self.assertIn("gpu_ok_until", err)
        rc, _, err = self.add(stages=[dict(st, gpu_ok_until="2020-01-01")])
        self.assertIn("already past", err)
        rc, _, err = self.add(stages=[dict(st, gpu_ok_until="2999-01-01")])
        self.assertEqual(rc, 0, err)

    def test_gpu_retry_after_approval_day_escalates_once_without_agent(self):
        st = {"id": "a", "job": "alice-t1-a", "manifest": self.gpu_manifest("alice-t1-a"), "done_s3": ["s3://braingeneersdev/t/a"],
              "gpu_ok_until": "2026-11-06"}
        self.env["NRP_MONITOR_TODAY"] = "2026-11-06"
        self.assertEqual(self.add(stages=[st])[0], 0)
        self.run_pass()
        self.assertIn("alice-t1-a", self.cl())                            # approved day: submitted
        self.set_job("alice-t1-a", state="FAILED", term={"reason": "OOMKilled", "exitCode": 137})
        self.env["NRP_MONITOR_TODAY"] = "2026-11-07"                # the day after Sam's OK
        n = len(self.prompts())
        self.run_pass()
        self.run_pass()
        t = self.task()
        self.assertEqual(t["status"], "NEEDS_OWNER")
        self.assertIn("GPU APPROVAL", t["reason"])
        self.assertEqual(len(self.prompts()), n, "no fix agent for an unapproved GPU retry")
        self.assertEqual(len(self.pushes()), 1)
        rc, out, err = self.wd("task", "resume", "alice-t1", "--gpu-ok-until", "2026-11-08")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.task()["stages"][0]["gpu_ok_until"], "2026-11-08")

    def test_reship_points_spec_at_the_clones_code(self):
        # a pv3-shaped repo: predictor_v3/utils/jobs/codeship.py is the real module (stdlib only)
        real = HERE / "tests" / "fixtures" / "codeship_pv3.py"
        pkg = self.repo / "predictor_v3"
        (pkg / "utils" / "jobs").mkdir(parents=True)
        for d in (pkg, pkg / "utils", pkg / "utils" / "jobs"):
            (d / "__init__.py").write_text("")
        shutil.copy(real, pkg / "utils" / "jobs" / "codeship.py")
        (pkg / "job.py").write_text("print(1/0)\n")
        for c in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "pv3"]):
            subprocess.run(["git", *c], cwd=self.repo, check=True, capture_output=True)
        spec_uri = "s3://braingeneersdev/alice/test/pv3/jobs/alice-t1-a/spec.json"
        m = Path(self.manifest("alice-t1-a"))
        m.write_text(m.read_text().replace('["python", "-c", "print(1)"]', '["python", "-m", "e", "gate", "--spec", "%s"]' % spec_uri))
        self.env["NRP_TASK_PYTHON"] = sys.executable
        stage = {"id": "a", "job": "alice-t1-a", "manifest": str(m), "done_s3": ["s3://braingeneersdev/t/a"]}
        self.assertEqual(self.add(stages=[stage], code={"repo": str(self.repo), "subdir": "predictor_v3"})[0], 0)
        import hashlib
        old_uri = "s3://braingeneersdev/alice/test/pv3/code/0000000000000000.tgz"
        store = self.fake / "store"
        store.mkdir()
        (store / hashlib.md5(spec_uri.encode()).hexdigest()).write_text(json.dumps({"module": "m", "code": {"uri": old_uri, "sha256": "0" * 64}}))
        self.run_pass()
        rc, out = self.tool("alice-t1", "reship", "alice-t1-a")
        self.assertNotEqual(rc, 0)
        self.assertIn("still running", out)                          # a running Job is never reshipped
        self.set_job("alice-t1-a", state="FAILED")
        clone = self.task()["code"]["clone"]
        (Path(clone) / "predictor_v3" / "job.py").write_text("print(1)\n")        # the agent's fix
        self.tool("alice-t1", "commit", "fix div by zero")
        rc, out = self.tool("alice-t1", "reship", "alice-t1-a")
        self.assertEqual(rc, 0, out)
        self.assertIn("reshipped", out)
        spec = json.loads((store / hashlib.md5(spec_uri.encode()).hexdigest()).read_text())
        self.assertNotEqual(spec["code"]["sha256"], "0" * 64)
        self.assertEqual(spec["module"], "m")                       # rest of the spec untouched
        self.assertEqual(spec["code"]["uri"], "s3://braingeneersdev/alice/test/pv3/code/%s.tgz" % spec["code"]["sha256"][:16])
        self.assertTrue((store / hashlib.md5(spec["code"]["uri"].encode()).hexdigest()).exists())
        import io, tarfile
        tf = tarfile.open(fileobj=io.BytesIO((store / hashlib.md5(spec["code"]["uri"].encode()).hexdigest()).read_bytes()), mode="r:gz")
        self.assertEqual(tf.extractfile("predictor_v3/job.py").read(), b"print(1)\n")
        rc, out = self.tool("alice-t1", "reship", "alice-t1-a")                 # same code again: nothing to do
        self.assertIn("identical", out)

    def test_reship_refuses_job_without_s3_spec(self):
        self.add(code={"repo": str(self.repo), "subdir": "job"})
        self.set_job("alice-t1-a", state="FAILED")
        rc, out = self.tool("alice-t1", "reship", "alice-t1-a")
        self.assertNotEqual(rc, 0)
        self.assertIn("declare NRP_CODE_URI", out)

    def test_dry_run_changes_nothing(self):
        self.add()
        before = (self.state / "tasks/alice-t1/task.json").read_text()
        rc, out, err = self.wd("run", "--dry-run", "--tasks-only")
        self.assertEqual(rc, 0, err)
        self.assertIn("would submit stage a", out)
        self.assertEqual(before, (self.state / "tasks/alice-t1/task.json").read_text())
        self.assertEqual(self.cl(), {})

    # ---------------------------------------------------------------- after_s3 gate (T71d)
    GATE = "s3://braingeneersdev/alice/test/upstream/done.json"

    def gated(self, extra=None, **kw):
        stages = [{"id": "g", "job": "alice-t1-g", "manifest": self.manifest("alice-t1-g"), "after_s3": [self.GATE],
                   "done_s3": ["s3://braingeneersdev/t/g.txt"]}] + (extra or [])
        return self.add(stages=stages, **kw)

    def test_after_s3_validation(self):
        base = {"id": "a", "job": "alice-t1-a", "manifest": self.manifest("alice-t1-a"), "done_s3": ["s3://braingeneersdev/t/a.txt"]}
        for bad in ("s3://braingeneersdev/x", ["not-a-uri"], ["s3://braingeneersdev/"], [3]):
            rc, _, err = self.add(stages=[dict(base, after_s3=bad)])
            self.assertNotEqual(rc, 0, bad)
            self.assertIn("after_s3", err)
        rc, _, err = self.add(stages=[dict(base, after_s3=["s3://nosuchbucket/k/done.json"])])
        self.assertIn("bucket nosuchbucket", err)
        rc, _, err = self.add(stages=[dict(base, after_s3=base["done_s3"])])
        self.assertIn("repeats one of the stage's own done_s3", err)
        self.assertEqual(self.add(stages=[dict(base, after_s3=[self.GATE])])[0], 0)
        self.assertEqual(self.task()["stages"][0]["after_s3"], [self.GATE])

    def test_after_s3_keeps_stage_pending_until_every_key_exists(self):
        two = "s3://braingeneersdev/alice/test/upstream/second.json"
        stages = [{"id": "g", "job": "alice-t1-g", "manifest": self.manifest("alice-t1-g"), "after_s3": [self.GATE, two],
                   "done_s3": ["s3://braingeneersdev/t/g.txt"]}]
        self.assertEqual(self.add(stages=stages)[0], 0)
        for _ in range(2):                                      # passes with nothing there: nothing submitted, silent
            self.run_pass()
            self.assertEqual(self.cl(), {})
        self.assertEqual(self.task()["stages"][0]["state"], "pending")
        rc, out, _ = self.wd("task", "show", "alice-t1")
        self.assertIn("waiting-on %s" % self.GATE, out)
        self.assertIn("waiting-on %s" % two, out)
        self.assertEqual(self.pushes(), [])
        self.assertEqual(self.prompts(), [])
        (self.fake / "s3.json").write_text(json.dumps([self.GATE]))      # only one of the two keys
        self.run_pass()
        self.assertEqual(self.cl(), {})
        out = self.wd("task", "show", "alice-t1")[1]
        self.assertIn("waiting-on %s" % two, out)
        self.assertNotIn("waiting-on %s" % self.GATE, out)
        (self.fake / "s3.json").write_text(json.dumps([self.GATE, two]))
        self.run_pass()
        self.assertIn("alice-t1-g", self.cl(), "submitted on the first pass after the last key appeared")
        self.assertEqual(self.task()["stages"][0]["state"], "running")
        self.assertTrue(any("every after_s3 key exists" in e for e in self.task()["events"]))

    def test_after_s3_waiting_stage_does_not_block_other_stages(self):
        free = {"id": "f", "job": "alice-t1-f", "manifest": self.manifest("alice-t1-f"), "done_s3": ["s3://braingeneersdev/t/f.txt"]}
        self.assertEqual(self.gated(extra=[free])[0], 0)
        self.run_pass()
        self.assertIn("alice-t1-f", self.cl())
        self.assertNotIn("alice-t1-g", self.cl())

    def test_after_s3_combines_with_after(self):
        stages = [{"id": "a", "job": "alice-t1-a", "manifest": self.manifest("alice-t1-a"), "done_s3": ["s3://braingeneersdev/t/a.txt"]},
                  {"id": "b", "job": "alice-t1-b", "manifest": self.manifest("alice-t1-b"), "after": ["a"], "after_s3": [self.GATE],
                   "done_s3": ["s3://braingeneersdev/t/b.txt"]}]
        self.assertEqual(self.add(stages=stages)[0], 0)
        (self.fake / "s3.json").write_text(json.dumps([self.GATE]))      # the key is there but stage a is not done
        self.run_pass()
        self.assertIn("alice-t1-a", self.cl())
        self.assertNotIn("alice-t1-b", self.cl())
        self.set_job("alice-t1-a", state="ok")
        (self.fake / "s3.json").write_text(json.dumps([self.GATE, "s3://braingeneersdev/t/a.txt"]))
        self.run_pass()
        self.assertIn("alice-t1-b", self.cl())

    def test_after_s3_dry_run_says_waiting_and_changes_nothing(self):
        self.gated()
        before = (self.state / "tasks/alice-t1/task.json").read_text()
        rc, out, err = self.wd("run", "--dry-run", "--tasks-only")
        self.assertEqual(rc, 0, err)
        self.assertIn("waits on %s" % self.GATE, out)
        self.assertNotIn("would submit", out)
        self.assertEqual(before, (self.state / "tasks/alice-t1/task.json").read_text())
        (self.fake / "s3.json").write_text(json.dumps([self.GATE]))
        self.assertIn("would submit stage g", self.wd("run", "--dry-run", "--tasks-only")[1])
        self.assertEqual(self.cl(), {})

    def test_stage_without_after_s3_is_unchanged(self):
        self.add()
        self.assertNotIn("after_s3", self.task()["stages"][0])
        self.run_pass()
        self.assertIn("alice-t1-a", self.cl())


if __name__ == "__main__":
    unittest.main(verbosity=1)
