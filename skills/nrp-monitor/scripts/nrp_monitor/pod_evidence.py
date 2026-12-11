"""Pod evidence captured while the pods still exist.

A pod that ends on a lost node, or is evicted and garbage collected, takes its exit code, reason and events with it, and the
monitor later sees "timed out waiting for the condition" and an empty describe. Each pass reads the pod listing it already has
(cluster.job_pods, one read per Job per pass) and keeps a compact record per pod in the stage: node, pod-level reason and
message (where Evicted shows up), and each container's terminated / lastState.terminated (reason, exit code, finish time).
Events are read BY POD NAME (all types, not only Warning: TaintManagerEviction is a Normal event) when a pod looks unhealthy, retried on later
passes up to EVENT_TRIES times, and again when a stage's Job fails (capture(): the pods in the listing, the recorded pods, and the pod names
in the Job's own SuccessfulCreate events, so a pod that never appeared in any listing is still read). Events outlive the pod by about an hour.
Node faults found in the events (UnexpectedAdmissionError, TaintManagerEviction, NodeNotReady, GPU lost / Xid / device plugin failures) are
kept as a `fault` on the pod's record, with the node taken from the pod, the event's source.host, or "assigned ... to NODE".

Each record also keeps the memory limit and request every container was SUBMITTED with (`limits`): the manifest file may hold another value
(a record-sized stage is resized in the submitted copy only), and an OOM must be judged against the limit that was killed.

classify() and save_task_logs() use the record when the pod is gone. The record keeps the Kubernetes status shape, so the
classifier reads live pods and recorded pods through the same code.
"""
import json
import re

MAX_PODS = 60            # records per stage; the unhealthy and newest are kept
MAX_EVENTS = 6           # event lines kept per pod (Warning and Normal)
EVENT_TRIES = 3          # passes that retry an empty by-name event read for an unhealthy pod
MAX_NAMED = 8            # pods read by name per failure
KEEP_COMPACT = 30        # compacted records of earlier attempts kept per stage
_TERM_KEYS = ("reason", "exitCode", "finishedAt", "signal")


def _term(block):
    t = (block or {}).get("terminated")
    return {k: t[k] for k in _TERM_KEYS if t.get(k) not in (None, "")} if t else None


def _containers(statuses):
    out = []
    for cs in statuses or []:
        state, last = _term(cs.get("state")), _term(cs.get("lastState"))
        if state or last:
            row = {"name": cs.get("name")}
            if state:
                row["state"] = {"terminated": state}
            if last:
                row["lastState"] = {"terminated": last}
            out.append(row)
    return out


def _memory_limits(pod):
    """{container name: {"limit": memory limit text, "request": memory request text}} from the pod's spec, as submitted (the file on disk
    may hold another value: a sized stage is resized in the submitted copy only). Containers with neither value are left out."""
    spec = pod.get("spec") or {}
    out = {}
    for c in (spec.get("containers") or []) + (spec.get("initContainers") or []):
        res = c.get("resources") or {}
        row = {k: str((res.get(kind) or {})["memory"]) for k, kind in (("limit", "limits"), ("request", "requests"))
               if (res.get(kind) or {}).get("memory") not in (None, "")}
        if c.get("name") and row:
            out[c["name"]] = row
    return out


def snapshot(pod):
    """Compact record of one pod from its listing entry, in the Kubernetes status shape, plus the memory limits and requests it was
    submitted with (`limits`). None without a pod name."""
    meta, status = pod.get("metadata") or {}, pod.get("status") or {}
    if not meta.get("name"):
        return None
    rec = {"node": (pod.get("spec") or {}).get("nodeName") or "", "phase": status.get("phase") or ""}
    limits = _memory_limits(pod)
    if limits:
        rec["limits"] = limits
    out = {k: str(status[k])[:240] for k in ("reason", "message") if status.get(k)}
    for key in ("containerStatuses", "initContainerStatuses"):
        rows = _containers(status.get(key))
        if rows:
            out[key] = rows
    rec["status"] = out
    return rec


