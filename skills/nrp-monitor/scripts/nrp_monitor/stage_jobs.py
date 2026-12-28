"""Stage Job lifecycle: manifest resources, diagnostics, guarded submission and replacement.

Sizing evidence belongs to sizing.py; task state transitions stay in task/model.py.
All destructive action guards retain fresh single-Job reads.
"""
import contextlib
import datetime
import fcntl
import hashlib
import json
import re
import subprocess
import tempfile
from pathlib import Path


EVIDENCE_HEAD = "## recorded pod evidence (captured by the monitor while the pods existed)"

# Line 1 of every saved archive (logs/JOB-aN.txt). Format 1 (before this line existed) had three sections: logs, describe job, describe pods.
# Format 2 = this line, the same three sections, then the optional evidence section above. Consumers must ignore sections they do not know.
# A new section bumps the format; the events and node faults found for a pod belong in the evidence section.
ARCHIVE_FORMAT_LINE = "nrp-monitor-archive-format: %d"


def archive_format_line():
    from . import state as _m_state  # Local import breaks orchestration cycle; patches stay on the defining module.
    return ARCHIVE_FORMAT_LINE % _m_state.ARCHIVE_FORMAT


def job_attempt(s):
    """The attempt number of the Job that exists under the stage's name. A resumed stage is `pending` with its attempt already raised
    while the Job of the attempt before it still stands, so that Job belongs to attempt - 1."""
    attempt = s.get("attempt", 1)
    return max(1, attempt - 1) if s["state"] == "pending" and s.get("submitted") else attempt


def save_task_logs(t, s, reason, attempt=None):
    from . import cluster as _m_cluster  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import notify as _m_notify  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import state as _m_state  # Local import breaks orchestration cycle; patches stay on the defining module.
    ns, job = t["namespace"], s["job"]
    attempt = attempt or s.get("attempt", 1)
    p = _m_state.task_dir(t["name"]) / "logs" / ("%s-a%d.txt" % (job, attempt))
    if reason != "Job succeeded" and p.exists() and p.stat().st_size > 200:
        text = p.read_text()
        from . import pod_evidence as _m_pod_evidence  # Local import breaks orchestration cycle; patches stay on the defining module.
        _m_pod_evidence.capture(t, s, _m_cluster.job_pods(ns, job))         # events by pod name, kept in the stage's records
        recorded = _m_pod_evidence.report(_m_pod_evidence.stage_records(t, s))
        if recorded and EVIDENCE_HEAD not in text:               # saved before the evidence existed: add it, keep the logs as they were
            text += "\n%s\n%s" % (EVIDENCE_HEAD, recorded[-20000:])
            if not text.startswith("nrp-monitor-archive-format:"):    # a format 1 archive that gained the fourth section is format 2
                text = archive_format_line() + "\n" + text
            p.write_text(text[-120000:])
        return str(p), text
    parts, logtxt = ["# task %s stage %s job %s attempt %d  saved %s\n# reason: %s\n" % (t["name"], s["id"], job, attempt, _m_state.iso(), reason)], ""
    for title, args in (("logs (last 300 lines)", ["logs", "job/" + job, "--all-containers", "--tail=300"]),
                        ("describe job", ["describe", "job", job]),
                        ("describe pods", ["describe", "pods", "-l", "job-name=" + job])):
        try:
            r = _m_cluster.kubectl("-n", ns, *args, timeout=120)
            body = r.stdout if r.returncode == 0 else "(kubectl failed rc=%d: %s)\n%s" % (r.returncode, r.stderr.strip()[:200], r.stdout)
        except Exception as e:
            body = "(kubectl error: %s)" % str(e)[:150]
        if title.startswith("logs"):
            logtxt = body
        parts.append("\n## %s\n%s" % (title, body[-40000:]))
    from . import pod_evidence as _m_pod_evidence  # Local import breaks orchestration cycle; patches stay on the defining module.
    if reason != "Job succeeded":                                  # events outlive the pod by about an hour: read them by pod name now
        _m_pod_evidence.capture(t, s, _m_cluster.job_pods(ns, job))
    recorded = _m_pod_evidence.report(_m_pod_evidence.stage_records(t, s))
    if recorded:                                                   # the pods may be gone: this is what the monitor saw while they existed
        parts.append("\n%s\n%s" % (EVIDENCE_HEAD, recorded[-20000:]))
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(archive_format_line() + "\n" + "".join(parts)[-120000:])      # line 1 is the format version, never cut by the size bound
    if reason == "Job succeeded":
        outputs = dict(re.findall(r"^([A-Z][A-Z0-9_]{2,40})=(\S+)$", logtxt, re.M))
        (p.parent / s["id"]).mkdir(exist_ok=True)
        _m_notify.write_json(p.parent / s["id"] / "outputs.json", outputs)
        _m_state.task_txn(t["name"], lambda cur: _m_state.tstage(cur, s["id"]).update(outputs=outputs))
    return str(p), logtxt


