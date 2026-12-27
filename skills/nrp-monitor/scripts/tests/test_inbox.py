"""The per-thread inbox for T3 chats: one pending bell, alerts checked when read, nothing lost. Fake T3, scratch state, no network."""
import contextlib
import json
import os
import subprocess
import sys
import threading
import types
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from test_agent_runners import load_module

HERE = Path(__file__).resolve().parent
HOOK = HERE.parent / "nrp-inbox-hook"
A, B = "thread-a", "thread-b"


class FakeT3:
    """T3's `thread send` (always queues behind a running turn) and `thread show`."""
    def __init__(self, wake):
        self.wake, self.down, self.after_send, self.show_down = wake, False, None, False
        self.active, self.queue, self.runs, self.sent = {}, {}, Counter(), []

    def __call__(self, args, text=""):
        thread = args[1]
        if self.down or (args[0] == "show" and self.show_down):
            raise self.wake.WakeError("t3 unavailable (rc 1)")
        if args[0] == "show":
            return json.dumps({"thread": {"threadId": thread, "activeRunId": self.active.get(thread)}, "messages": []})
        self.runs[thread] += 1
        run = "run:thread:%s:ordinal:%d" % (thread, self.runs[thread])
        self.sent.append((thread, text))
        if self.active.get(thread):
            self.queue.setdefault(thread, []).append(run)
        else:
            self.active[thread] = run
        if self.after_send:
            raise self.after_send
        return json.dumps({"runId": run, "delivery": "queued"})

    def busy(self, thread):
        self.runs[thread] += 1
        self.active[thread] = "run:thread:%s:ordinal:%d" % (thread, self.runs[thread])

    def end_turn(self, thread):
        waiting = self.queue.get(thread) or []
        self.active[thread] = waiting.pop(0) if waiting else None

    def pending(self, thread):
        return len(self.queue.get(thread) or [])


@pytest.fixture
def m(tmp_path, monkeypatch):
    w = load_module(tmp_path / "state")
    mods = w._modules
    box, state = mods["inbox"], mods["state"]
    clock = [1_000_000.0]
    env = SimpleNamespace(w=w, box=box, state=state, wake=mods["wake"], clock=clock, pushes=[], pods={}, mods=mods)
    env.t3 = FakeT3(mods["wake"])
    monkeypatch.setattr(state, "now", lambda: clock[0])
    monkeypatch.setattr(state, "OWNER", dict(state.OWNER, t3_delivery="inbox"))
    monkeypatch.setattr(box, "_t3", env.t3)
    monkeypatch.setattr(mods["notify"], "push", lambda msg, key, dry=False, refs=None: env.pushes.append((key, msg)) or True)
    monkeypatch.setattr(mods["cluster"], "kubectl", lambda *a, **k: kubectl(env, a))
    monkeypatch.delenv("T3CODE_THREAD_ID", raising=False)
    monkeypatch.delenv("NRP_MONITOR_AGENT_ROLE", raising=False)
    return env


def kubectl(env, args):
    pod = env.pods.get(args[args.index("pod") + 1], "gone")
    if pod == "down":
        return subprocess.CompletedProcess(args, 1, "", "unreachable")
    doc = "" if pod == "gone" else json.dumps({"metadata": {"uid": pod}, "status": {"phase": "Running"}})
    return subprocess.CompletedProcess(args, 0, doc, "")


def task(env, name, thread=A, status="running", **kw):
    t = {"name": name, "label": name, "created": env.clock[0], "status": status, "namespace": "test", "mode": "auto",
         "origin": {"harness": "t3", "link": "t3-thread://v2/env/" + thread}, "attempts": [], "failure": None, "events": [], "max_retries": 4,
         "stages": [{"id": "a", "job": name + "-a", "state": "running", "submitted": 5, "after": [], "done_s3": []}]}
    t.update(kw)
    env.w.task_write(t)
    return t


def alert(env, name, kind="done", **extra):
    ids = []
    env.w.task_txn(name, lambda t: ids.append(env.w.queue_task_webhook(t, kind, **extra)))
    return ids[0]


def util(env, name, uid="u1"):
    env.pods[name + "-pod"] = uid
    return alert(env, name, "util_nrp", summary="low", observation={"stage": "a", "submitted": 5, "pod": name + "-pod", "uid": uid})


def deliver(env):
    env.w.process_task_webhooks(SimpleNamespace(dry_run=False), {})


def items(env, thread=A):
    return env.box.load(thread)["items"]


def ids(rows):
    return {i["event"]["event_id"] for i in rows}


# ---- replay of the night that led to this ------------------------------------------------------------------------------------

