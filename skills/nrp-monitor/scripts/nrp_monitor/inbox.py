"""Per-thread alert inbox for T3 chats.

T3's CLI can only queue a new turn behind the running one, so sending every alert as its own message piles them up while a chat is
busy, and each one is stale by the time it is read. In inbox mode the alerts stay here, one JSON file per T3 thread, and the chat gets
at most one pending pointer message (the bell). `nrp-monitor inbox` re-checks each alert when it is read.

An alert is unread -> read -> closed. Reading never closes it: only `inbox ack EVENT --why`, or a check at read time that proves it no
longer applies (kept with its reason and shown once). A check that cannot decide leaves the alert open.

Locks: each inbox has its own lock. Never take state.lock, call kubectl or start a process while holding it.
"""
import concurrent.futures
import contextlib
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import uuid

URGENT_KINDS = ("gpu_warning", "red_alert", "gpu_stop", "util_nrp", "escalation")
OWNER_DM_MINUTES = {"gpu_warning": 10, "red_alert": 10, "gpu_stop": 15, "util_nrp": 15, "escalation": 60}
REBELL_S = 600                  # an idle chat that left the bell unanswered is told again after this long, doubling each time
REBELL_MAX_S = 6 * 3600         # the longest gap; also how long an unverifiable bell is trusted before one repeat
SHOW_LIMIT = 20
KEEP_CLOSED_S = 30 * 86400      # closed alerts older than this move to <thread>.closed.jsonl
GPU_POD_RE = re.compile(r"\bGPU pod (\S+) \(Job ")     # the text legacy.gpu_long_pass writes
RUN_RE = re.compile(r"^(run:.*:ordinal:)(\d+)$")


class InboxError(Exception):
    pass


def _state():
    from . import state as _m_state  # Local import breaks orchestration cycle; patches stay on the defining module.
    return _m_state


def enabled(thread):
    """config.json `t3_delivery`: "direct" (default) or "inbox"; `t3_inbox_threads` limits inbox mode to the listed thread ids."""
    owner = _state().OWNER
    if owner.get("t3_delivery", "direct") != "inbox":
        return False
    only = owner.get("t3_inbox_threads")
    return only is None or (isinstance(only, list) and thread in only)


def root():
    return _state().STATE / "inbox"


def path(thread):
    return root() / (hashlib.sha256(thread.encode()).hexdigest()[:32] + ".json")


def load(thread):
    """The thread's inbox. A damaged file raises: it is never replaced by an empty one."""
    p = path(thread)
    try:
        box = json.loads(p.read_text())
    except FileNotFoundError:
        return {"thread": thread, "items": {}, "bell": {}}
    except (OSError, ValueError) as e:
        raise InboxError("inbox %s is unreadable (%s)" % (p, type(e).__name__))
    if not isinstance(box, dict) or box.get("thread") != thread or not isinstance(box.get("items"), dict) or not isinstance(box.get("bell"), dict):
        raise InboxError("inbox %s is damaged or belongs to another thread" % p)
    return box


@contextlib.contextmanager
def _lock(thread, timeout=30):
    root().mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(path(thread).with_suffix(".lock"), "a") as f:
        end = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > end:
                    raise InboxError("inbox lock busy for %ds" % timeout)
                time.sleep(0.02)
        yield


def _save(box):
    p, cut = path(box["thread"]), _state().now() - KEEP_CLOSED_S
    old = {k: i for k, i in box["items"].items() if i["state"] == "closed" and i.get("shown", True) and i.get("closed_at", 0) < cut}
    if old:
        with open(p.with_suffix(".closed.jsonl"), "a") as f:       # archive first: a crash can duplicate a row, never lose one
            f.writelines(json.dumps(i, sort_keys=True) + "\n" for i in old.values())
        for k in old:
            del box["items"][k]
    tmp = p.with_name("%s.%s.tmp" % (p.stem, uuid.uuid4().hex))
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        json.dump(box, f, indent=1, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, p)