@contextlib.contextmanager
def submit_slot():
    """Serialize the check and submit across local CLI and scheduler processes."""
    from . import state
    state.STATE.mkdir(parents=True, exist_ok=True)
    with (state.STATE / "submit.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


GPU_REDESIGN_REQUIRED = "GPU stage failed under NRP's 40% floor; resubmit needs a redesign"


def job_fingerprint(doc):
    """Digest of the parsed manifest, including the shipped code digest in its environment."""
    return hashlib.sha256(json.dumps(doc, sort_keys=True).encode()).hexdigest()


def gpu_retry_unchanged(stage, doc):
    if "gpu_stopped_fingerprint" not in stage:
        return False
    stopped = stage["gpu_stopped_fingerprint"]
    # None: the manifest could not be read at the stop, so there is nothing to compare; do not block a redesigned stage forever.
    return stopped is not None and stopped == job_fingerprint(doc)


JOB_WAIT = "waiting: Job "
JOB_STATE_WORDS = {"ok": "Complete", "FAILED": "Failed", "running": "running", "pending": "pending", "error": "state unknown"}


def job_is_ours(t, s, live):
    """(True, basis) when the existing Job is provably this stage's own; (False, why not) otherwise.
    Ours = it carries the monitor's owner label, or task state records that this stage was submitted (a recorded attempt) and the Job was
    created no later than that submit (a same-name Job made by hand afterwards is not ours). The kubectl delete behind this still checks
    the NRP username annotation and the Job's UID (cluster.delete_owned_job)."""
    from . import state as _m_state  # Local import breaks orchestration cycle; patches stay on the defining module.
    meta = live.get("metadata") or {}
    if (meta.get("labels") or {}).get(_m_state.OWNER_LABEL_KEY) == _m_state.OWNER_LABEL:
        return True, "it carries the monitor's %s label" % _m_state.OWNER_LABEL_KEY
    submitted = s.get("submitted")
    if not submitted:
        return False, "this stage was never submitted by the monitor and the Job has no %s label" % _m_state.OWNER_LABEL_KEY
    try:
        created = datetime.datetime.fromisoformat(str(meta["creationTimestamp"]).replace("Z", "+00:00")).timestamp()
    except (KeyError, ValueError):
        return False, "the Job has no readable creation time to match against the recorded submit"
    if created > submitted + 120:
        return False, "the Job was created at %s, after the recorded submit of this stage at %s" % (_m_state.iso(created), _m_state.iso(submitted))
    return True, "recorded in task state: stage %s attempt %d was submitted by the monitor" % (s["id"], job_attempt(s))


JOB_WAIT_WAKE_S = 2 * 3600        # a same-name Job that still stands in the way after this long wakes the coordinator, once


def _wait_for_job(n, s, st_, why=""):
    """A same-name Job stands in the way: say so (task event + log, once per change), keep the stage pending, never fail the task.
    After JOB_WAIT_WAKE_S of waiting the coordinator chat is woken once (the existing Tier 3 wake) so the wait cannot go on unseen."""
    from . import ladder as _m_ladder  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import state as _m_state  # Local import breaks orchestration cycle; patches stay on the defining module.
    msg = "%s%s still exists (%s)%s" % (JOB_WAIT, s["job"], JOB_STATE_WORDS[st_], "; " + why if why else "")
    out = {}
    def put(cur):
        stage = _m_state.tstage(cur, s["id"])
        if stage.get("job_wait") != msg:
            stage["job_wait"] = msg
            _m_state.tev(cur, "stage %s %s" % (s["id"], msg))
        since = stage.setdefault("job_wait_since", _m_state.now())
        if _m_state.now() - since >= JOB_WAIT_WAKE_S and not stage.get("job_wait_woken"):
            stage["job_wait_woken"] = _m_state.now()
            out["since"] = since
    _m_state.task_txn(n, put)
    if out:
        _m_ladder.to_coordinator(
            n, "stage %s has waited %s for same-name Job %s: %s. The monitor never deletes a Job that is not provably its own, and it waits "
               "without limit, so this wake is sent once. Decide: delete or rename that Job yourself if it is yours to remove (the stage then "
               "submits on the next pass), give this stage a new Job name, or cancel the task." % (
                   s["id"], _m_state.ago(out["since"]), s["job"], msg[len(JOB_WAIT):]), deputy=False)
    return False, msg


def do_submit(n, sid, reason, by):
    """Submit a stage's manifest. A failed stage = a retry (budgets enforced here, whoever asks). Returns (ok, message)."""
    with submit_slot():
        return _do_submit(n, sid, reason, by)


def _do_submit(n, sid, reason, by):
    from .task import model as _m_model  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import cluster as _m_cluster  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import code_shipping
    from . import decisions as _m_decisions  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import ladder as _m_ladder  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import pod_evidence as _m_pod_evidence  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import red_alert as _m_red_alert  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import sizing as _m_sizing  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import state as _m_state  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import tier0 as _m_tier0  # Local import breaks orchestration cycle; patches stay on the defining module.
    from .task import registry as _m_task_registry  # Local import breaks orchestration cycle; patches stay on the defining module.
    if _m_ladder.terminal_task(n):
        return False, "task is terminal"
    t = _m_state.task_load(n)
    s, ns, f = _m_state.tstage(t, sid), t["namespace"], t.get("failure")
    retry = s["state"] == "failed"
    if s["state"] not in ("pending", "failed"):
        return False, "stage %s is %s, nothing to submit" % (sid, s["state"])
    if retry:
        if not f or f["stage"] != sid:
            return False, "stage %s has no recorded failure" % sid
        used = len(t["attempts"][t.get("budget_from", 0):])
        cls_used = _m_ladder.class_retries(t, f)
        if used >= t["max_retries"]:
            return False, "RETRY CAP REACHED (%d of %d). Do not resubmit; report STOPPED with the diagnosis." % (used, t["max_retries"])
        if cls_used >= _m_state.failure_class(f["cls"])["budget"]:
            return False, "%s RETRY BUDGET USED (%d). Report STOPPED with the diagnosis." % (f["cls"], cls_used)
    checkpoint = _m_state.task_dir(n) / "agent-manifests.json"
    if checkpoint.exists():
        errors = _m_task_registry.validate_agent_manifests(n)
        if errors:
            return False, "manifest edit rejected: " + "; ".join(errors)
    probs = _m_task_registry.manifest_check(s["manifest"], ns, s["job"])
    if probs:
        return False, "manifest refused: " + "; ".join(probs)
    doc = _m_task_registry.manifest_doc(s["manifest"])
    hold = code_shipping.pin_hold(t, s, doc)                                           # an unfilled code pin is never submitted, whatever the timing
    if hold:
        return False, hold
    if gpu_retry_unchanged(s, doc):
        return False, GPU_REDESIGN_REQUIRED
    fingerprint = job_fingerprint(doc)
    gx = _m_task_registry.gpu_expired(s)
    if gx:
        return False, gx + ". Report STOPPED; do not resubmit."
    if _m_red_alert.red_alert():                                                       # account RED ALERT: nothing new is created until NRP's dry-run accepts
        def hold(t):
            _m_model.transition(t, "block")
            if "pending" not in t:
                _m_state.tev(t, "submit of %s HELD: NRP RED ALERT (NRP refuses new pods on the account); sent when NRP's dry-run accepts" % s["job"])
            t.setdefault("pending", {"stage": sid, "reason": reason, "by": by, "since": _m_state.now(), "refusal": "NRP RED ALERT hold",
                                     "checked": _m_state.now(), "offenders": [], "hold": "red-alert"})
        _m_state.task_txn(n, hold)
        return True, ("HELD: NRP RED ALERT, NRP is refusing new pods on the account. The monitor sends this submit when its dry-run "
                      "accepts again. Do not retry yourself; resize or delete low pods instead.")
    doc = _m_task_registry.manifest_doc(s["manifest"])
    ledger = _m_sizing.account_ledger(ns, fresh=True)
    try:
        prepared = _m_sizing.prepare_submission(t, s, doc, ledger)
        sizing, wave = prepared["sizing"], prepared["wave"]
    except _m_sizing.SizingHold as exc:
        return False, "SIZING HOLD: " + str(exc)
    zero = _m_sizing.zero_node_reason(doc)
    if zero:
        _m_ladder.task_fail(n, sid, "unschedulable", "zero-nodes", zero)
        _m_ladder.to_coordinator(n, zero, deputy=False)
        return False, zero
    st_ = _m_cluster.job_state(s["job"], ns)
    if st_ in ("running", "pending", "error"):
        return _wait_for_job(n, s, st_)
    live = None
    if st_ in ("ok", "FAILED"):                                    # a finished Job holds the name: ours (delete it) or not (wait)
        live, err = _m_cluster.job_object(s["job"], ns)
        if err:
            return _wait_for_job(n, s, "error", err)
        if live is not None:
            ours, basis = job_is_ours(t, s, live)
            if not ours:
                return _wait_for_job(n, s, st_, "it is not provably this task's own (%s), so the monitor never deletes it" % basis)
    try:
        bundle = code_shipping.ensure_bundle(t, s, doc)
    except (_m_state.ChainError, ValueError, OSError, subprocess.TimeoutExpired) as exc:
        return False, "code bundle refused: %s" % exc
    hold = code_shipping.pin_hold(t, s, doc)                       # the exact document that is applied, re-checked before anything is deleted or created
    if hold:
        return False, hold
    if bundle:
        _m_state.task_txn(n, lambda task: code_shipping.record_bundle(task, s["job"], bundle))
    for resource in (doc, doc["spec"]["template"]):
        metadata = resource.get("metadata") or {}
        resource["metadata"] = metadata
        labels = metadata.get("labels") or {}
        metadata["labels"] = labels
        labels.setdefault(_m_state.OWNER_LABEL_KEY, _m_state.OWNER_LABEL)
    if s.get("sizing_canary"):                    # canary only: one failed index must not delete the pods still measuring
        _m_sizing.render_canary_indexes(doc)
    if live is not None:
        old_attempt = job_attempt(s)
        d = delete_stage_job(t, s, "before resubmit")
        if d.returncode and "NotFound" not in d.stderr:
            return _wait_for_job(n, s, st_, "it could not be deleted: " + d.stderr.strip()[:150])
        if not d.returncode:
            saved = "logs saved to %s" % (_m_state.task_dir(n) / "logs" / ("%s-a%d.txt" % (s["job"], old_attempt)))
            _m_state.task_txn(n, lambda cur: _m_state.tev(cur, "deleted old %s Job %s (attempt %d, %s) before resubmit; %s" % (
                JOB_STATE_WORDS[st_], s["job"], old_attempt, basis, saved)))
    # Shared exclusions live only in the submitted copy: expiry must restore capacity.
    for node in _m_cluster.bad_nodes(gpu=_m_tier0.doc_wants_gpu(doc)):     # a CPU stage ignores GPU-lost entries
        _m_tier0.exclude_node(doc, node)
    with tempfile.TemporaryDirectory(prefix="nrp-submit-") as td:
        path = str(Path(td) / "job.json")
        _m_task_registry.manifest_write(path, doc)
        res = _m_cluster.apply_manifest(ns, path)
    if res == "blocked":
        def b(t):
            _m_model.transition(t, "block")
            if "pending" not in t:
                _m_state.tev(t, "submit of %s BLOCKED (account utilization or quota); the monitor checks the namespace once, wakes the coordinator, "
                       "and re-applies when the offenders change" % s["job"])
            t.setdefault("pending", {"stage": sid, "reason": reason, "by": by, "since": _m_state.now(), "refusal": _m_state.LAST_BLOCK.get("msg", "")[:300]})
            if _m_red_alert.red_alert():                                           # the RED ALERT wakes the offenders' owners; no per-task episode
                t["pending"].update(checked=_m_state.now(), offenders=[], hold="red-alert")
        _m_state.task_txn(n, b)
        _m_cluster.block_episode(n)
        return True, ("BLOCKED: NRP refused the submit (utilization block or quota). The monitor checked the namespace once and woke the "
                      "coordinator; it re-applies only when the offender set changes. Do not retry yourself.")
    if res.startswith(code_shipping.RESHIP_WAIT):                   # apply_manifest's own last check found unfilled pins
        return False, res
    if res != "ok":
        return False, "kubectl apply failed: %s" % res

    def ok(t):
        s2, f2 = _m_state.tstage(t, sid), t.get("failure")
        if retry and f2:
            t["attempts"].append({"stage": sid, "job": s2["job"], "cls": f2["cls"], "sig": f2["sig"], "detail": f2["detail"][:200],
                                  "fix": " ".join(reason.split())[:300], "by": by, "ts": _m_state.now(), "fingerprint": f2.get("fingerprint") or _m_decisions.fingerprint(t, f2),
                                  "resources_changed": f2.get("resource_values") is not None and f2["resource_values"] != resource_values(doc),
                                  "resource_template": resource_template(doc) if f2["cls"] == "resources" else None})
            s2["attempt"] = s2.get("attempt", 1) + 1
            if s2.get("pod_evidence"):                                # earlier attempts keep node + outcome only (details are in the saved logs)
                _m_pod_evidence.compact(s2["pod_evidence"], s2["attempt"])
            t["failure"] = None
        s2.update(state="running", submitted=_m_state.now(), submitted_job_fingerprint=fingerprint,
                  submitted_resources=resource_values(doc))
        for key in ("gpu_stopped_fingerprint", "gpu_stop_notified", "gpu_ramp_up_logged", "gpu_warm_pods", "gpu_query_failures"):
            s2.pop(key, None)
        if sizing:
            if (s2.get("sizing_applied") or {}).get("record") != sizing["record"]:
                s2.pop("sizing_fleet", None)
            s2.update(sizing_applied=sizing, coordinator_sized=_m_state.now())
            for name, c in (sizing.get("cpu") or {}).items():
                _m_state.tev(t, "sizing %s/%s: %s" % (sid, name, _m_sizing.cpu_text(c)))
            if s2.get("sizing_oom_pending") == sizing["record"]:          # the one raised retry after an OOM: stale from now on
                s2["sizing_stale"] = s2.pop("sizing_oom_pending")
        s2.pop("sizing_hold", None)
        for key in ("job_wait", "job_wait_since", "job_wait_woken", "reship_wait"):
            s2.pop(key, None)
        s2.pop("wave", None)
        if wave:
            wave["stepped"] = _m_state.now()
            s2["wave"] = wave
        history = s2.setdefault("submitted_code_history", [])
        for info in (s2.get("submitted_code"), s2.get("done_code"), bundle):
            if info and info not in history:
                history.append(info)
        if bundle:
            s2["submitted_code"] = bundle
        else:
            s2.pop("submitted_code", None)
        s2.pop("done_code", None)
        s2.pop("done_ts", None)
        s2.pop("pod_started", None)
        s2["dl"] = {"resubmits": (s2.get("dl") or {}).get("resubmits", 0)}      # a new Job gets fresh deadline tracking (Tier 0, deadline_watch)
        for key in ("nrp_flag_since", "nrp_woken", "nrp_stopped", "nrp_stop_observation", "sizing_windows"):
            s2.pop(key, None)
        s2.pop("util_deleted", None)
        if (t.get("util_event") or {}).get("stage") == sid:
            t.pop("util_event", None)
        t.pop("pending", None)
        _m_model.transition(t, "resubmit" if retry else "submit",
                            "submitted %s (attempt %d) by %s: %s" % (s2["job"], s2["attempt"], by, reason[:200]))
    _m_state.task_txn(n, ok)
    _m_task_registry.agent_manifest_checkpoint(n)
    from . import sizing_health
    pods = doc["spec"].get("completions", doc["spec"].get("parallelism", 1))
    if sizing:
        sizing_health.event("fanout-record", pods=pods)
    elif _m_sizing.is_fanout(s, doc) and not s.get("sizing_canary"):
        sizing_health.event("fanout-legacy", pods=pods)
    return True, "SUBMITTED %s attempt %d (retries used %d of %d)" % (s["job"], _m_state.tstage(_m_state.task_load(n), sid)["attempt"],
                                                                       len(_m_state.task_load(n)["attempts"]), t["max_retries"])


def submitted_size(s):
    """What the running Job was submitted with; older records have only the applied sizing, else the manifest."""
    from .task import registry as _m_task_registry
    live = s.get("submitted_resources")
    if not live:
        applied = (s.get("sizing_applied") or {}).get("resources") or {}
        live = resource_values(_m_task_registry.manifest_doc(s["manifest"]))
        for c in live:
            for kind in ("requests", "limits"):
                c[kind].update((applied.get(c["name"]) or {}).get(kind) or {})
    return live


def utilization_restart(n, sid=None, cpu=None, mem=None, container_resources=None, coordinator_sized=False):
    """Explicit replacement, without a failure or retry. Delete only a registered stage Job."""
    from . import ladder as _m_ladder
    from . import notify as _m_notify
    from . import sizing as _m_sizing
    from . import state as _m_state
    from .task import registry as _m_task_registry
    from .task import model as _m_model
    t = _m_state.task_load(n)
    if not t or _m_ladder.terminal_task(n):
        return False, "task missing or terminal"
    candidates = [s for s in t["stages"] if s["state"] == "running"]
    s = _m_state.tstage(t, sid) if sid else (candidates[0] if len(candidates) == 1 else None)
    if s and s["state"] == "failed":
        return False, "stage %s is failed: resume the stage first (`task resume %s`), then resize" % (s["id"], n)
    if not s or s["state"] not in ("running", "pending"):
        return False, "select a running or pending stage"
    problems = _m_task_registry.manifest_configmap_problems(s["manifest"])
    if problems:
        return False, "manifest refused: " + "; ".join(problems)
    doc = _m_task_registry.manifest_doc(s["manifest"])
    from . import code_shipping
    hold = code_shipping.pin_hold(t, s, doc)                       # the replacement could not be submitted: do not delete the Job that is running
    if hold:
        return False, hold
    import math
    for value, parse in ((cpu, _m_sizing.cpu_quantity), (mem, _m_sizing.mem_bytes)):
        if value is None:
            continue
        try:
            parsed = parse(str(value)) or 0
            if not math.isfinite(parsed) or parsed <= 0:
                return False, "resources must be positive finite quantities"
        except (ValueError, TypeError, OverflowError):
            return False, "invalid resource quantity"
    old_text = resource_text(doc)
    if not coordinator_sized:
        why = below_peak_floor(t, s, doc, cpu, mem, container_resources)
    else:
        why = below_killed_limit(t, s, doc, mem, container_resources)       # the one check on a coordinator's own resize: 1.3 x the limit that was killed
    if why:
        return False, why
    for c in doc["spec"]["template"]["spec"]["containers"]:
        sized = (container_resources or {}).get(c["name"], {})
        for key, value in (("cpu", sized.get("cpu", cpu)), ("memory", sized.get("memory", mem))):
            if value is not None:
                # A sized container may carry its own limit (cpu_limit / memory_limit: the limit is up to 1.2 x the request);
                # otherwise the value is both request and limit.
                for kind in ("requests", "limits"):
                    c.setdefault("resources", {}).setdefault(kind, {})[key] = str(
                        sized.get(key + "_limit") or value if kind == "limits" else value)
    from . import sizing_health
    if sizing_health.breaker_active() and not coordinator_sized:
        return False, "sizing circuit breaker is observe-only"
    live = submitted_size(s)
    def amount(key, value):
        try:
            return (_m_sizing.cpu_quantity if key == "cpu" else _m_sizing.mem_bytes)(str(value))
        except (ValueError, TypeError):
            return None
    def amounts(values):
        return [(c["name"], kind, key, amount(key, value))
                for c in values for kind in ("requests", "limits") for key, value in sorted(c[kind].items())]
    old, new = amounts(live), amounts(resource_values(doc))
    noop = [a[:3] for a in old] == [a[:3] for a in new] and all(          # an unreadable quantity counts as different
        a[3] is not None and b[3] is not None and (a[3] == b[3] or abs(b[3] - a[3]) < .05 * a[3]) for a, b in zip(old, new))
    if noop and s["state"] == "running" and (cpu or mem or container_resources):
        return False, "proposed resources equal the current ones (each within 5%): not restarted"
    new_text = resource_text(doc)
    replacement = f"{n}/{s['id']}/{s.get('attempt', 1) + 2}"
    r = delete_stage_job(t, s, "utilization restart")
    if r.returncode and "NotFound" not in r.stderr:
        return False, "could not delete old Job: " + r.stderr[:150]
    _m_task_registry.manifest_write(s["manifest"], doc)
    def reset(cur):
        stage = _m_state.tstage(cur, s["id"])
        stage.update(state="pending", attempt=stage.get("attempt", 1) + 1, sizing_replacement=replacement)
        if coordinator_sized:
            stage.pop("cpu_rule", None)
            stage["coordinator_sized"] = _m_state.now()
            if mem is not None or any("memory" in v for v in (container_resources or {}).values()):
                # An explicit memory resize: at submit it stands over the sizing record and the OOM floor (sizing.explicit_resize).
                stage["explicit_resize"] = {"ts": stage["coordinator_sized"], "resources": resource_values(doc)}
        for key in ("nrp_flag_since", "nrp_woken", "nrp_stopped", "nrp_stop_observation", "sizing_windows", "submitted"):
            stage.pop(key, None)
        cur.pop("util_event", None)
        cur["webhook_outbox"] = []
        _m_model.transition(cur, "release")
        _m_state.tev(cur, "utilization restart stage %s %s (was %s) (no retry)" % (s["id"], new_text, old_text))
    _m_state.task_txn(n, reset)
    sizing_health.event("restart", replacement=replacement, noop=noop)
    sizing_health.check_breaker()
    _m_notify.digest("util-restart", "stage %s %s (was %s)" % (s["id"], new_text, old_text), n)
    return True, "restart queued for next pass"


def resource_text(doc):
    """The sizes a manifest asks for, as logged: `cpu=REQ/LIMIT memory=REQ/LIMIT` per container (one container: no name)."""
    def one(res):
        def pair(key):
            req, lim = res.get("requests", {}).get(key), res.get("limits", {}).get(key)
            return "%s" % req if req == lim else "%s/%s" % (req, lim)
        return "cpu=%s memory=%s" % (pair("cpu"), pair("memory"))
    cs = doc["spec"]["template"]["spec"]["containers"]
    return one(cs[0].get("resources", {})) if len(cs) == 1 else "; ".join(
        "%s %s" % (c["name"], one(c.get("resources", {}))) for c in cs)


def _oom_gi(t, s):
    """The largest OOM limit on record for the stage, in GiB, wrong values corrected to the limit the pod ran with."""
    from . import sizing as _m_sizing
    return max([b / 2**30 for b, _ in _m_sizing.effective_oom_limits(t, s)] + [0])


def below_killed_limit(t, s, doc, mem, container_resources):
    """A coordinator's resize after an OOM is refused when its memory limit is under 1.3 x the limit the pod was really killed at (the
    true limit: a stale `oom@4Gi` is read as the limit from the applied sizing or the pod, sizing.effective_oom_limits). Returns the
    reason with the numbers, or ""."""
    import math
    from . import sizing as _m_sizing
    from . import state as _m_state
    killed, source = max(_m_sizing.effective_oom_limits(t, s), default=(0, ""), key=lambda x: x[0])
    if not killed:
        return ""
    need = math.ceil(killed * _m_state.OOM_FACTOR)
    for c in doc["spec"]["template"]["spec"]["containers"]:
        sized = (container_resources or {}).get(c["name"], {})
        asked = sized.get("memory_limit") or sized.get("memory", mem)
        if asked is None:
            continue
        have = _m_sizing.mem_bytes(str(asked)) or 0
        if have < need:
            return ("refused: %s memory limit %s (%s) is below %s x the killed limit %s = %s (%s); resize to at least %s"
                    % (c["name"], asked, _m_sizing.mem_shown(have), _m_state.OOM_FACTOR, _m_sizing.mem_shown(killed),
                       _m_sizing.mem_shown(need), source, _m_sizing.mem_shown(need)))
    return ""


def below_peak_floor(t, s, doc, cpu, mem, container_resources):
    """A monitor-chosen restart never sets memory below the memory rule applied to the largest memory the pod has shown (stored RSS
    peaks, OOM limits, saved memory.peak) or below the stage's recorded size. Returns the reason to refuse, or "". A coordinator's
    own `resize` (coordinator_sized) is not checked."""
    from . import sizing as _m_sizing
    cs = doc["spec"]["template"]["spec"]["containers"]
    fleet = _m_sizing.pod_count(doc)
    for i, c in enumerate(cs):
        sized = (container_resources or {}).get(c["name"], {})
        asked = {"requests": sized.get("memory", mem), "limits": sized.get("memory_limit") or sized.get("memory", mem)}
        if asked["requests"] is None:
            continue
        if i == 0:
            floor = _m_sizing.memory_floor(t, s, c["name"], fleet, rss_peaks=(s.get("memory_rss_peaks_gi") or {}).values(),
                                           oom_gi=_oom_gi(t, s), single=len(cs) == 1)
        else:
            floor = _m_sizing.memory_floor(t, s, c["name"], fleet, oom_gi=_oom_gi(t, s))
        if not floor:
            continue
        for kind, value, need in (("request", asked["requests"], floor[0]), ("limit", asked["limits"], floor[1])):
            have = (_m_sizing.mem_bytes(str(value)) or 0) / _m_sizing.MIB
            if have + 1e-6 < need:
                return ("refused: %s memory %s %s is below the largest peak seen so far (P=%.2f GiB; the rule needs at least %dMi)"
                        % (c["name"], kind, value, floor[2] / 2**30, need))
    return ""


def resource_values(doc):
    return [{"name": c.get("name", ""), **{kind: {key: value for key, value in
            c.get("resources", {}).get(kind, {}).items() if key in ("cpu", "memory")}
            for kind in ("requests", "limits")}}
            for c in doc["spec"]["template"]["spec"]["containers"]]


def resource_template(doc):
    values = resource_values(doc)
    containers = doc["spec"]["template"]["spec"]["containers"]
    return [{"name": value["name"], "image": container.get("image"),
             "resources": {kind: value[kind] for kind in ("requests", "limits")}}
            for value, container in zip(values, containers)]


def propagate_resources(t, source):
    """Explicit resource_group asserts compatible templates; only raise CPU/memory in files."""
    from . import state as _m_state  # Local import breaks orchestration cycle; patches stay on the defining module.
    from .task import registry as _m_task_registry  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import sizing as _m_sizing
    group = source.get("resource_group")
    proof = next((x for x in reversed(t.get("attempts", [])) if x.get("stage") == source["id"]
                  and x.get("cls") == "resources"), {})
    if (source.get("state") != "done" or not group or not proof.get("resources_changed")
            or proof.get("by") not in ("tier0", "agent", "monitor") or not proof.get("resource_template")):
        return
    try:
        # Propagate what actually ran, even if a review edited the manifest for later runs.
        src = proof["resource_template"]
        signature = [(c["name"], c.get("image")) for c in src]
        for sibling in t["stages"]:
            if sibling["id"] == source["id"] or sibling["state"] == "done" or sibling.get("resource_group") != group:
                continue
            try:
                doc = _m_task_registry.manifest_doc(sibling["manifest"])
                dst = doc["spec"]["template"]["spec"]["containers"]
                if [(c["name"], c.get("image")) for c in dst] != signature:
                    continue
                changes = []
                for a, b in zip(src, dst):
                    for kind in ("requests", "limits"):
                        for resource in ("cpu", "memory"):
                            value = a.get("resources", {}).get(kind, {}).get(resource)
                            old = b.get("resources", {}).get(kind, {}).get(resource)
                            parse = _m_sizing.mem_bytes if resource == "memory" else _m_sizing.cpu_quantity
                            if value is not None and (old is None or parse(str(value)) > parse(str(old))):
                                b.setdefault("resources", {}).setdefault(kind, {})[resource] = value
                                changes.append("%s.%s.%s=%s" % (b["name"], kind, resource, value))
                if changes:
                    _m_task_registry.manifest_write(sibling["manifest"], doc)
                    _m_state.tev(t, "resource propagation %s -> %s (manifest only): %s" % (source["id"], sibling["id"], ", ".join(changes)))
            except (OSError, ValueError, KeyError, TypeError) as e:
                _m_state.tev(t, "resource propagation to %s skipped: %s" % (sibling["id"], e))
    except (OSError, ValueError, KeyError, TypeError) as e:
        _m_state.tev(t, "resource propagation from %s skipped: %s" % (source["id"], e))


def delete_stage_job(t, s, reason):
    """Save the Job's logs and pod evidence (under the attempt the Job belongs to) before deleting its registered Job; return raw kubectl
    result. Nothing is deleted when the saved record is missing."""
    import subprocess as _sp
    from . import cluster as _m_cluster
    attempt = job_attempt(s)
    saved = save_task_logs(t, s, reason, attempt)
    path = saved[0] if isinstance(saved, tuple) and saved else None
    if path is not None and not Path(path).exists():
        return _sp.CompletedProcess([], 1, "", "refused to delete Job %s: its logs and evidence were not saved to %s" % (s["job"], path))
    return _m_cluster.delete_owned_job(t["namespace"], s["job"], wait=True)