def unhealthy(rec):
    st = rec.get("status") or {}
    if st.get("reason") or rec.get("phase") == "Failed":
        return True
    for key in ("containerStatuses", "initContainerStatuses"):
        for row in st.get(key) or []:
            for k in ("state", "lastState"):
                t = (row.get(k) or {}).get("terminated") or {}
                if t and (t.get("exitCode") not in (0, None) or t.get("reason") not in (None, "Completed")):
                    return True
    return False


def _merge(old, new):
    """Evidence is sticky: a later listing never erases what an earlier one saw."""
    out = dict(old)
    for k in ("node", "phase", "limits"):
        if new.get(k):
            out[k] = new[k]
    status = dict(old.get("status") or {})
    for k, v in (new.get("status") or {}).items():
        status[k] = v
    out["status"] = status
    return out


_NODE_REASONS = ("TaintManagerEviction", "NodeNotReady", "NodeLost", "NodeUnreachable", "NodeShutdown")
_ASSIGNED_RE = re.compile(r"assigned \S+ to (\S+)")


def _ts(e):
    return e.get("lastTimestamp") or e.get("eventTime") or e.get("firstTimestamp") or (e.get("metadata") or {}).get("creationTimestamp") or ""


def _event_lines(events, pod):
    rows = [e for e in events if (e.get("involvedObject") or {}).get("name") == pod]
    rows.sort(key=_ts)
    seen, out = set(), []
    for e in rows:
        line = ("%s: %s" % (e.get("reason") or "?", " ".join(str(e.get("message") or "").split())))[:200]
        if line not in seen:
            seen.add(line)
            out.append(line)
    return out[-MAX_EVENTS:]


def event_kind(e):
    """'gpu' (GPU lost, Xid, device plugin: a GPU-only fault), 'node' (NotReady, taint eviction, other admission failure) or None
    when one event is not a node fault. FailedScheduling ("had untolerated taint") is a scheduling answer, not a fault of a node."""
    from . import state as _m_state
    reason, msg = e.get("reason") or "", str(e.get("message") or "")
    gpu = bool(_m_state.GPU_FAULT_RE.search(msg))
    if reason in _NODE_REASONS:
        return "node"
    if reason == "UnexpectedAdmissionError":
        return "gpu" if gpu else "node"
    if reason == "Evicted" and re.search(r"taint", msg, re.I):
        return "node"
    if gpu and reason != "FailedScheduling":
        return "gpu"
    return None


def event_node(events, preferred=()):
    """The node the events name: source.host of a fault event, else the scheduler's "assigned NS/POD to NODE", else a kubelet's source.host."""
    for e in preferred:
        host = (e.get("source") or {}).get("host")
        if host:
            return host
    for e in events:
        m = _ASSIGNED_RE.search(str(e.get("message") or ""))
        if m:
            return m.group(1)
    for e in events:
        src = e.get("source") or {}
        if src.get("host") and src.get("component", "kubelet") == "kubelet":
            return src["host"]
    return ""


def fault_of(events, pod_node=""):
    """{reason, reasons, kind, node, message} for the node fault the events show, or None. The earliest fault event is the cause (a taint
    eviction follows a GPU-lost admission failure); the kind is "gpu" when any fault event is a GPU one. The node is the pod's own when
    known, else read from the events, so "node ?" never appears while the events name it."""
    rows = sorted((e for e in events if event_kind(e)), key=_ts)
    if not rows:
        return None
    kinds = {event_kind(e) for e in rows}
    first = rows[0]
    return {"reason": first.get("reason") or "?", "reasons": list(dict.fromkeys(e.get("reason") or "?" for e in rows)),
            "kind": "gpu" if "gpu" in kinds else "node", "node": pod_node or event_node(events, rows),
            "message": " ".join(str(first.get("message") or "").split())[:200]}