def txn(thread, change):
    """One locked read/modify/write; `change` returning False writes nothing. Returns what `change` returned."""
    with _lock(thread):
        box = load(thread)
        result = change(box)
        if result is not False:
            _save(box)
        return result


def threads():
    """Every readable inbox's thread id; damaged files are reported, not skipped in silence."""
    out = []
    for p in sorted(root().glob("*.json")) if root().is_dir() else []:
        if p.name.endswith(".hook.json"):
            continue
        try:
            thread = json.loads(p.read_text())["thread"]
            if path(thread) != p:
                raise ValueError("wrong name")
            out.append(thread)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            _state().log("inbox %s is damaged (%s); its alerts are not delivered until it is repaired" % (p, type(e).__name__))
    return out


def open_items(box):
    return [i for i in box["items"].values() if i["state"] != "closed"]


def unread(box):
    return [i for i in box["items"].values() if i["state"] == "unread"]


def _close(item, by, why):
    item.update(state="closed", closed_at=_state().now(), closed_by=by, why=why, shown=by != "monitor")


# ---- in: alerts leave the task's outbox only after the inbox holds them ------------------------------------------------------

def put(thread, events, target=None, sessions=()):
    now = _state().now()

    def change(box):
        for event in events:
            old = box["items"].get(event["event_id"])
            # A transfer is not a resolution. A task can come back to this chat.
            if old and not old.get("transferred"):
                if old["state"] == "unread":
                    old["event"] = event
                continue
            box["items"][event["event_id"]] = {
                "event": event, "task": event["task"], "kind": event.get("event_type"), "state": "unread",
                "urgent": event.get("event_type") in URGENT_KINDS, "queued_at": event.get("queued_at") or now,
                "fallback": (target or {}).get("fallback")}
        box["sessions"] = sorted(set(box.get("sessions", [])) | {s for s in sessions if s})
    txn(thread, change)


def take(t, target):
    """Move task `t`'s queued alerts to its thread's inbox. Any error leaves them in the task's outbox for the next pass."""
    _m_state = _state()
    events = list(t.get("webhook_outbox") or [])
    if not events:
        return
    put(target["session"], events, target, [(t.get("origin") or {}).get("session")])

    def drop(cur):
        cur["webhook_outbox"] = [e for e in cur.get("webhook_outbox") or [] if e not in events]
        for e in events:
            (cur.get("wake_tries") or {}).pop(e["event_id"], None)
        _m_state.tev(cur, "%d alert(s) moved to the chat's inbox: %s" % (len(events), ", ".join(str(e.get("event_type")) for e in events)))
    _m_state.task_txn(t["name"], drop)


def rehome(thread):
    """`task origin --replace` moved a task to another chat: its open alerts follow."""
    from . import wake as _m_wake  # Local import breaks orchestration cycle; patches stay on the defining module.
    _m_state = _state()
    for item in open_items(load(thread)):
        t = _m_state.task_load(item["task"])
        target = _m_wake.wake_target(t) if t else None
        if not target or (target["harness"] == "t3-cli" and target["session"] == thread):
            continue
        event = item["event"]
        if target["harness"] == "t3-cli":
            put(target["session"], [event], target, [(t.get("origin") or {}).get("session")])
            where = "thread %s" % target["session"]
        else:
            def back(cur):
                if any(e.get("event_id") == event["event_id"] for e in cur.get("webhook_outbox") or []):
                    return False
                cur.setdefault("webhook_outbox", []).append(event)
            _m_state.task_txn(t["name"], back)
            where = "the task's %s chat" % target["harness"]

        def moved(box):
            current = box["items"][event["event_id"]]
            if current["state"] != "closed":
                _close(current, "monitor", "moved to %s with the task" % where)
                current["transferred"] = True
        txn(thread, moved)


# ---- is it still true? -------------------------------------------------------------------------------------------------------