def replay(env, on_pass):
    night = json.loads((HERE / "fixtures/inbox_replay.json").read_text())
    start = env.clock[0]
    plan = env.w.plan_dir("p")
    plan.mkdir(parents=True)
    (plan / "header.json").write_text(json.dumps({"plan": "p", "wake": "task", "steps": [], "stops": []}))
    ledger = {}
    for n, t in night["tasks"].items():
        ledger.setdefault(t["step"], []).append({"task": n, "t": start})
    (plan / "state.json").write_text(json.dumps({"status": "running", "ledger": ledger, "events": []}))
    for n, t in night["tasks"].items():
        task(env, n, **({"on_done": {"plan": "p", "from_step": t["step"]}} if t["step"] else {}))
    env.t3.busy(A)
    steps = sorted([(e["queued_s"], 1, e) for e in night["alerts"]] + [(t["ended_s"], 0, n) for n, t in night["tasks"].items()]
                   + [(p, 2, None) for p in night["passes_s"]], key=lambda x: x[:2])
    made = {}
    for at, what, arg in steps:
        env.clock[0] = start + at
        if what == 0:
            t = env.w.task_load(arg)
            t["status"] = night["tasks"][arg]["final"]
            t["stages"][0]["state"] = "done"
            env.pods[arg + "-pod"] = "gone"
            env.w.task_write(t)
        elif what == 1:
            if arg["kind"] == "escalation":
                env.w.task_txn(arg["task"], lambda t: t.update(status="WITH_COORDINATOR", coordinator_since=env.clock[0]))
            made[util(env, arg["task"]) if arg["kind"] == "util_nrp" else alert(env, arg["task"], arg["kind"])] = arg["kind"]
        else:
            deliver(env)
            on_pass()
    env.clock[0] = start + night["busy_until_s"]
    return made


def test_replay_queues_one_message_and_accounts_for_all_24(m):
    waiting = []
    made = replay(m, lambda: waiting.append(m.t3.pending(A)))
    assert len(made) == 24 and Counter(made.values()) == {"done": 16, "util_nrp": 4, "escalation": 4}
    assert max(waiting) == 1 and len(m.t3.sent) == 1
    m.t3.end_turn(A)                                                # the busy turn ends, the bell's turn starts
    r = m.box.read(A, limit=100)
    assert ids(r["open"]) | ids(r["closed"]) == set(made) and not ids(r["open"]) & ids(r["closed"])
    assert all(i["why"] for i in r["closed"])
    kinds = Counter(i["kind"] for i in r["open"])
    assert kinds["done"] >= 14 and not kinds["util_nrp"] and not kinds["escalation"]      # every warning was over by then
    for i in r["open"]:
        assert m.box.resolve(A, i["event"]["event_id"], "coordinator", "checked")
    deliver(m)
    assert m.t3.pending(A) == 0 and len(m.t3.sent) == 1 and not m.box.open_items(m.box.load(A))


def test_replay_in_direct_mode_reproduces_the_19_message_pile(m, monkeypatch):
    m.state.OWNER["t3_delivery"] = "direct"
    monkeypatch.setitem(m.wake.WAKE_EXEC, "t3-cli", lambda target, text: m.t3(["send", target["session"], "-"], text) and None)
    replay(m, lambda: None)
    assert m.t3.pending(A) == 19
    assert not m.box.root().exists()


# ---- one bell ----------------------------------------------------------------------------------------------------------------

def test_overload_one_bell_urgent_first_nothing_lost(m):
    m.t3.busy(A)
    made = set()
    for n in range(30):
        task(m, "t%02d" % n)
        for k in range(3):
            made.add(alert(m, "t%02d" % n, "done", summary="result %d" % k))
    for k in range(20):                                             # more than ten from one task
        made.add(alert(m, "t00", "done", summary="more %d" % k))
    urgent = {util(m, "t%02d" % n) for n in range(5)}
    deliver(m)
    assert set(items(m)) == made | urgent                           # all in one pass, however many one task queued
    for _ in range(5):
        deliver(m)
        m.clock[0] += 300
    assert len(m.t3.sent) == 1 and set(items(m)) == made | urgent
    first = m.box.read(A, limit=20)
    assert ids(first["open"][:5]) == urgent and first["more"] == 95
    seen = ids(first["open"])
    while True:
        for i in m.box.read(A, limit=20)["open"]:
            seen.add(i["event"]["event_id"])
            m.box.resolve(A, i["event"]["event_id"], "coordinator", "ok")
        if not m.box.open_items(m.box.load(A)):
            break
    assert seen == made | urgent