def events_by_name(ns, name, kind="Pod"):
    """Events of one pod (or Job) read by name, all types, [] when unreadable. One read per object per pass (cluster._cached). Events outlive
    the pod by about an hour, so this works after the pod is gone."""
    from . import cluster as _m_cluster

    def read():
        try:
            r = _m_cluster.kubectl("-n", ns, "get", "events", "--field-selector",
                                   "involvedObject.kind=%s,involvedObject.name=%s" % (kind, name), "-o", "json", timeout=20)
            rows = json.loads(r.stdout or "{}").get("items", []) if r.returncode == 0 else []
        except Exception:                                   # unreadable or timed out: no evidence, not an error
            return None
        return [e for e in rows if isinstance(e, dict) and (e.get("involvedObject") or {}).get("name") == name]
    got = _m_cluster._cached(("podevents", ns, kind, name), read)
    return got or []


def job_pod_names(ns, job, since=0):
    """Pod names from the Job's own 'Created pod: NAME' events (SuccessfulCreate), for pods the monitor never saw in a listing. `since` drops
    events from an earlier Job of the same name."""
    from . import state as _m_state
    out = []
    for e in sorted(events_by_name(ns, job, "Job"), key=_ts):
        m = re.search(r"Created pod: (\S+)", str(e.get("message") or ""))
        when = _m_state.parse_ts(_ts(e)) if _ts(e) else None
        if m and e.get("reason") == "SuccessfulCreate" and (not since or not when or when >= since - 120) and m.group(1) not in out:
            out.append(m.group(1))
    return out


def _apply_events(rec, rows, name):
    """Put one pod's events and node fault into its record; fill a missing node from the events."""
    rec["events"] = _event_lines(rows, name)
    fault = fault_of(rows, rec.get("node") or "")
    if fault:
        rec["fault"] = fault
    if not rec.get("node"):
        rec["node"] = (fault or {}).get("node") or event_node(rows)


def _wants_events(rec):
    return not rec.get("compact") and unhealthy(rec) and not rec.get("events") and rec.get("ev_tries", 0) < EVENT_TRIES


def update(records, pods, attempt, now, events=None):
    """Merge one listing into `records` ({pod name: record}). `events` is a callable (pod name) -> that pod's events, called only for a pod
    that looks unhealthy and has none recorded (at most EVENT_TRIES times per pod). Returns True when something changed."""
    changed = False
    live = set()
    for pod in pods:
        snap = snapshot(pod)
        if not snap:
            continue
        name = pod["metadata"]["name"]
        live.add(name)
        if snap["phase"] == "Succeeded":
            changed |= records.pop(name, None) is not None      # nothing to explain
            continue
        old = records.get(name)
        rec = _merge(old, snap) if old else dict(snap, attempt=attempt, seen=now)
        if events is not None and _wants_events(rec):
            rows = events(name)
            if rows:
                _apply_events(rec, rows, name)
            else:
                rec["ev_tries"] = rec.get("ev_tries", 0) + 1
        if old is None or {k: v for k, v in rec.items() if k != "seen"} != {k: v for k, v in old.items() if k != "seen"}:
            rec["seen"] = now if old is None else old.get("seen", now)
            rec["last"] = now
            records[name] = rec
            changed = True
    return changed


def bound(records):
    """Keep the record small: drop the oldest quiet pods first, never one with termination evidence while quiet ones remain."""
    if len(records) <= MAX_PODS:
        return False
    ranked = sorted(records, key=lambda n: (unhealthy(records[n]), records[n].get("last", 0)))
    for name in ranked[:len(records) - MAX_PODS]:
        del records[name]
    return True