def display_summary(item):
    """Keep the original in the audit record, never replay a delayed delete instruction."""
    summary = item["event"].get("summary") or ""
    if item["kind"] != "gpu_warning":
        return summary
    match = GPU_POD_RE.search(summary)
    pod = match.group(1) if match else "unknown"
    return ("Urgent GPU warning for pod %s, task %s. Immediately verify the original pod UID, "
            "job ownership and current GPU utilization before acting. Never delete on this alert alone."
            % (pod, item["task"]))


def verify(item):
    """("current" | "stale" | "unknown", reason). Only positive evidence makes an alert stale."""
    try:
        return _verify(item)
    except Exception as e:
        return "unknown", "the check failed (%s: %s)" % (type(e).__name__, " ".join(str(e).split())[:120])


def _verify(item):
    from . import notify as _m_notify  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import plan_wakes as _m_plan_wakes  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import plans as _m_plans  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import wake as _m_wake  # Local import breaks orchestration cycle; patches stay on the defining module.
    _m_state = _state()
    kind, queued = item["kind"], item["queued_at"]
    if kind == "red_alert":
        record = _m_notify.read_json(_m_state.RED_ALERT, None)
        if not isinstance(record, dict):
            return "unknown", "the red alert record cannot be read"
        return ("current", "NRP still refuses new pods") if record.get("active") else ("stale", "NRP accepts new pods again")
    t = _m_state.task_load(item["task"])
    if not t:
        return "unknown", "the task record cannot be read"
    status = t.get("status")
    if kind in ("done", "plan-fallback"):
        pid = (t.get("on_done") or {}).get("plan")
        if pid:
            st = _m_plans.plan_state(pid)
            if st.get("status") == "closed" and st.get("closed_at", 0) >= queued:
                return "stale", "plan %s was closed: %s" % (pid, st.get("reason") or "no reason recorded")
        if kind == "done" and status == "cancelled":
            if not any(x.get("status") in ("done", "failed") for x in _m_plan_wakes.step_mates(t)):
                return "stale", "the task was cancelled and no other task of its step finished"
        return "current", "task is %s" % status
    if status in ("done", "cancelled"):
        return "stale", "the task is %s" % status
    if kind in ("util_nrp", "gpu_warning"):
        event = item["event"]
        gpu = GPU_POD_RE.search(event.get("summary") or "") if kind == "gpu_warning" else None
        if not (gpu or event.get("observation") or _m_wake.legacy_util_pod(event)):
            return "unknown", "the alert does not name a pod to check"
        stale = _m_wake.pod_gone(t["namespace"], gpu.group(1)) if gpu else _m_wake.stale_util_wake(t, event)
        if not stale and kind == "gpu_warning":
            return "unknown", "a running pod name cannot confirm identity or continued low GPU utilization"
        return ("stale", stale) if stale else ("current", "the pod is still running")
    if kind == "escalation":
        if status not in ("WITH_COORDINATOR", "NEEDS_OWNER", "blocked"):
            return "stale", "the task no longer waits on this chat (now %s)" % status
        if status == "WITH_COORDINATOR" and t.get("coordinator_since", 0) > queued:
            return "stale", "a newer escalation of this task replaced it"
        return "current", "task is %s" % status
    return "current", "task is %s" % status


def newer_work(item):
    """Tasks registered for the same plan step after this alert. Information only: it never closes an alert."""
    from . import plan_wakes as _m_plan_wakes  # Local import breaks orchestration cycle; patches stay on the defining module.
    t = _state().task_load(item["task"]) or {}
    return ["%s (%s)" % (x["name"], x.get("status")) for x in _m_plan_wakes.step_mates(t)
            if x.get("created", 0) > max(item["queued_at"], t.get("created", 0))] if t.get("on_done") else []


def verify_all(items):
    if not items:
        return []
    with concurrent.futures.ThreadPoolExecutor(8) as pool:                  # a pod check is one kubectl call of up to 10 s
        return list(pool.map(verify, items))