def test_reading_mid_turn_never_stacks_a_second_bell_behind_the_queued_one(m):
    task(m, "t")
    m.t3.busy(A)
    for n in range(6):
        alert(m, "t", summary="r%d" % n)
        deliver(m)
        m.box.read(A)
        m.clock[0] += 900
    alert(m, "t", summary="last")
    deliver(m)
    assert m.t3.pending(A) == 1 and len(m.t3.sent) == 1
    m.t3.end_turn(A)                                                # the first bell's turn runs and reads
    assert m.box.read(A)["open"]
    alert(m, "t", summary="after")
    deliver(m)
    assert m.t3.pending(A) == 1 and len(m.t3.sent) == 2             # that bell was used up, so the new alert gets its own


def test_cancelled_bell_rings_again_only_when_idle_and_backs_off(m):
    task(m, "t")
    m.t3.busy(A)
    alert(m, "t")
    deliver(m)
    m.t3.queue[A].clear()                                           # someone cancels the queued message
    m.clock[0] += 3600
    deliver(m)
    assert len(m.t3.sent) == 1                                      # still busy: it cannot be told apart from a waiting bell
    m.t3.end_turn(A)
    deliver(m)
    assert len(m.t3.sent) == 2
    m.t3.end_turn(A)                                                # that turn ends without reading
    m.clock[0] += 700
    deliver(m)
    assert len(m.t3.sent) == 2                                      # second wait is twice as long
    m.clock[0] += 600
    deliver(m)
    assert len(m.t3.sent) == 3 and len(m.box.unread(m.box.load(A))) == 1


def test_offline_keeps_alerts_retries_and_uses_the_existing_owner_route_for_escalations(m):
    task(m, "t")
    m.w.task_txn("t", lambda t: t.update(status="WITH_COORDINATOR", coordinator_since=m.clock[0], reason="cannot fix"))
    alert(m, "t", "escalation", summary="help")
    task(m, "ok")
    alert(m, "ok")
    m.t3.down = True
    for _ in range(m.state.WAKE_MAX_TRIES - 1):
        deliver(m)
    assert not m.pushes and m.w.task_load("t")["status"] == "WITH_COORDINATOR"
    deliver(m)
    assert m.w.task_load("t")["status"] == "NEEDS_OWNER" and m.pushes
    assert len(m.box.unread(m.box.load(A))) == 2
    m.t3.down = False
    deliver(m)
    assert len(m.t3.sent) == 1 and m.box.load(A)["bell"]["fails"] == 0
    r = m.box.read(A)
    assert len(r["open"]) == 2                                      # an unanswered escalation stays open after the owner was told


def test_gpu_alarm_that_cannot_be_sent_reaches_the_owner_at_once(m):
    task(m, "t")
    alert(m, "t", "gpu_warning", summary="GPU pod p1 (Job j) idle")
    m.t3.down = True
    deliver(m)
    assert m.pushes and m.pushes[0][0].startswith("gpu-warn-undelivered:")


def test_timeout_and_crash_after_sending_do_not_send_twice(m):
    task(m, "t")
    m.t3.busy(A)
    alert(m, "t")
    m.t3.after_send = subprocess.TimeoutExpired("t3", 60)
    deliver(m)
    m.t3.after_send = None
    deliver(m)
    assert len(m.t3.sent) == 1 and m.t3.pending(A) == 1
    task(m, "u", thread=B)
    m.t3.busy(B)
    alert(m, "u")
    m.t3.after_send = KeyboardInterrupt()                           # the process dies right after T3 accepted the message
    with pytest.raises(KeyboardInterrupt):
        deliver(m)
    m.t3.after_send = None
    for _ in range(5):
        deliver(m)
        m.clock[0] += 300
    assert m.t3.pending(B) == 1 and len(m.box.unread(m.box.load(B))) == 1


def test_t3_that_cannot_show_the_thread_still_gets_a_late_repeat(m):
    task(m, "t")
    m.t3.busy(A)
    alert(m, "t")
    deliver(m)
    m.t3.show_down = True
    m.clock[0] += 5 * 3600
    deliver(m)
    assert len(m.t3.sent) == 1
    m.clock[0] += 3600
    deliver(m)
    assert len(m.t3.sent) == 2


def test_headless_fallback_gets_the_bell_when_t3_is_down(m, monkeypatch):
    task(m, "t", origin={"harness": "claude", "session": "11111111-2222-3333-4444-555555555555", "link": "t3-thread://v2/env/" + A})
    calls = []
    monkeypatch.setitem(m.wake.WAKE_EXEC, "claude", lambda target, text: calls.append((target["task"], text)) or {"result": "NEEDS YOU: approve"})
    alert(m, "t")
    m.t3.down = True
    deliver(m)
    assert calls and calls[0][0] == "t" and "--thread thread-a" in calls[0][1]
    assert m.pushes and "approve" in m.pushes[0][1]
    assert m.box.load(A)["bell"]["state"] == "sent"