def compact(records, keep_attempt):
    """Shrink the records of earlier attempts to node + outcome (their detail is in the saved logs); bound their number."""
    changed = False
    for name, rec in list(records.items()):
        if rec.get("attempt", keep_attempt) == keep_attempt or rec.get("compact"):
            continue
        st = rec.get("status") or {}
        outcome = classify_record(rec)
        records[name] = {"attempt": rec.get("attempt"), "node": rec.get("node", ""), "compact": True, "outcome": outcome,
                         "last": rec.get("last", 0), **({"reason": st["reason"]} if st.get("reason") else {}),
                         **({"limits": rec["limits"]} if outcome == "oom" and rec.get("limits") else {})}
        changed = True
    old = sorted((n for n, r in records.items() if r.get("compact")), key=lambda n: records[n].get("last", 0))
    for name in old[:max(0, len(old) - KEEP_COMPACT)]:
        del records[name]
        changed = True
    return changed


def classify_record(rec):
    """'oom' | 'evicted' | 'exit N' | 'node-fault' | 'quiet' (no termination evidence) for one record."""
    st = rec.get("status") or {}
    if st.get("reason") == "Evicted":
        return "evicted"
    code = None
    for key in ("containerStatuses", "initContainerStatuses"):
        for row in st.get(key) or []:
            for k in ("state", "lastState"):
                t = (row.get(k) or {}).get("terminated") or {}
                if t.get("reason") == "OOMKilled":
                    return "oom"
                if t.get("exitCode") not in (None, 0):
                    code = t["exitCode"]
    if code is None and rec.get("fault"):
        return "node-fault"
    return "exit %s" % code if code is not None else "quiet"


def synthetic_pods(records, live_names):
    """Pod-shaped dicts for recorded pods that are not in the live listing, so the classifier treats them like live ones."""
    out = []
    for name, rec in (records or {}).items():
        if name in live_names or rec.get("compact"):
            continue
        spec = {"nodeName": rec.get("node") or None}
        containers = [{"name": c, "resources": {kind: {"memory": row[key]} for key, kind in (("limit", "limits"), ("request", "requests")) if row.get(key)}}
                      for c, row in (rec.get("limits") or {}).items()]
        if containers:
            spec["containers"] = containers
        out.append({"metadata": {"name": name}, "spec": spec,
                    "status": dict(rec.get("status") or {}), "recorded": True, "events": rec.get("events") or []})
    return out


def container_limit(pod, cname, kind="limits"):
    """The memory limit (or request) text a pod's container was submitted with, from a live pod's spec or a recorded pod's `limits`;
    "" when the pod does not say."""
    spec = pod.get("spec") or {}
    for c in (spec.get("containers") or []) + (spec.get("initContainers") or []):
        if c.get("name") == cname:
            value = ((c.get("resources") or {}).get(kind) or {}).get("memory")
            if value not in (None, ""):
                return str(value)
    return ""


def oom_victims(pods):
    """[(pod name, container name, memory limit text, "" when unknown)] for every OOMKilled container among live and recorded pods."""
    out = []
    for p in pods:
        st = p.get("status") or {}
        for cs in (st.get("initContainerStatuses") or []) + (st.get("containerStatuses") or []):
            if any(((cs.get(k) or {}).get("terminated") or {}).get("reason") == "OOMKilled" for k in ("state", "lastState")):
                out.append(((p.get("metadata") or {}).get("name") or "", cs.get("name") or "", container_limit(p, cs.get("name"))))
    return out


def submitted_limit(t, s, pod, cname, fallback=""):
    """(memory limit text, where it came from) of a container as it was SUBMITTED: the pod itself (live spec or the recorded limits),
    else the stage's applied sizing record, else `fallback` (the manifest file, which holds the unsized value for a record-sized stage)."""
    text = container_limit(pod, cname)
    if text:
        return text, "pod"
    applied = ((s.get("sizing_applied") or {}).get("resources") or {})
    row = applied.get(cname) or (next(iter(applied.values())) if len(applied) == 1 else {})
    value = ((row or {}).get("limits") or {}).get("memory")
    if value:
        return str(value), "sizing_applied"
    return fallback, "manifest"


def _disk_records(t, s):
    """The stage's records as stored in the task file, or None when the task cannot be read."""
    from . import state as _m_state
    try:
        if t.get("name") and s.get("id"):
            cur = _m_state.task_load(t["name"])
            if cur:
                return _m_state.tstage(cur, s["id"]).get("pod_evidence") or {}
    except Exception:
        pass
    return None