def settle_stale(thread, closed):
    """Close alerts proven stale: {event id: reason}. Then free the stage to warn again about a new pod."""
    from . import notify as _m_notify  # Local import breaks orchestration cycle; patches stay on the defining module.
    _m_state = _state()

    def change(box):
        done = [box["items"][k] for k in closed if k in box["items"] and box["items"][k]["state"] != "closed"]
        for item in done:
            _close(item, "monitor", closed[item["event"]["event_id"]])
        return done or False
    for item in txn(thread, change) or []:
        eid = item["event"]["event_id"]

        def release(cur):
            hit = [s for s in cur.get("stages", []) if s.get("nrp_woken") == eid]
            for s in hit:
                s.pop("nrp_woken")
            _m_state.tev(cur, "%s alert closed without action: %s" % (item["kind"], item["why"]))
        _m_state.task_txn(item["task"], release)
        _m_notify.digest("wake-ignored", "%s alert closed without action: %s" % (item["kind"], item["why"]), item["task"])


# ---- the bell: at most one pending T3 message per thread ---------------------------------------------------------------------

def bell_text(thread):
    return ("[NRP monitor inbox: an automated message from the monitor script, not from the owner.]\n"
            "Unread NRP alerts are waiting for this chat. Run:\n"
            "  nrp-monitor inbox --thread %s\n"
            "It shows what is still true now, urgent first. Handle each open alert in this turn, inside the task's approval and the plan's "
            "approved range, then close it with the `inbox ack` command it prints. If the inbox is empty, an earlier read covered it: end the turn.\n"
            "If only the owner can unblock something, use `nrp-monitor task needs-owner` and put \"NEEDS YOU:\" and the one thing needed at the "
            "top of your reply. When only NRP work is left, end the turn and pause any active goal; never wait on or watch the job here." % thread)


def _t3(args, text=""):
    from . import agents as _m_agents  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import wake as _m_wake  # Local import breaks orchestration cycle; patches stay on the defining module.
    binary = _m_wake.wake_binary("t3")
    try:
        r = subprocess.run([binary, "thread"] + args, input=text, capture_output=True, text=True, env=_m_agents.clean_env(), timeout=60)
    except OSError as e:
        raise _m_wake.WakeError("t3 unavailable (%s)" % type(e).__name__)
    if r.returncode:
        raise _m_wake.WakeError("t3 unavailable (rc %d)" % r.returncode)
    return r.stdout