# ---- checked when read -------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("change,why", [
    (lambda m: m.pods.update({"t-pod": "gone"}), "no longer exists"),
    (lambda m: m.pods.update({"t-pod": "u2"}), "replaced"),
    (lambda m: m.w.task_txn("t", lambda t: t["stages"][0].update(submitted=9)), "no longer running the observed submission"),
    (lambda m: m.w.task_txn("t", lambda t: t.update(status="cancelled")), "task is cancelled"),
])
def test_stale_warning_is_closed_with_its_reason_and_shown_once(m, change, why):
    task(m, "t")
    eid = util(m, "t")
    m.w.task_txn("t", lambda t: t["stages"][0].update(nrp_woken=eid))
    deliver(m)
    change(m)
    r = m.box.read(A)
    assert not r["open"] and why in r["closed"][0]["why"]
    assert why in " ".join(m.w.task_load("t")["events"])
    assert "nrp_woken" not in m.w.task_load("t")["stages"][0]       # a new pod may warn again
    assert not m.box.read(A)["closed"]
    assert items(m)[eid]["state"] == "closed" and items(m)[eid]["closed_by"] == "monitor"


def test_live_warning_stays_open_after_reading(m):
    task(m, "t")
    eid = util(m, "t")
    deliver(m)
    assert m.box.read(A)["open"][0]["verdict"] == "current"
    assert items(m)[eid]["state"] == "read"
    assert ids(m.box.read(A)["open"]) == {eid}


def test_unknown_never_closes_an_alert(m, monkeypatch):
    task(m, "t")
    util(m, "t")
    m.pods["t-pod"] = "down"
    alert(m, "t", "util_nrp", summary="names no pod")
    alert(m, "t", "red_alert", summary="refused")                   # no red_alert.json at all
    task(m, "lost")
    alert(m, "lost")
    deliver(m)
    (m.state.TASKS / "lost" / "task.json").write_text("{broken")
    r = m.box.read(A)
    assert len(r["open"]) == 4 and not r["closed"]
    assert {i["verdict"] for i in r["open"]} == {"unknown"} and all(i["reason"] for i in r["open"])
    monkeypatch.setattr(m.box, "_verify", lambda item: 1 / 0)       # a bug in the check is not evidence either
    assert {i["verdict"] for i in m.box.read(A)["open"]} == {"unknown"}


def test_escalation_red_alert_gpu_and_plan_checks(m):
    task(m, "t")
    m.w.task_txn("t", lambda t: t.update(status="WITH_COORDINATOR", coordinator_since=m.clock[0]))
    alert(m, "t", "escalation", summary="first")
    m.clock[0] += 60
    m.w.task_txn("t", lambda t: t.update(coordinator_since=m.clock[0]))
    second = alert(m, "t", "escalation", summary="second")
    m.state.RED_ALERT.write_text(json.dumps({"active": {"id": "x"}}))
    red = alert(m, "t", "red_alert", summary="refused")
    gpu = alert(m, "t", "gpu_warning", summary="URGENT, ACT NOW: GPU pod g1 (Job j) averaged only 5% GPU")
    m.pods["g1"] = "x"
    deliver(m)
    r = m.box.read(A)
    assert ids(r["open"]) == {second, red, gpu} and "newer escalation" in r["closed"][0]["why"]
    m.w.task_txn("t", lambda t: t.update(status="running"))
    m.state.RED_ALERT.write_text(json.dumps({"last": {}}))
    m.pods["g1"] = "gone"
    r = m.box.read(A)
    assert not r["open"] and len(r["closed"]) == 3


def test_gpu_pod_pattern_matches_the_text_the_monitor_writes(m):
    source = (HERE.parent / "nrp_monitor/legacy.py").read_text()
    line = next(l for l in source.splitlines() if "URGENT, ACT NOW: GPU pod" in l)
    assert m.box.GPU_POD_RE.search(line.replace("%s", "pod-1")).group(1) == "pod-1"


def test_alert_that_arrives_during_a_read_stays_unread(m, monkeypatch):
    task(m, "t")
    alert(m, "t", summary="old")
    deliver(m)
    real, late = m.box._verify, []

    def slow(item):
        if not late:
            late.append(alert(m, "t", summary="late"))
            m.box.take(m.w.task_load("t"), {"session": A})
        return real(item)
    monkeypatch.setattr(m.box, "_verify", slow)
    m.box.read(A)
    assert items(m)[late[0]]["state"] == "unread"