def stage_records(t, s):
    """The stage's records, from the task on disk when it can be read (the caller's copy may predate this pass's recording)."""
    from . import state as _m_state
    recs = s.get("pod_evidence")
    try:
        if t.get("name") and s.get("id"):
            cur = _m_state.task_load(t["name"])
            if cur:
                recs = _m_state.tstage(cur, s["id"]).get("pod_evidence") or recs
    except Exception:
        pass
    return recs or {}


def observe(t, s, pods=None):
    """Record this pass's pod listing for a watched stage. Reads nothing beyond the cached per-Job pod listing, plus one by-name event read
    for each pod that looks unhealthy and has no events yet (retried on later passes, EVENT_TRIES times, even when the listing did not
    change). Never raises: evidence is best effort."""
    from . import cluster as _m_cluster
    from . import state as _m_state
    try:
        pods = _m_cluster.job_pods(t["namespace"], s["job"]) if pods is None else pods
        if not pods:
            return False
        probe = dict((k, dict(v)) for k, v in (s.get("pod_evidence") or {}).items())
        attempt, now = s.get("attempt", 1), _m_state.now()
        live = {p["metadata"]["name"] for p in pods if (p.get("metadata") or {}).get("name")}
        if not update(probe, pods, attempt, now, events=None) and not any(_wants_events(r) for n, r in probe.items() if n in live):
            return False                                   # nothing new and no event read owed: no read, no write

        def save(cur):
            stage = _m_state.tstage(cur, s["id"])
            records = stage.setdefault("pod_evidence", {})
            update(records, pods, stage.get("attempt", 1), now, events=lambda name: events_by_name(t["namespace"], name))
            bound(records)
            if not records:
                stage.pop("pod_evidence", None)
        _m_state.task_txn(t["name"], save)
        return True
    except Exception as exc:                                # a Tier 0 helper must never stop the pass
        _m_state.log("task %s: pod evidence not recorded: %s: %s" % (t.get("name"), type(exc).__name__, str(exc)[:150]))
        return False


def capture(t, s, pods=()):
    """Read events BY POD NAME for the stage's pods after a failure and keep them with their node fault in the stage's records. `pods` are the
    live (or synthetic) pods the caller has; recorded pods and the pod names in the Job's SuccessfulCreate events are added, so a pod that
    was gone before any pass listed it is still read. Returns {pod: {"events": lines, "fault": dict|None, "node": str}} for the pods that
    had events. Never raises; reads at most MAX_NAMED pods, and stops at the first unreadable one."""
    from . import state as _m_state
    out = {}
    try:
        ns, job = t["namespace"], s["job"]
        recs = stage_records(t, s)
        nodes, names = {}, []

        def add(n, node=""):
            if n and n not in names:
                names.append(n)
            if n and node:
                nodes[n] = node
        for p in sorted(pods, key=lambda p: (p.get("status") or {}).get("phase") == "Succeeded"):
            if (p.get("status") or {}).get("phase") != "Succeeded":
                add((p.get("metadata") or {}).get("name"), (p.get("spec") or {}).get("nodeName") or "")
        for n, r in recs.items():
            if not r.get("compact"):
                add(n, r.get("node") or "")
        for n in job_pod_names(ns, job, s.get("submitted") or 0):
            add(n)
        for name in names[:MAX_NAMED]:
            rows = events_by_name(ns, name)
            if not rows:
                continue
            fault = fault_of(rows, nodes.get(name, ""))
            out[name] = {"events": _event_lines(rows, name), "fault": fault, "node": nodes.get(name) or (fault or {}).get("node") or event_node(rows)}
        if out:
            _store(t, s, out)
    except Exception as exc:                                # evidence is best effort; a failure must still be classified
        _m_state.log("task %s: pod events not captured: %s: %s" % (t.get("name"), type(exc).__name__, str(exc)[:150]))
    return out


