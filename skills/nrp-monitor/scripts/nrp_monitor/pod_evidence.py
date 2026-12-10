"""Pod evidence captured while the pods still exist.

A pod that ends on a lost node, or is evicted and garbage collected, takes its exit code, reason and events with it, and the
monitor later sees "timed out waiting for the condition" and an empty describe. Each pass reads the pod listing it already has
(cluster.job_pods, one read per Job per pass) and keeps a compact record per pod in the stage: node, pod-level reason and
message (where Evicted shows up), and each container's terminated / lastState.terminated (reason, exit code, finish time).
Warning events are read once per namespace per pass, and only when some pod of a watched Job looks unhealthy.

classify() and save_task_logs() use the record when the pod is gone. The record keeps the Kubernetes status shape, so the
classifier reads live pods and recorded pods through the same code.
"""
import json

MAX_PODS = 60            # records per stage; the unhealthy and newest are kept
MAX_EVENTS = 3           # Warning events kept per pod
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


def snapshot(pod):
    """Compact record of one pod from its listing entry, in the Kubernetes status shape. None without a pod name."""
    meta, status = pod.get("metadata") or {}, pod.get("status") or {}
    if not meta.get("name"):
        return None
    rec = {"node": (pod.get("spec") or {}).get("nodeName") or "", "phase": status.get("phase") or ""}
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
    for k in ("node", "phase"):
        if new.get(k):
            out[k] = new[k]
    status = dict(old.get("status") or {})
    for k, v in (new.get("status") or {}).items():
        status[k] = v
    out["status"] = status
    return out


def _event_lines(events, pod):
    rows = [e for e in events if (e.get("involvedObject") or {}).get("name") == pod]
    rows.sort(key=lambda e: e.get("lastTimestamp") or e.get("eventTime") or "")
    seen, out = set(), []
    for e in rows:
        line = ("%s: %s" % (e.get("reason") or "?", " ".join(str(e.get("message") or "").split())))[:200]
        if line not in seen:
            seen.add(line)
            out.append(line)
    return out[-MAX_EVENTS:]


def _warning_events(ns):
    """Warning events of the namespace's pods, one read per pass (cluster._cached); [] when unreadable."""
    from . import cluster as _m_cluster

    def read():
        r = _m_cluster.kubectl("-n", ns, "get", "events", "--field-selector", "type=Warning,involvedObject.kind=Pod", "-o", "json",
                               timeout=30)
        try:
            return json.loads(r.stdout or "{}").get("items", []) if r.returncode == 0 else []
        except ValueError:
            return []
    return _m_cluster._cached(("events", ns), read)


def update(records, pods, attempt, now, events=None):
    """Merge one listing into `records` ({pod name: record}). `events` is a callable returning the namespace's Warning events and
    is only called when a pod looks unhealthy and has none recorded. Returns True when something changed."""
    changed, cached = False, None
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
        if unhealthy(rec) and not rec.get("events") and events is not None:
            cached = events() if cached is None else cached
            lines = _event_lines(cached, name)
            if lines:
                rec["events"] = lines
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
                         "last": rec.get("last", 0), **({"reason": st["reason"]} if st.get("reason") else {})}
        changed = True
    old = sorted((n for n, r in records.items() if r.get("compact")), key=lambda n: records[n].get("last", 0))
    for name in old[:max(0, len(old) - KEEP_COMPACT)]:
        del records[name]
        changed = True
    return changed


def classify_record(rec):
    """'oom' | 'evicted' | 'exit N' | 'quiet' (no termination evidence) for one record."""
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
    return "exit %s" % code if code is not None else "quiet"


def synthetic_pods(records, live_names):
    """Pod-shaped dicts for recorded pods that are not in the live listing, so the classifier treats them like live ones."""
    out = []
    for name, rec in (records or {}).items():
        if name in live_names or rec.get("compact"):
            continue
        out.append({"metadata": {"name": name}, "spec": {"nodeName": rec.get("node") or None},
                    "status": dict(rec.get("status") or {}), "recorded": True, "events": rec.get("events") or []})
    return out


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
    """Record this pass's pod listing for a watched stage. Reads nothing beyond the cached per-Job pod listing (plus one cached
    Warning-event read when a pod looks unhealthy). Never raises: evidence is best effort."""
    from . import cluster as _m_cluster
    from . import state as _m_state
    try:
        pods = _m_cluster.job_pods(t["namespace"], s["job"]) if pods is None else pods
        if not pods:
            return False
        probe = dict(s.get("pod_evidence") or {})
        attempt, now = s.get("attempt", 1), _m_state.now()
        if not update(dict((k, dict(v)) for k, v in probe.items()), pods, attempt, now, events=None):
            return False                                   # nothing new: no event read, no write

        def save(cur):
            stage = _m_state.tstage(cur, s["id"])
            records = stage.setdefault("pod_evidence", {})
            update(records, pods, stage.get("attempt", 1), now, events=lambda: _warning_events(t["namespace"]))
            bound(records)
            if not records:
                stage.pop("pod_evidence", None)
        _m_state.task_txn(t["name"], save)
        return True
    except Exception as exc:                                # a Tier 0 helper must never stop the pass
        _m_state.log("task %s: pod evidence not recorded: %s: %s" % (t.get("name"), type(exc).__name__, str(exc)[:150]))
        return False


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
            lines.append("%s attempt %s node=%s outcome=%s" % (name, rec.get("attempt"), rec.get("node") or "?", rec.get("outcome")))
            continue
        st = rec.get("status") or {}
        bits = ["node=%s" % (rec.get("node") or "?"), "phase=%s" % (rec.get("phase") or "?"), "attempt=%s" % rec.get("attempt")]
        for k in ("reason", "message"):
            if st.get(k):
                bits.append("pod.%s=%s" % (k, st[k]))
        for key in ("initContainerStatuses", "containerStatuses"):
            for row in st.get(key) or []:
                for k in ("state", "lastState"):
                    t = (row.get(k) or {}).get("terminated")
                    if t:
                        bits.append("%s.%s=%s" % (row.get("name"), k, ",".join("%s=%s" % (a, b) for a, b in t.items())))
        lines.append("%s %s" % (name, " ".join(bits)))
        lines += ["    warning: " + e for e in rec.get("events") or []]
    return "\n".join(lines) + "\n"