def test_done_alert_of_a_cancelled_task_is_kept_when_a_sibling_finished(m):
    plan = m.w.plan_dir("p")
    plan.mkdir(parents=True)
    (plan / "header.json").write_text(json.dumps({"plan": "p", "wake": "task", "steps": ["1"], "stops": []}))
    (plan / "state.json").write_text(json.dumps({"status": "running", "events": [], "ledger": {"1": [{"task": "x"}, {"task": "y"}]}}))
    od = {"plan": "p", "from_step": "1"}
    task(m, "x", status="cancelled", on_done=od)
    task(m, "y", status="done", on_done=od)
    eid = alert(m, "x", summary="step finished")
    deliver(m)
    assert ids(m.box.read(A)["open"]) == {eid}


# ---- resolving, threads, rollback, concurrency, damage -----------------------------------------------------------------------

def test_reading_and_resolving_are_separate_and_reviews_name_their_event(m, capsys):
    task(m, "t")
    one, two = util(m, "t"), alert(m, "t", summary="done")
    deliver(m)
    with pytest.raises(m.box.InboxError, match="not been read"):
        m.box.resolve(A, one, "coordinator", "x")
    assert not [r for r in m.w.cost_rows() if r["kind"] == "coordinator_result"]        # queued in T3 is not delivered
    m.box.read(A)
    m.box.read(A)
    assert Counter(r["event_id"] for r in m.w.cost_rows() if r["kind"] == "coordinator_result") == {one: 1, two: 1}
    a = SimpleNamespace(event=[one[:12], "zzzzzz"], thread=A, by="coordinator", why="resized")
    assert m.w.cmd_inbox_ack(a) == 1                                                    # one bad id fails, the good one still counts
    assert items(m)[one]["state"] == "closed" and items(m)[two]["state"] == "read"
    assert [r["wake_id"] for r in m.w.cost_rows() if r["kind"] == "wake_review"] == [one]
    m.w.cmd_wake_review(SimpleNamespace(name="t", event=two[:8], by="agent", why="fine"))
    assert items(m)[two]["state"] == "closed" and m.w.cost_rows()[-1]["wake_id"] == two


def test_wake_review_refuses_to_guess_between_several_wakes(m):
    task(m, "t")
    util(m, "t")
    alert(m, "t")
    with pytest.raises(SystemExit, match="--event"):
        m.w.cmd_wake_review(SimpleNamespace(name="t", event=None, by="rule", why="x"))
    with pytest.raises(SystemExit, match="none"):
        m.w.cmd_wake_review(SimpleNamespace(name="t", event="ffffffffffff-no", by="rule", why="x"))
    assert not [r for r in m.w.cost_rows() if r["kind"] == "wake_review"]


def test_threads_are_separate_and_alerts_follow_a_moved_task(m):
    task(m, "a1")
    task(m, "b1", thread=B)
    ea, eb = alert(m, "a1"), alert(m, "b1")
    deliver(m)
    assert set(items(m, A)) == {ea} and set(items(m, B)) == {eb} and {t for t, _ in m.t3.sent} == {A, B}
    m.box.read(A)
    m.box.read(B)
    with pytest.raises(m.box.InboxError):
        m.box.resolve(A, eb, "coordinator", "x")
    assert items(m, B)[eb]["state"] == "read"
    m.w.task_txn("a1", lambda t: t["origin"].update(link="t3-thread://v2/env/" + B))
    deliver(m)
    assert items(m, A)[ea]["state"] == "closed" and "moved" in items(m, A)[ea]["why"]
    assert items(m, B)[ea]["state"] == "unread"
    m.w.task_txn("a1", lambda t: t["origin"].update(link="t3-thread://v2/env/" + A))
    deliver(m)
    assert items(m, A)[ea]["state"] == "unread"
    assert items(m, B)[ea]["state"] == "closed"
    m.box.read(A)
    m.box.resolve(A, ea, "coordinator", "handled on return")
    m.box.put(A, [items(m, A)[ea]["event"]])
    assert items(m, A)[ea]["state"] == "closed"


def test_rollout_by_thread_and_rollback_drains_the_inbox(m, monkeypatch):
    direct = []
    monkeypatch.setitem(m.wake.WAKE_EXEC, "t3-cli", lambda target, text: direct.append((target["session"], text)))
    m.state.OWNER["t3_inbox_threads"] = [A]
    task(m, "a1")
    task(m, "b1", thread=B)
    ea = alert(m, "a1")
    eb = alert(m, "b1")
    m.t3.down = True
    deliver(m)
    assert [t for t, _ in direct] == [B] and "--event " + eb in direct[0][1] and set(items(m)) == {ea}
    m.state.OWNER["t3_delivery"] = "direct"                         # rollback while the bell is still undelivered
    m.t3.down = False
    alert(m, "a1", summary="new")
    deliver(m)
    assert [t for t, _ in direct] == [B, A] and len(m.t3.sent) == 1 and len(items(m)) == 1