def bell_taken(thread, bell):
    """(has T3 started the bell's turn?, is the thread idle?) or None when T3 does not say. A bell still queued needs no second one."""
    from . import wake as _m_wake  # Local import breaks orchestration cycle; patches stay on the defining module.
    try:
        shown = json.loads(_t3(["show", thread, "--messages", "1", "--json"]))["thread"]
        active = shown["activeRunId"]
    except (_m_wake.WakeError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as e:
        _state().log("inbox: cannot read thread %s from T3 (%s)" % (thread, type(e).__name__))
        return None
    if active is None:
        return True, True
    mine, now = RUN_RE.match(bell.get("run") or ""), RUN_RE.match(str(active))
    return bool(mine and now and mine.group(1) == now.group(1) and int(now.group(2)) >= int(mine.group(2))), False


def should_ring(thread, box):
    bell, age = box["bell"], _state().now() - box["bell"].get("at", 0)
    if not unread(box):
        return False
    if not bell or bell.get("state") == "failed":
        return True
    if not bell.get("read_at") and age < REBELL_S:
        return False
    taken = bell_taken(thread, bell)
    if taken is None:
        return age >= REBELL_MAX_S
    started, idle = taken
    if bell.get("read_at"):
        return started                                              # that bell is used up, and new alerts came after the read
    return idle and age >= min(REBELL_S * 2 ** min(bell.get("unanswered", 0), 10), REBELL_MAX_S)


def ring(thread):
    from . import wake as _m_wake  # Local import breaks orchestration cycle; patches stay on the defining module.
    _m_state = _state()
    if not should_ring(thread, load(thread)):
        return
    token = uuid.uuid4().hex

    def claim(box):
        if not unread(box):
            return False
        old = box["bell"]
        answered = not old or old.get("read_at") or old.get("state") == "failed"
        box["bell"] = {"state": "sent", "token": token, "at": _m_state.now(), "run": None, "fails": old.get("fails", 0),
                       "unanswered": 0 if answered else old.get("unanswered", 0) + 1}
        return [i["fallback"] for i in unread(box) if i.get("fallback")] or True
    claimed = txn(thread, claim)            # recorded as sent before sending: a crash here costs one delayed repeat, never a pile of bells
    if claimed is False:
        return
    result = {}
    try:
        try:
            out = _t3(["send", thread, "-", "--json"], bell_text(thread))
            with contextlib.suppress(ValueError, AttributeError):
                result["run"] = json.loads(out).get("runId")
        except _m_wake.WakeError as first:
            if claimed is True:
                raise
            _m_state.log("inbox %s: %s; falling back to the headless session" % (thread, first))
            back = claimed[0]
            reply = _m_wake.WAKE_EXEC[back["harness"]](back, bell_text(thread))
            _m_wake.report_needs_you(back["task"], token, reply)
    except subprocess.TimeoutExpired:
        _m_state.log("inbox %s: the T3 send timed out; it may have arrived, so it counts as sent" % thread)
    except _m_wake.WakeError as e:
        result = {"state": "failed", "error": str(e)}

    def record(box):
        if box["bell"].get("token") != token:
            return False
        failed = result.get("state") == "failed"
        box["bell"].update(result, fails=box["bell"]["fails"] + 1 if failed else 0)
        return box["bell"]["fails"]
    fails = txn(thread, record)
    _m_state.log("inbox %s: %s" % (thread, "bell failed (%s), try %s" % (result["error"], fails) if "error" in result else "bell queued"))
    if fails:
        undelivered(thread, fails, result["error"])


def undelivered(thread, fails, why):
    """The owner routes direct delivery already has: a GPU alarm at once, an escalation after WAKE_MAX_TRIES. The alerts stay unread."""
    from . import ladder as _m_ladder  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import notify as _m_notify  # Local import breaks orchestration cycle; patches stay on the defining module.
    _m_state = _state()
    items = unread(load(thread))
    for item in items:
        if item["kind"] == "gpu_warning":
            _m_notify.push("GPU ALARM NOT DELIVERED to the chat (%s); act yourself: %s" % (why[:40], display_summary(item)),
                           "gpu-warn-undelivered:%s" % item["event"]["event_id"], refs=["task:" + item["task"]])
    if fails != _m_state.WAKE_MAX_TRIES:
        return
    _m_notify.digest("fault", "T3 thread %s could not be told about %d unread alert(s) after %d tries (%s); they stay in its inbox and "
                     "sending is retried" % (thread, len(items), fails, why))
    for name in sorted({i["task"] for i in items if i["kind"] == "escalation"}):
        t = _m_state.task_load(name) or {}
        if t.get("status") == "WITH_COORDINATOR":
            _m_ladder.escalate(name, "the coordinator chat could not be woken (delivery failed %d passes in a row: %s). %s" % (fails, why, t.get("reason", "")))


def owner_dm_minutes(kind):
    """None unless config.json has {"inbox_owner_dm": {"enabled": true}}; a number beside it overrides one kind's delay."""
    cfg = _state().OWNER.get("inbox_owner_dm")
    if not isinstance(cfg, dict) or cfg.get("enabled") is not True or kind not in OWNER_DM_MINUTES:
        return None
    value = cfg.get(kind, OWNER_DM_MINUTES[kind])
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0 else OWNER_DM_MINUTES[kind]


def owner_dms(thread):
    from . import notify as _m_notify  # Local import breaks orchestration cycle; patches stay on the defining module.
    now, due = _state().now(), []
    for item in unread(load(thread)):
        wait = owner_dm_minutes(item["kind"])
        if wait is not None and not item.get("owner_dm") and now - item["queued_at"] >= wait * 60:
            due.append(item)
    stale, told = {}, []
    for item, (verdict, reason) in zip(due, verify_all(due)):
        eid = item["event"]["event_id"]
        if verdict == "stale":
            stale[eid] = reason
            continue
        _m_notify.push("Unread by its chat for %d min: %s alert, task %s%s. %s" % (
            (now - item["queued_at"]) // 60, item["kind"], item["task"], " (not verified)" if verdict == "unknown" else "",
            display_summary(item)), "inbox-unread:" + eid, refs=["task:" + item["task"]])
        told.append(eid)
    if stale:
        settle_stale(thread, stale)
    if told:
        txn(thread, lambda box: [box["items"][k].update(owner_dm=now) for k in told if k in box["items"]] or False)


def process():
    """Once per pass, in either delivery mode, so switching back to direct never strands an unread alert."""
    for thread in threads():
        for step in (rehome, owner_dms, ring):
            try:
                step(thread)
            except Exception as e:
                _state().log("inbox %s: %s error: %s: %s" % (thread, step.__name__, type(e).__name__, str(e)[:150]))


# ---- out: the chat reads and resolves ----------------------------------------------------------------------------------------

def order(item):
    return (not item["urgent"], item["state"] != "unread", item["queued_at"], item["event"]["event_id"])


def read(thread, limit=SHOW_LIMIT, peek=False):
    """Check the shown alerts, close the stale ones and mark the rest read. Alerts that arrive meanwhile, or do not fit, stay unread."""
    from . import decisions as _m_decisions  # Local import breaks orchestration cycle; patches stay on the defining module.
    now = _state().now()
    box = load(thread)
    shown = sorted(open_items(box), key=order)[:limit]
    checks = {i["event"]["event_id"]: v for i, v in zip(shown, verify_all(shown))}
    out = {"thread": thread, "open": [], "closed": [], "more": 0}
    if not peek:
        stale = {k: reason for k, (verdict, reason) in checks.items() if verdict == "stale"}
        if stale:
            settle_stale(thread, stale)

        def mark(cur):
            first = []
            for k in checks:
                item = cur["items"].get(k)
                if item and item["state"] != "closed":
                    if item["state"] == "unread":
                        first.append(item)
                        item["read_at"] = now
                    item.update(state="read", check=list(checks[k]))
            out["closed"] = [dict(i, event=dict(i["event"], summary=display_summary(i)))
                             for i in cur["items"].values() if i["state"] == "closed" and not i.get("shown", True)]
            for i in cur["items"].values():
                if i["state"] == "closed":
                    i["shown"] = True
            if cur["bell"]:
                cur["bell"]["read_at"] = now
            out["first"] = first
        txn(thread, mark)
        for item in out.pop("first"):               # this, not the T3 send, is when the chat received the alert
            _m_decisions.cost_event(item["task"], "coordinator_result", "coordinator", "done", runner="t3-inbox",
                                    event_id=item["event"]["event_id"], wake_kind=item["kind"])
        box = load(thread)
    left = {i["event"]["event_id"]: i for i in open_items(box)}
    for k, (verdict, reason) in checks.items():
        if k in left:
            event = dict(left[k]["event"], summary=display_summary(left[k]))
            out["open"].append(dict(left[k], event=event, verdict=verdict, reason=reason, newer=newer_work(left[k])))
    out["more"] = len(left) - len(out["open"])
    return out


def find(box, ref):
    hits = [k for k in box["items"] if k == ref] or [k for k in box["items"] if len(ref) >= 6 and k.startswith(ref)]
    if len(hits) != 1:
        raise InboxError("%s alert matches %r in this thread's inbox" % ("no" if not hits else "more than one", ref))
    return hits[0]


def resolve(thread, ref, by, why):
    """Close one read alert. Returns the item, or None when it was already closed."""
    def change(box):
        item = box["items"][find(box, ref)]
        if item["state"] == "closed":
            return False
        if item["state"] == "unread":
            raise InboxError("%s has not been read yet; run `nrp-monitor inbox` first" % ref)
        _close(item, by, why)
        return dict(item)
    return txn(thread, change) or None


def reviewed(event_id, by, why):
    """`wake-review --event` also closes the alert in whichever inbox holds it; an unread one stays open."""
    for thread in threads():
        with contextlib.suppress(InboxError):
            if event_id in load(thread)["items"]:
                resolve(thread, event_id, by, why)


def thread_arg(value):
    """--thread (an id or a t3-thread:// link), else the T3 thread this command runs in."""
    value = (value or os.environ.get("T3CODE_THREAD_ID") or "").strip().strip("<>")
    match = re.fullmatch(r"t3-thread://v2/[^/\s]+/([^/\s]+)", value)
    if not value:
        sys.exit("inbox: this chat's T3 thread is unknown; pass --thread ID")
    return match.group(1) if match else value


def cmd_inbox(a):
    thread = thread_arg(a.thread)
    try:
        r = read(thread, max(1, a.limit), a.peek)
    except InboxError as e:
        sys.exit("inbox: %s" % e)
    if a.json:
        print(json.dumps(r, indent=1, sort_keys=True))
        return 0
    _m_state = _state()
    for i in r["closed"]:
        print("CLOSED WITHOUT ACTION  %s  %s  task %s: %s" % (i["event"]["event_id"][:12], i["kind"], i["task"], i["why"]))
    if not r["open"]:
        print("inbox: nothing open for this chat")
    for i in r["open"]:
        print("\n%s%s  %s  task %s  (%s ago)" % ("URGENT  " if i["urgent"] else "", i["event"]["event_id"][:12], i["kind"], i["task"], _m_state.ago(i["queued_at"])))
        print("  now: %s" % {"current": "still applies, ", "unknown": "NOT VERIFIED, treat as open: ", "stale": "no longer applies, "}[i["verdict"]] + i["reason"])
        if i["newer"]:
            print("  newer work for the same step: " + ", ".join(i["newer"]))
        summary = i["event"].get("summary") or "Finished: every stage succeeded and its success markers exist." if i["kind"] == "done" else i["event"].get("summary") or ""
        print("  " + " ".join(summary.split())[:1500])
        print("  look: nrp-monitor task show %s" % i["task"])
        print("  close: nrp-monitor inbox ack %s --thread %s --why TEXT" % (i["event"]["event_id"][:12], thread))
    if r["more"]:
        print("\n%d more open alert(s); close these, or use --limit." % r["more"])
    return 0


def cmd_inbox_ack(a):
    from . import decisions as _m_decisions  # Local import breaks orchestration cycle; patches stay on the defining module.
    if not a.why.strip():
        sys.exit("inbox ack: --why needs a reason")
    thread, bad = thread_arg(a.thread), 0
    for ref in a.event:
        try:
            item = resolve(thread, ref, a.by, a.why.strip())
        except InboxError as e:
            print("inbox ack: %s" % e, file=sys.stderr)
            bad = 1
            continue
        if item:
            _m_decisions.cost_event(item["task"], "wake_review", "coordinator", "done", by=a.by, why=a.why.strip(), wake_id=item["event"]["event_id"])
        print("%s %s" % (ref, "closed" if item else "was already closed"))
    return bad


def notice(ids):
    """One line for `status`: this chat's unread alerts."""
    lines = []
    for thread in sorted(ids):
        try:
            box = load(thread) if path(thread).exists() else None
        except InboxError as e:
            lines.append("nrp-monitor: %s" % e)
            continue
        new = unread(box) if box else []
        if new:
            lines.append("nrp-monitor: %d unread alert(s) for this chat, %d urgent  (`nrp-monitor inbox --thread %s`)" % (
                len(new), sum(i["urgent"] for i in new), thread))
    return lines