def _store(t, s, out):
    """Merge captured rows into the stage's records, on disk when the task can be written and in the caller's stage copy."""
    from . import state as _m_state
    now = _m_state.now()

    def put(records, attempt):
        changed = False
        for name, row in out.items():
            rec = records.get(name) or {"attempt": attempt, "node": "", "phase": "", "status": {}, "seen": now}
            new = dict(rec, events=row["events"], last=rec.get("last", now))
            if row["fault"]:
                new["fault"] = row["fault"]
            if not new.get("node") and row["node"]:
                new["node"] = row["node"]
            if new != rec or name not in records:
                new["last"] = now
                records[name] = new
                changed = True
        if changed:
            bound(records)
        return changed
    put(s.setdefault("pod_evidence", {}), s.get("attempt", 1))
    on_disk = _disk_records(t, s)
    if on_disk is not None and put({k: dict(v) for k, v in on_disk.items()}, s.get("attempt", 1)):
        def save(cur):
            stage = _m_state.tstage(cur, s["id"])
            put(stage.setdefault("pod_evidence", {}), stage.get("attempt", 1))
        _m_state.task_txn(t["name"], save)


def stage_fault(t, s):
    """The most recent node fault recorded for the stage's pods ({reason, kind, node, message, pod}), or None."""
    best = None
    for name, rec in stage_records(t, s).items():
        f = rec.get("fault")
        if f and (best is None or rec.get("last", 0) >= best[0]):
            best = (rec.get("last", 0), dict(f, pod=name))
    return best[1] if best else None


def node_ready(node):
    """True / False (NotReady or Unknown) / None (cannot be read) for a node's Ready condition."""
    from . import cluster as _m_cluster
    if not node:
        return None
    r = _m_cluster.kubectl("get", "node", node, "-o", "jsonpath={.status.conditions[?(@.type==\"Ready\")].status}", timeout=30)
    if r.returncode or not r.stdout.strip():
        return None
    return r.stdout.strip() == "True"


def report(records):
    """Plain-text section for the saved failure log."""
    if not records:
        return ""
    lines = []
    for name, rec in sorted(records.items()):
        if rec.get("compact"):
            lines.append("%s attempt %s node=%s outcome=%s" % (name, rec.get("attempt"), rec.get("node") or "?", rec.get("outcome"))
                         + "".join(" %s.memory.limit=%s" % (c, row["limit"]) for c, row in sorted((rec.get("limits") or {}).items()) if row.get("limit")))
            continue
        st = rec.get("status") or {}
        bits = ["node=%s" % (rec.get("node") or "?"), "phase=%s" % (rec.get("phase") or "?"), "attempt=%s" % rec.get("attempt")]
        for k in ("reason", "message"):
            if st.get(k):
                bits.append("pod.%s=%s" % (k, st[k]))
        for cname, row in sorted((rec.get("limits") or {}).items()):
            bits.append("%s.memory=%s" % (cname, "/".join("%s %s" % (k, row[k]) for k in ("request", "limit") if row.get(k))))
        for key in ("initContainerStatuses", "containerStatuses"):
            for row in st.get(key) or []:
                for k in ("state", "lastState"):
                    t = (row.get(k) or {}).get("terminated")
                    if t:
                        bits.append("%s.%s=%s" % (row.get("name"), k, ",".join("%s=%s" % (a, b) for a, b in t.items())))
        lines.append("%s %s" % (name, " ".join(bits)))
        f = rec.get("fault")
        if f:
            lines.append("    node-fault: kind=%s reason=%s node=%s%s: %s" % (
                f.get("kind"), f.get("reason"), f.get("node") or rec.get("node") or "?",
                " (also %s)" % ", ".join(r for r in f.get("reasons") or [] if r != f.get("reason")) if len(f.get("reasons") or []) > 1 else "",
                f.get("message") or ""))
        lines += ["    event: " + e for e in rec.get("events") or []]
    return "\n".join(lines) + "\n"