@pytest.mark.parametrize("value", [None, "Inbox", True, 3])
def test_anything_but_inbox_means_direct(m, value):
    m.state.OWNER["t3_delivery"] = value
    assert not m.box.enabled(A)
    m.state.OWNER.update(t3_delivery="inbox", t3_inbox_threads="thread-a")               # not a list: nobody is opted in
    assert not m.box.enabled(A)


def test_damaged_inbox_is_kept_and_new_alerts_wait_in_the_task(m):
    task(m, "t")
    alert(m, "t")
    deliver(m)
    m.box.path(A).write_text("{half")
    late = alert(m, "t")
    task(m, "b1", thread=B)
    alert(m, "b1")
    deliver(m)
    assert m.box.path(A).read_text() == "{half"
    assert [e["event_id"] for e in m.w.task_load("t")["webhook_outbox"]] == [late]
    assert len(items(m, B)) == 1                                    # one damaged inbox does not stop another


def test_crash_between_inbox_and_outbox_does_not_duplicate(m, monkeypatch):
    task(m, "t")
    eid = alert(m, "t")
    real = m.state.task_txn
    monkeypatch.setattr(m.state, "task_txn", lambda n, f: (_ for _ in ()).throw(OSError("died")))
    deliver(m)
    monkeypatch.setattr(m.state, "task_txn", real)
    assert m.w.task_load("t")["webhook_outbox"]
    deliver(m)
    assert list(items(m)) == [eid] and not m.w.task_load("t")["webhook_outbox"]


def test_concurrent_writers_and_readers_lose_nothing(m):
    def add(k):
        for n in range(15):
            m.box.put(A, [{"task": "t", "event_type": "done", "event_id": "%d-%d-xxxxxx" % (k, n), "queued_at": 1.0}])
    task(m, "t")
    workers = [threading.Thread(target=add, args=(k,)) for k in range(4)] + [threading.Thread(target=lambda: [m.box.read(A) for _ in range(10)])]
    [t.start() for t in workers]
    [t.join() for t in workers]
    assert len(items(m)) == 60 and not list(m.box.root().glob("*.tmp"))


def test_old_closed_alerts_are_archived_not_deleted(m):
    task(m, "t")
    eid = alert(m, "t")
    deliver(m)
    m.box.read(A)
    m.box.resolve(A, eid, "coordinator", "ok")
    m.clock[0] += m.box.KEEP_CLOSED_S + 1
    alert(m, "t")
    deliver(m)
    assert eid not in items(m) and eid in m.box.path(A).with_suffix(".closed.jsonl").read_text()


# ---- urgent while busy -------------------------------------------------------------------------------------------------------

def test_owner_dm_is_off_unless_enabled(m):
    task(m, "t")
    util(m, "t")
    deliver(m)
    m.clock[0] += 86400
    for cfg in (None, {}, {"enabled": "true"}, {"util_nrp": 1}):
        m.state.OWNER["inbox_owner_dm"] = cfg
        deliver(m)
    assert not m.pushes


def test_owner_dm_once_at_the_limit_never_for_read_stale_or_routine(m):
    m.state.OWNER["inbox_owner_dm"] = {"enabled": True, "escalation": 5}
    m.t3.busy(A)
    for n in ("live", "over", "unsure", "routine"):
        task(m, n)
    live, over, unsure = util(m, "live"), util(m, "over"), util(m, "unsure")
    alert(m, "routine")
    deliver(m)
    m.pods.update({"over-pod": "gone", "unsure-pod": "down"})
    m.clock[0] += 14 * 60
    deliver(m)
    assert not m.pushes
    m.clock[0] += 60
    deliver(m)
    m.clock[0] += 3600
    deliver(m)
    assert sorted(k for k, _ in m.pushes) == sorted(["inbox-unread:" + live, "inbox-unread:" + unsure])
    assert "not verified" in next(t for k, t in m.pushes if unsure in k)
    assert items(m)[over]["state"] == "closed" and items(m)[live]["state"] == "unread"
    task(m, "seen")
    util(m, "seen")
    deliver(m)
    m.box.read(A, limit=100)
    m.clock[0] += 3600
    deliver(m)
    assert len(m.pushes) == 2


def hook(m, thread=A, role=None, **event):
    env = dict(os.environ, NRP_MONITOR_STATE=str(m.state.STATE))
    env.pop("T3CODE_THREAD_ID", None)
    env.update({k: v for k, v in (("T3CODE_THREAD_ID", thread), ("NRP_MONITOR_AGENT_ROLE", role)) if v})
    r = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(dict({"hook_event_name": "PostToolUse", "tool_name": "Bash"}, **event)),
                       capture_output=True, text=True, env=env)
    assert r.returncode == 0 and not r.stderr
    return json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"] if r.stdout else ""


def test_hook_tells_the_running_turn_and_only_that_chat(m):
    assert hook(m) == ""                                            # no inbox yet
    task(m, "t", origin={"harness": "codex", "session": "sess-1", "link": "t3-thread://v2/env/" + A})
    alert(m, "t")
    m.t3.busy(A)
    deliver(m)
    assert "Nothing urgent" in hook(m) and hook(m) == ""
    util(m, "t")
    deliver(m)
    text = hook(m)                                                  # a new urgent alert is not held back by the routine notice
    assert "1 URGENT" in text and "--thread thread-a" in text and "not re-checked" in text
    assert hook(m) == ""
    task(m, "t2")
    util(m, "t2")
    deliver(m)
    assert "2 URGENT" in hook(m) and hook(m) == ""                  # nor by the notice about an earlier urgent one
    assert all(i["state"] == "unread" for i in items(m).values())
    memo = m.box.path(A).with_suffix(".hook.json")
    told = json.loads(memo.read_text())
    memo.write_text(json.dumps(dict(told, urgent_at=told["urgent_at"] - 601)))
    assert "URGENT" in hook(m)
    memo.unlink()
    assert hook(m, thread=B) == "" and hook(m, agent_id="sub") == "" and hook(m, role="fix") == ""
    assert hook(m, thread=B, session_id="sess-1") == ""             # a delegated child shares nothing with its parent's thread
    assert "URGENT" in hook(m, thread=None, session_id="sess-1")
    m.box.read(A)
    memo.unlink()
    assert hook(m) == ""


def test_hook_survives_bad_input_and_a_damaged_inbox(m):
    m.box.root().mkdir(parents=True)
    m.box.path(A).write_text("{half")
    assert hook(m) == ""
    r = subprocess.run([sys.executable, str(HOOK)], input="not json", capture_output=True, text=True, env=dict(os.environ, NRP_MONITOR_STATE=str(m.state.STATE)))
    assert r.returncode == 0 and not r.stdout and not r.stderr


# ---- real command line -------------------------------------------------------------------------------------------------------

def test_cli_through_a_fake_t3_binary(m, tmp_path):
    t3 = tmp_path / "t3"
    t3.write_text("#!%s\nimport json,sys\nopen(%r,'a').write(json.dumps([sys.argv[1:], sys.stdin.read()])+'\\n')\nprint(json.dumps({'runId':'run:thread:thread-a:ordinal:4'}))\n"
                  % (sys.executable, str(tmp_path / "calls")))
    t3.chmod(0o755)
    task(m, "t")
    eid = alert(m, "t", summary="look at this")
    real = load_module(m.state.STATE)
    real._modules["state"].OWNER.update(t3_delivery="inbox")
    with patch.dict(os.environ, {"NRP_MONITOR_T3_BIN": str(t3)}):
        real.process_task_webhooks(SimpleNamespace(dry_run=False), {})
    argv, text = json.loads((tmp_path / "calls").read_text())
    assert argv == ["thread", "send", A, "-", "--json"] and "nrp-monitor inbox --thread thread-a" in text
    assert m.box.load(A)["bell"]["run"].endswith(":4")
    env = dict(os.environ, NRP_MONITOR_STATE=str(m.state.STATE), T3CODE_THREAD_ID=A)
    run = lambda *a: subprocess.run([sys.executable, "-B", str(HERE.parent / "nrp-monitor"), *a], capture_output=True, text=True, env=env)
    assert "1 unread alert(s) for this chat" in run("status", "--quiet").stdout
    peek = run("inbox", "--peek")
    assert "look at this" in peek.stdout and items(m)[eid]["state"] == "unread"
    out = run("inbox", "--thread", "t3-thread://v2/env/thread-a").stdout
    assert "look at this" in out and "inbox ack " + eid[:12] in out
    assert run("inbox", "ack", eid[:12], "--why", " ").returncode != 0
    done = run("inbox", "ack", eid[:12], "--why", "handled")
    assert done.returncode == 0, done.stderr
    assert "nothing open" in run("inbox").stdout
    env.pop("T3CODE_THREAD_ID")
    assert "pass --thread" in run("inbox").stderr


# ---- plan text and safety-stop log -------------------------------------------------------------------------------------------

def planned(m, text):
    d = m.w.plan_dir("p")
    d.mkdir(parents=True)
    (d / "header.json").write_text(json.dumps({"plan": "p", "approval": "ok 2026-01-01", "approved_through": "1", "stops": [], "steps": ["1"], "may_touch": [], "next": {}, "wake": "task"}))
    (d / "state.json").write_text(json.dumps({"status": "running", "ledger": {"1": [{"task": "t"}]}, "events": []}))
    if text is not None:
        (d / "plan.md").write_bytes(text)
    task(m, "t", status="done", on_done={"plan": "p", "from_step": "1"}, goal="g")


def test_nrp_task_plan_prints_the_done_when_text(m, capsys):
    planned(m, b"#### Step 1\n- Done when: every count matches.\n")
    with patch.dict(os.environ, {"NRP_TASK": "t"}):
        assert m.w.cmd_tool(SimpleNamespace(rest=["plan"])) == 0
    assert "Done when: every count matches." in capsys.readouterr().out


@pytest.mark.parametrize("text,why", [(None, "cannot be read"), (b" \n", "empty"), (b"\xff\xfe", "cannot be read"), (b"x" * (24 * 1024 + 1), "over 24 KB")], ids=["missing", "empty", "binary", "too-large"])
def test_unusable_plan_is_a_monitor_fault_not_a_step_result(m, monkeypatch, text, why):
    planned(m, text)
    with patch.dict(os.environ, {"NRP_TASK": "t"}), pytest.raises(SystemExit, match="MONITOR FAULT.*" + why):
        m.w.cmd_tool(SimpleNamespace(rest=["plan"]))
    agent = []
    monkeypatch.setattr(m.mods["plans"], "on_done_enabled", lambda: True)
    monkeypatch.setattr(m.mods["agents"], "agents_available", lambda: True)
    monkeypatch.setattr(m.mods["task_agents"], "run_task_agent", lambda *a, **k: agent.append(1) or ("x", []))
    m.w.continue_task("t", SimpleNamespace(dry_run=False))
    c = m.w.task_load("t")["continuation"]
    assert not agent and c["status"] == "FAILED" and "monitor fault" in c["line"] and why in c["line"]
    assert "NOT-DONE" not in json.dumps(m.w.task_load("t")["webhook_outbox"])


def test_released_safety_stops_say_why(m, monkeypatch):
    stop = {"deadline": m.clock[0] - 1, "pod": "p1", "line": "LOW p1"}
    task(m, "t")
    set_stop = lambda **kw: m.w.task_txn("t", lambda t: t["stages"][0].update(nrp_stop_observation=dict(stop, **kw), nrp_flag_since=1))
    last = lambda: m.w.task_load("t")["events"][-1]
    set_stop()
    monkeypatch.setattr(m.mods["cluster"], "namespace_offenders", lambda ns: [])
    m.w.due_nrp_stops()
    assert "released" in last() and "p1 was not among" in last()
    set_stop(deadline=m.clock[0] - 7200)
    monkeypatch.setattr(m.mods["cluster"], "namespace_offenders", lambda ns: 1 / 0)
    monkeypatch.setattr(m.mods["util"], "pod_running", lambda ns, pod: False)
    m.w.due_nrp_stops()
    assert "metrics were unavailable" in last()
    set_stop()
    m.w.reset_recovered({"p1": "t-a"}, set())
    assert "back inside" in last() and "nrp_stop_observation" not in m.w.task_load("t")["stages"][0]
    count = len(m.w.task_load("t")["events"])
    m.w.reset_recovered({"p1": "t-a"}, set())
    assert len(m.w.task_load("t")["events"]) == count


def test_old_gpu_command_is_not_reissued_even_when_pod_name_is_live(m):
    task(m, "t")
    alert(m, "t", "gpu_warning", summary="GPU pod g1 (Job j) STOP THIS JOB NOW")
    m.pods["g1"] = "x"
    deliver(m)
    for state in ("x", "down"):
        m.pods["g1"] = state
        entry = m.box.read(A)["open"][0]
        assert entry["verdict"] == "unknown"
        assert "STOP THIS JOB NOW" not in json.dumps(entry)
        assert "g1" in entry["event"]["summary"] and "UID" in entry["event"]["summary"]
    assert "STOP THIS JOB NOW" in next(iter(items(m).values()))["event"]["summary"]
    m.pods["g1"] = "gone"
    closed = m.box.read(A)["closed"]
    assert len(closed) == 1 and "STOP THIS JOB NOW" not in json.dumps(closed)
