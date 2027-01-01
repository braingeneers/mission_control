"""The task failure ladder: failure records, the guards and tiers of handle_failure (as data), the deputy and the coordinator."""
import argparse
import collections
import json
import re
import types

from . import agents as _m_agents, cluster as _m_cluster, decisions as _m_decisions, notify as _m_notify, plans as _m_plans
from . import s3 as _m_s3, state as _m_state, task_agents as _m_task_agents, timeouts as _m_timeouts
from . import util as _m_util, wake as _m_wake
from .task import model as _m_task_model, pass_ as _m_task_pass_, registry as _m_task_registry


def deputy_prompt(t, reason):
    plan = "(none)"
    if (t.get("on_done") or {}).get("plan"):
        path = _m_plans.plan_dir(t["on_done"]["plan"]) / "plan.md"
        if path.exists():
            plan = path.read_text()
    return (_m_task_agents.task_prompt(t) + "\nYou are the fresh deputy before the coordinator. "
            "Work only inside this task's goal and approval. Edit manifests structurally (load YAML, change, dump), never by text substitution; every edit is validated. You may edit unfinished manifests using measured resources, "
            "make routine environment fixes allowed to the fixer, resubmit within budgets, and record task-scoped decisions "
            "with nrp-task decide FINGERPRINT --action ACTION --why TEXT; apply with nrp-task apply-decision. "
            "nrp-task retry-cap N may raise the cap up to %d. "
            "Never change thresholds, checks, data selection or method, touch other tasks, cancel the task or contact the owner. "
            "skip_reuse fixes a failed stage whose success markers exist, never a failing postcheck; a broken postcheck/acceptance script is the coordinator's problem. "
            "End with RESOLVED: what you did, or ESCALATE: a brief of at most 120 words stating what failed, "
            "what was tried and the exact decision needed.\nEscalation reason: %s\nPlan copy:\n%s" %
            (_m_decisions.scaled_retry_cap(t["stages"]), reason, plan))


def terminal_task(n, detail=None):
    """Late failures of done/cancelled tasks are audit-only, including queued work."""
    t = _m_state.task_load(n) or {}
    if t.get("status") not in ("done", "cancelled"):
        return False
    f = t.get("failure") or {}
    detail = detail or ("stage %s [%s] %s" % (f.get("stage"), f.get("cls"), f.get("detail")) if f else None)
    if detail:
        def record(cur):
            if cur.get("status") not in ("done", "cancelled"):
                return False
            key = "%s: %s" % (cur["status"], detail)
            if key in cur.get("ignored_failures", []):
                return False
            cur.setdefault("ignored_failures", []).append(key)
            _m_state.tev(cur, "ignored late failure for %s task: %s" % (cur["status"], detail))
        if _m_state.task_txn(n, record):
            _m_notify.digest("failure-ignored", "late failure for %s task: %s" % (t["status"], detail), n)
    return True


def settled_outcome(n, line, a, kind):
    """Accept DONE/RESOLVED only when recovery passes the existing script checks."""
    if terminal_task(n):
        return True
    t = _m_state.task_load(n)
    report = t.get("report") or {}
    match = re.match(r"^(RESOLVED|DONE)\b", line or "")
    answer = report.get("status") or (match.group(1) if match else None)
    if answer not in ("RESOLVED", "DONE"):
        return False
    if a and a.dry_run:
        return False
    _m_decisions.apply_decision(n, a or argparse.Namespace(dry_run=False))
    t = _m_state.task_load(n)
    if terminal_task(n):
        return True
    if t.get("failure"):
        ok, why = close_failure(n, t["failure"], line, kind=kind)
        if not ok:
            return False
    _m_notify.digest("resolved", "%s settled the event: %s" % (kind, line[:240]), n)
    return True


def task_fail(n, sid, cls, sig, detail, logs=None, extra=None):
    from . import stage_jobs as _m_stage_jobs
    if terminal_task(n, "stage %s [%s] %s" % (sid, cls, detail[:200])):
        return False
    def f(t):
        if t.get("failure"):
            return False
        s = _m_state.tstage(t, sid)
        s["state"] = "failed"
        if cls == "resources":
            try:
                extra_resources = _m_stage_jobs.resource_values(_m_task_registry.manifest_doc(s["manifest"]))
            except (OSError, ValueError, KeyError, TypeError):
                extra_resources = None
        else:
            extra_resources = None
        t["failure"] = dict({"stage": sid, "job": s["job"], "cls": cls, "sig": sig, "detail": detail[:400], "logs": logs, "ts": _m_state.now(), "resource_values": extra_resources}, **(extra or {}))
        if str(sig).startswith("oom@") and s.get("sizing_applied"):
            from . import sizing
            applied = s["sizing_applied"]
            limit = sizing.mem_bytes(str(sig).split("@", 1)[1])
            sizing.note_record_oom(t, s, limit)                   # one event on THIS stage; check_record_oom judges the record's events
            if limit:
                for name, values in applied["resources"].items():
                    if sizing.mem_bytes(values["limits"]["memory"]) == limit:
                        old = s.setdefault("oom_sizing", {}).get(name, {})
                        if limit >= old.get("limit_bytes", 0):
                            s["oom_sizing"][name] = {"limit_bytes": limit, "identity": applied["identity"]}
                        # The record under-predicted: one raised retry is allowed, then it is stale and the next submit re-measures.
                        if s.get("sizing_stale") != applied["record"]:
                            s["sizing_oom_pending"] = applied["record"]
        t["failure"]["fingerprint"] = _m_decisions.fingerprint(t, t["failure"])
        _m_state.tev(t, "stage %s FAILED [%s] %s" % (sid, cls, detail[:200]))     # no wake here: a failure goes up the ladder first (Tier 0/1/2 handle it)
    recorded = _m_state.task_txn(n, f)
    if not recorded:
        current = _m_state.task_load(n)
        held = _m_task_model.scoped_hold(current) if current else None
        if held and sid != held:
            to_coordinator(n, "additional stage failure %s [%s]: %s" % (sid, cls, detail), deputy=False)
    return recorded


def check_record_oom(n, a=None):
    """The shared sizing record after OOMs (coordinator choice, 2026-12-10). The first OOM on a record-sized stage concerns that stage only
    (normal OOM handling); the record is noted once in the digest as "needs re-measure" and the other stages keep running and submitting.
    A second OOM among the stages sharing the record, or OOMs on more than 10% of them, whichever comes first, HOLDS the record's
    not-yet-started stages (apply_sizing_record) and wakes the coordinator once with the evidence. Running stages are untouched.
    The task is then WITH_COORDINATOR (the caller re-reads the status)."""
    from . import sizing as _m_sizing
    t = _m_state.task_load(n)
    if not t or (a and a.dry_run):
        return
    groups = _m_sizing.record_oom_groups(t)
    fresh = [d for d in groups if d not in (t.get("sizing_oom_noted") or [])]
    tripped = {d: g for d, g in groups.items() if _m_sizing.record_oom_tripped(g) and d not in (t.get("sizing_oom_holds") or {})}
    if not fresh and not tripped:
        return

    def f(cur):
        for d in fresh:
            cur.setdefault("sizing_oom_noted", []).append(d)
        for d, g in tripped.items():
            cur.setdefault("sizing_oom_holds", {})[d] = {
                "since": _m_state.now(), "uri": g["uri"], "events": len(g["events"]), "stages": sorted({x["id"] for x, _ in g["events"]}),
                "summary": "; ".join(_m_sizing.record_oom_lines(g, 3))[:300]}
            _m_state.tev(cur, "sizing record %s HELD after %d OOM(s): not-yet-started stages wait; running stages are untouched" % (g["uri"], len(g["events"])))
    _m_state.task_txn(n, f)
    for d in (x for x in fresh if x not in tripped):                  # a hold says it all; the plain note is for a first OOM
        g = groups[d]
        _m_notify.digest("sizing-remeasure", "record %s needs re-measure: %s; other stages keep running and submitting" % (
            g["uri"], "; ".join(_m_sizing.record_oom_lines(g, 2))), n)
    for d, g in tripped.items():
        lines = _m_sizing.record_oom_lines(g)
        pending = [x["id"] for x in t["stages"] if x["id"] in g["stages"] and x.get("state") == "pending" and not x.get("submitted")]
        reason = ("sizing record %s: %d OOM(s) among its %d stages (second OOM, or more than %d%% of the stages). Its %d not-yet-started stage(s) "
                  "are held; running stages are untouched. Evidence: %s. Re-measure the record (a new record releases the hold) or release it with "
                  "`nrp-monitor task resume %s --release-record-hold`." % (
                      g["uri"], len(g["events"]), len(g["stages"]), round(100 * _m_sizing.OOM_HOLD_FRACTION), len(pending), " | ".join(lines), n))
        _m_notify.digest("sizing-oom-hold", reason, n)
        to_coordinator(n, reason, a, deputy=False)


def class_retries(t, f):
    """Every class budget belongs to its stage (a failure on one shard says nothing about the others). The task is guarded by
    max_retries and by `systemic_failure` (the same code/unknown signature on several stages)."""
    return sum(1 for x in t.get("attempts", [])[t.get("budget_from", 0):]
               if x.get("cls") == f.get("cls") and x.get("stage") == f.get("stage"))


def systemic_failure(t, f):
    """A reason string when the current code/unknown/outputs failure has the same signature as failures on other stages (one bug
    hitting the fan-out), else None. Environment failures (infra, resources, queue) never count: dead nodes are not a bug."""
    if not _m_state.failure_class(f.get("cls"))["systemic"]:
        return None
    stages = {x.get("stage") for x in t.get("attempts", [])[t.get("budget_from", 0):]
              if x.get("cls") == f.get("cls") and x.get("sig") == f.get("sig")} | {f.get("stage")}
    need = max(_m_state.SYSTEMIC_STAGES, -(-len(t.get("stages") or []) // 10))
    if len(stages) >= need:
        return "the same [%s] failure on %d stages (%s): one systemic cause, not bad shards; last: %s" % (
            f["cls"], len(stages), ", ".join(sorted(map(str, stages)))[:80], f.get("detail", "")[:200])
    return None


def escalate(n, reason, a=None):
    out = {}

    def f(t):
        if not _m_task_model.can(t, "escalate"):
            return False
        if t.get("hold_stage"):
            t["hold_requires_review"] = True
        _m_task_model.transition(t, "escalate", "NEEDS_OWNER: " + reason, reason=" ".join(reason.split())[:400],
                                 needs_since=_m_state.now(), escalations=t.get("escalations", 0) + 1)
        out["k"], out["label"] = "task:%s:%d" % (n, t["escalations"]), t["label"]
    if _m_state.task_txn(n, f):
        _m_state.PASS["escalated"] = _m_state.PASS.get("escalated", 0) + 1
        _m_notify.push("NRP task %s needs you: %s  (nrp-monitor task show %s)" % (out["label"], reason[:200], n), out["k"],
             a.dry_run if a else False, refs=["task:" + n])


def coordinator_summary(t, reason):
    """The short text a Tier 3 wake carries: what happened, and where to look. No logs, no secrets."""
    n, f = t["name"], t.get("failure") or {}
    bits = ["NRP task %s needs its coordinator chat (the owner is NOT notified unless you say so): %s" % (n, reason)]
    if held := _m_task_model.scoped_hold(t):
        bits.append("Stage hold: %s and stages without proven independence. Independent approved stages continue." % held)
    if f:
        bits.append("Event: stage %s [%s] %s." % (f.get("stage"), f.get("cls"), (f.get("detail") or "")[:200]))
    if f:
        bits.append("Fingerprint: " + (f.get("fingerprint") or _m_decisions.fingerprint(t, f)))
    bits.append("After handling: `nrp-monitor wake-review %s --by rule|agent|coordinator --why TEXT`." % n)
    bits.append("Look: `nrp-monitor task show %s`; saved logs %s; fix log (handoff) %s." % (n, f.get("logs") or "(none)", _m_state.task_dir(n) / "handoff.md"))
    bits.append("Then: fix it and `nrp-monitor task resume %s --note TEXT` (resubmits the failed stage, budgets restart), or `nrp-monitor task cancel %s`, "
                "or only if the owner is truly needed `nrp-monitor task needs-owner %s --reason TEXT` (sends the one DM); for a plan blocked on the owner: `nrp-monitor plan needs-owner PLAN --reason TEXT`." % (n, n, n))
    if reason.startswith("Deputy:"):
        bits.insert(0, reason.split(" | ", 1)[0])
    return " ".join(bits)[:2400]


def to_coordinator(n, reason, a=None, deputy=True, hold_stage=None):
    """Tier 3: wake the task's coordinator chat (its webhook; same machinery as the done/failure wakes) with a short summary and pointers.
    The task goes to WITH_COORDINATOR, not NEEDS_OWNER: the owner is told only if the chat runs `task needs-owner`. With no webhook
    configured for the task there is nobody to wake, so the owner is told instead (NEEDS_OWNER) and nothing is lost. A wake that cannot
    be delivered (wake_failed) or an answer that never comes (check_coordinator_waits) falls back the same way."""
    t = _m_state.task_load(n)
    if terminal_task(n) or (t["status"] in _m_state.TASK_HELD and
                            (not _m_task_model.scoped_hold(t) or hold_stage)):
        return
    failure = t.get("failure")
    if deputy and failure and not (a and a.dry_run) and _m_state.OWNER.get("deputy_enabled", True):
        fp = failure.get("fingerprint") or _m_decisions.fingerprint(t, failure)
        key = "%s:%d" % (fp, len(t["attempts"]))
        if key not in t.get("deputy_runs", []):
            _m_state.task_txn(n, lambda task: task.setdefault("deputy_runs", []).append(key))
            try:
                line, den = _m_task_agents.run_task_agent(n, deputy_prompt(t, reason), a, kind="deputy")
            except Exception as error:
                line = "ESCALATE: deputy failed (%s)" % type(error).__name__
            if settled_outcome(n, line, a, "deputy"):
                return
            current = _m_state.task_load(n)
            if not current.get("failure") or current["status"] == "blocked":
                return
            reason = "Deputy: " + " ".join(line.split()[:120]) + " | " + reason
    reason = " ".join(reason.split())
    if not _m_wake.wake_target(_m_state.task_load(n) or {"name": n}):
        escalate(n, "%s [no coordinator webhook or harness session is configured for this task, so the owner is told]" % reason[:290], a)
        return
    out = {}

    def f(t):
        if not _m_task_model.can(t, "coordinate"):
            if not _m_task_model.scoped_hold(t) or hold_stage:
                return False
        else:
            _m_task_model.transition(t, "coordinate")
        if hold_stage and (t.get("failure") or {}).get("stage") == hold_stage:
            t["hold_stage"] = hold_stage
        elif t.pop("hold_stage", None):
            t["hold_requires_review"] = True
        t.update(reason=reason[:400], coordinator_since=_m_state.now(),
                 coordinator_wakes=t.get("coordinator_wakes", 0) + 1)
        out["event"] = _m_wake.queue_task_webhook(t, "escalation", summary=coordinator_summary(t, reason))
        _m_state.tev(t, "WITH_COORDINATOR (Tier 3, wake queued): " + reason)
    if _m_state.task_txn(n, f):
        _m_notify.digest("coordinator", "woke the coordinator chat: %s" % reason[:260], n)
        _m_state.PASS["coordinator"] = _m_state.PASS.get("coordinator", 0) + 1


def check_coordinator_waits(a):
    """A WITH_COORDINATOR task whose wake was delivered but never answered for COORD_STALE_S goes to the owner."""
    if a.dry_run:
        return
    for n in _m_state.task_names():
        t = _m_state.task_load(n) or {}
        if t.get("status") == "WITH_COORDINATOR" and _m_state.now() - t.get("coordinator_since", _m_state.now()) > _m_state.COORD_STALE_S:
            escalate(n, "the coordinator chat did not answer for %s. %s" % (_m_state.ago(t["coordinator_since"]), t.get("reason", "")), a)


def triage_verdict(text):
    """(verdict, text) from the LAST verdict line of the judge's answer. Anything else fails closed to ESCALATE."""
    ms = list(_m_state.TRIAGE_VERDICT_RE.finditer((text or "").strip().splitlines()[-1] if (text or "").strip() else ""))
    if not ms or not ms[-1].group(2).strip():
        return "ESCALATE", "no verdict line in the triage answer"
    return ms[-1].group(1), " ".join(ms[-1].group(2).replace("*", "").replace("`", "").split())[:300]


def triage_wanted(t, f):
    """Tier 1 looks at an event when a benign answer is possible: the Job is still alive or finished, or the class is one the script cannot
    pin down (unknown, slow). A plain terminal failure the rules already classified (OOM, traceback, image pull) goes straight to Tier 2.
    Util observations always receive a judge before a fixer."""
    if f.get("cls") == "util":
        return True
    return _m_state.failure_class(f.get("cls"))["triage"] or _m_cluster.job_state(f["job"], t["namespace"]) in ("running", "pending", "ok")


def triage_prompt(t):
    f = t["failure"] or {}
    tpl = (_m_state.TPL / "task_triage.md").read_text()
    rep = {"name": t["name"], "goal": t["goal"], "origin": _m_wake.origin_plain(t.get("origin")), "ns": t["namespace"], "notes": t["notes"] or "(none)",
           "cls": f.get("cls", "?"), "stage": f.get("stage", "?"), "job": f.get("job", "?"), "sig": f.get("sig", "?"), "detail": f.get("detail", ""),
           "logs": f.get("logs") or "(none saved)", "dir": str(_m_state.task_dir(t["name"])),
           "stages": "\n".join("  - %s job=%s state=%s" % (s["id"], s["job"], s["state"]) for s in t["stages"]),
           "attempts": "\n".join("  - %s [%s] %s -> %s" % (x["job"], x["cls"], x["detail"][:120], x["fix"][:120]) for x in t["attempts"][-5:]) or "  (none)"}
    for k, v in rep.items():
        tpl = tpl.replace("{%s}" % k, v)
    return tpl.replace("{handoff}", _m_wake.handoff_prompt(t)) + _m_decisions.failure_context(t)


def close_failure(n, f, why, kind="Tier 1 triage"):
    """Close a triaged event as benign. The script decides, not the verdict: the Job must be alive or done, or the stage's outputs present.
    Returns (ok, refusal)."""
    if terminal_task(n):
        return False, "task is terminal"
    t = _m_state.task_load(n)
    s = _m_state.tstage(t, f["stage"])
    st_ = _m_cluster.job_state(f["job"], t["namespace"])
    present = all(_m_s3.s3_exists(u, {}) is True for u in s["done_s3"])
    if st_ not in ("running", "pending", "ok") and not present:
        return False, "Job %s is %s and the stage's outputs are missing" % (f["job"], st_)

    def c(t):
        cur = t.get("failure")
        if t.get("status") in ("done", "cancelled") or not cur or cur.get("ts") != f.get("ts"):
            return False
        s2 = _m_state.tstage(t, f["stage"])
        if present and st_ not in ("running", "pending"):
            s2.update(state="done", done_ts=_m_state.now())
        else:
            s2["state"] = "running"
        s2.pop("util_deleted", None)
        t["failure"] = None
        _m_state.tev(t, "event closed by %s, no fix needed: %s" % (kind, why[:200]))
    if not _m_state.task_txn(n, c):
        return False, "the failure changed while it was closed"
    _m_decisions.cost_event(n, "triage_resolution" if kind == "Tier 1 triage" else kind + "_resolution",
               "1" if kind == "Tier 1 triage" else "2" if kind == "fixer" else kind, "resolved", stage=f["stage"],
               fingerprint=f.get("fingerprint") or _m_decisions.fingerprint(t, f))
    _m_notify.digest("triage-closed" if kind == "Tier 1 triage" else "resolved", "stage %s [%s]: no fix needed (%s)" % (f["stage"], f["cls"], why[:240]), n)
    return True, ""


def observe_task(n, jobs):
    from . import stage_jobs as _m_stage_jobs
    if terminal_task(n):
        return
    t = _m_state.task_load(n)
    ns = t["namespace"]
    for s in t["stages"]:
        if s["state"] != "running":
            continue
        sid, info = s["id"], jobs.get(s["job"])
        from . import sizing_health
        if info and info["state"] != "ok":
            from . import pod_evidence as _m_pod_evidence
            if _m_pod_evidence.observe(t, s):                         # pods vanish with their exit codes: keep what this listing shows
                s = _m_state.tstage(_m_state.task_load(n), sid)
        if s.get("sizing_applied") and info and info["state"] != "pending":
            try:
                sizing_health.collect_fleet(t, s, include_failed=info["state"] == "FAILED")
            except Exception as exc:
                _m_state.log(f"{n}/{sid}: cannot collect pod sizing observations: {exc}")
        if info and info["state"] in ("running", "pending"):
            if not s.get("pod_started"):
                ps0 = _m_task_pass_.pod_started(ns, s["job"])
                if ps0:
                    _m_state.task_txn(n, lambda t: _m_state.tstage(t, sid).update(pod_started=ps0))
                    s = _m_state.tstage(_m_state.task_load(n), sid)
            try:
                _m_timeouts.deadline_watch(n, s, info)                      # Tier 0: credit queue time, keep a progressing Job alive
            except Exception as e:                              # a Tier 0 helper must never stop the pass
                _m_state.log("task %s: deadline watch error: %s: %s" % (n, type(e).__name__, str(e)[:150]))
            continue
        if info is None:
            if _m_state.now() - s.get("submitted", 0) < _m_state.MISSING_GRACE_S:
                continue
            if all(_m_s3.s3_exists(u, {}) is True for u in s["done_s3"]):
                _m_state.task_txn(n, lambda t: (_m_state.tstage(t, sid).update(state="done", done_ts=_m_state.now()), _m_stage_jobs.propagate_resources(t, _m_state.tstage(t, sid)), _m_state.tev(t, "stage %s done (Job gone, outputs present)" % sid)))
                _m_notify.digest("done", "stage %s done (Job gone before logs were saved; outputs present)" % sid, n)
                continue
            if s.get("util_deleted"):
                task_fail(n, sid, "util", "util:" + _m_state.norm_sig(s["util_deleted"]), "deleted for NRP utilization: " + s["util_deleted"])
            else:
                task_fail(n, sid, "infra", "vanished", "Job %s disappeared before it finished and its outputs are missing" % s["job"])
        elif info["state"] == "ok":
            p, _ = _m_stage_jobs.save_task_logs(t, s, "Job succeeded")
            # Never decide on a cached or early answer: a marker that is not already known to exist gets exact HEADs that bypass the
            # pass cache, re-asked 20 s apart while they answer 404. Only a definite 404 on all of them is an outputs failure; any other
            # answer is an infra retry (problem 18).
            absent = [u for u in s["done_s3"] if _m_s3.s3_exists(u, {}) is not True]
            if absent:
                verdict, why, miss = _m_s3.s3_outputs_check(absent, {})
                if verdict == "unknown":
                    n_err = s.get("s3_errors", 0) + 1
                    _m_state.log("task %s: stage %s outputs check could not tell (%d/5): %s" % (n, sid, n_err, why[:300]))
                    _m_state.task_txn(n, lambda t: (_m_state.tstage(t, sid).update(s3_errors=n_err), _m_state.tev(t, "stage %s outputs check could not tell (pass %d of 5, retried next pass): %s" % (sid, n_err, why[:240]))))
                    if n_err >= 5:
                        task_fail(n, sid, "infra", "s3-check", "cannot check S3 outputs (aws s3api head-object failed 5 passes): " + why[:200], p)
                    continue
                if verdict == "missing":
                    _m_state.log("task %s: stage %s outputs missing: %s" % (n, sid, why))
                    task_fail(n, sid, "outputs", "outputs-missing:" + miss, "Job succeeded but %s does not exist (%s)" % (miss, why), p)
                    continue
            deleted = _m_cluster.delete_owned_job(ns, s["job"])
            if deleted.returncode:
                _m_state.log(deleted.stderr.strip())
                _m_state.task_txn(n, lambda t: _m_state.tev(t, deleted.stderr.strip()))
            _m_state.task_txn(n, lambda t: (_m_state.tstage(t, sid).update(state="done", done_ts=_m_state.now()), _m_stage_jobs.propagate_resources(t, _m_state.tstage(t, sid)), _m_state.tev(t, "stage %s done%s" % (sid, ", Job deleted" if not deleted.returncode else ""))))
            _m_notify.digest("done", "stage %s (%s) succeeded; outputs %s" % (sid, s["job"], ", ".join(s["done_s3"])[:200]), n)
            sizing_health.event("completed", pods=info.get("succeeded") or 1)
            _m_state.PASS["stage_done"] = _m_state.PASS.get("stage_done", 0) + 1
        elif info["state"] == "FAILED":
            if s.get("sizing_canary"):                                # failed index(es): keep the survivors' measurements in the stage
                try:
                    from . import sizing as _m_sizing
                    job = json.loads(_m_cluster.kubectl("-n", ns, "get", "job", s["job"], "-o", "json").stdout or "{}")
                    _m_sizing.note_partial_canary(t, s, job)
                except Exception as exc:
                    _m_state.log("task %s/%s: partial canary note failed: %s: %s" % (n, sid, type(exc).__name__, str(exc)[:150]))
            p, logtxt = _m_stage_jobs.save_task_logs(t, s, "Job failed")
            cls, sig, detail = _m_task_pass_.classify(t, s, logtxt)
            if str(sig).startswith(_m_state.NODE_FAULT_SIG):                # every mode: the node joins the account quarantine (watch tasks included)
                from . import tier0 as _m_tier0
                _m_tier0.quarantine_fault(t, s, sig)
            if str(sig).startswith("oom@"):
                sizing_health.event("oom", new_limit=bool(s.get("sizing_replacement")))
            task_fail(n, sid, cls, sig, detail, p)


# ---- the failure ladder as data ----------------------------------------------------------------------------------
# handle_failure runs LADDER in order. A guard returns the reason it stops the climb (or None); a strategy tries one tier and
# returns a Decision (or None to go on). `act` carries the Decision out: STOP means the step settled the failure or must wait.
Decision = collections.namedtuple("Decision", "action reason")
STOP = Decision("stop", "")


def guard(action):
    def wrap(check):
        def step(c):
            why = check(c)
            return Decision(action, why) if why else None
        step.__name__ = check.__name__
        return step
    return wrap


@guard("coordinator-only")
def postcheck_guard(c):
    return _m_decisions.postcheck_failure(c.f) and ("postcheck failed: the coordinator must fix the acceptance script; "
                                                    "skip_reuse cannot resolve it. " + c.f["detail"])


def recorded_decision(c):
    return STOP if _m_decisions.apply_decision(c.n, c.a) else None


@guard("coordinator-only")
def watch_only(c):                      # a watch-only task has no ladder: the failure is final
    return c.t["mode"] == "watch" and "watch-only stage %s failed [%s]: %s" % (c.f["stage"], c.f["cls"], c.f["detail"])


def deadline_rule(c):                   # Tier 0 timeout rule (the other Tier 0 rules run first, in tier0.tier0_fix)
    ok = "timeout" in _m_state.failure_class(c.f["cls"])["rules"] and not c.a.dry_run and _m_timeouts.tier0_timeout(c.n, c.f)
    return STOP if ok else None


@guard("coordinator")
def same_signature(c):
    prior = [x["sig"] for x in c.t["attempts"] if x["stage"] == c.f["stage"]]
    return c.f["sig"] in prior and c.f["sig"] != _m_state.LOST_SIG and \
        "stage %s failed the same way again after a retry [%s]: %s" % (c.f["stage"], c.f["cls"], c.f["detail"])


@guard("coordinator")
def retry_cap(c):
    return len(c.t["attempts"][c.t.get("budget_from", 0):]) >= c.t["max_retries"] and \
        "retry cap %d reached; last failure [%s]: %s" % (c.t["max_retries"], c.f["cls"], c.f["detail"])


@guard("coordinator")
def class_budget(c):
    used = class_retries(c.t, c.f)
    return used >= _m_state.failure_class(c.f["cls"])["budget"] and \
        "%s retries used (%d) on stage %s; last failure: %s" % (c.f["cls"], used, c.f["stage"], c.f["detail"])


@guard("coordinator")
def systemic(c):
    return systemic_failure(c.t, c.f)


@guard("owner")
def gpu_expired(c):
    gx = _m_task_registry.gpu_expired(_m_state.tstage(c.t, c.f["stage"]))
    return gx and not c.a.dry_run and "stage %s failed [%s] %s | %s" % (c.f["stage"], c.f["cls"], c.f["detail"][:150], gx.split(" (`nrp-monitor")[0])


def dry_run(c):
    if c.a.dry_run:
        print("[dry-run] task %s: would run Tier 1 triage / start a fix agent for [%s] %s" % (c.n, c.f["cls"], c.f["detail"][:120]))
        return STOP


def agents_wait(c):
    if not _m_agents.agents_available():
        _m_state.log("task %s: fix agent waits: %s" % (c.n, _m_agents.unavailable_text()))
        return STOP


def triage_judge(c):
    """Tier 1 (config `ladder.triage_judge`, default off): a read-only judge, once per failure; 'no fix needed' closes the event."""
    f = c.f
    if not (_m_state.OWNER.get("ladder", {}).get("triage_judge", False) and not f.get("triaged") and triage_wanted(c.t, f)):
        return None
    _m_state.PASS["agents"] = _m_state.PASS.get("agents", 0) + 1
    line, _ = _m_task_agents.run_task_agent(c.n, triage_prompt(c.t), c.a, kind="triage")
    if _m_agents.is_unavailable(line):
        return STOP
    run = (_m_state.task_load(c.n).get("agent_runs") or [{}])[-1]
    verdict, vtext = run.get("verdict") or "ESCALATE", run.get("verdict_text") or line

    def mark(t):
        cur = t.get("failure")
        if not cur or cur.get("ts") != f.get("ts"):
            return False
        cur["triaged"], cur["triage_text"] = _m_state.now(), "%s: %s" % (verdict, vtext)
        _m_state.tev(t, "Tier 1 triage: %s: %s" % (verdict, vtext[:200]))
    _m_state.task_txn(c.n, mark)
    if verdict in _m_state.TRIAGE_CLOSE:
        ok, refused = close_failure(c.n, f, vtext)
        if ok:
            return STOP
        _m_state.task_txn(c.n, lambda t: _m_state.tev(t, "Tier 1 said no fix needed but the script refused to close it: " + refused))
    c.t = _m_state.task_load(c.n)
    if terminal_task(c.n) or not c.t.get("failure"):
        return STOP
    c.f = c.t["failure"]


def fixer(c):
    """Tier 2: the fix agent. Anything it leaves unresolved goes to Tier 3, the coordinator chat."""
    f = c.f
    _m_state.PASS["agents"] = _m_state.PASS.get("agents", 0) + 1
    line, den = _m_task_agents.run_task_agent(c.n, _m_task_agents.task_prompt(c.t), c.a)
    if _m_agents.is_unavailable(line) or settled_outcome(c.n, line, c.a, "fixer"):
        return STOP
    t = _m_state.task_load(c.n)
    rep = t.get("report") or {}
    if t["status"] == "blocked":
        return STOP
    if t.get("failure") is None:
        _m_notify.digest("retry", "%s [%s] -> %s" % (f["job"], f["cls"], (t["attempts"][-1]["fix"] if t["attempts"] else line)[:250]), c.n)
        return STOP
    if den and not rep:
        line = "the fix agent was denied %d tool call(s) (monitor fault): %s" % (len(den), line)
    claim = t.get("util_ok_claim")
    if claim is None and rep.get("status") == "UTIL_OK":
        claim = rep.get("line") or ""
    if claim is not None and rep.get("status") in (None, "UTIL_OK"):          # a STOPPED report stays a stop
        ok, why = _m_util.util_waive(c.n, f, claim, c.a)
        if ok:
            return STOP
        _m_state.log("task %s: util waiver refused: %s" % (c.n, why))
        _m_state.task_txn(c.n, lambda t: (t.pop("util_ok_claim", None), _m_state.tev(t, "util waiver refused: " + why)))
        return Decision("coordinator", "fix agent did not resubmit: %s [util waiver refused: %s]" % (((rep.get("line") or line)[:200]), why[:110]))
    return Decision("coordinator", "fix agent did not resubmit: %s" % ((rep.get("line") or line)[:300]))


LADDER = (postcheck_guard, recorded_decision, watch_only, deadline_rule, same_signature, retry_cap, class_budget, systemic,
          gpu_expired, dry_run, agents_wait, triage_judge, fixer)


def act(c, d):
    if d.action == "owner":
        escalate(c.n, d.reason, c.a)
    elif d.action.startswith("coordinator"):
        to_coordinator(c.n, d.reason, c.a, deputy=d.action == "coordinator")


def handle_failure(n, a):
    """The task escalation ladder (LADDER). Tier 0: script rules (classification in observe_task, deadline rules, `tier0_timeout`). Tier 1: read-only
    triage, where a benign answer is possible; 'no fix needed' CLOSES the event. Tier 2: the fixer. Tier 3: the task's
    coordinator chat (`to_coordinator`). The owner is told (NEEDS_OWNER + one DM) only by the chat (`task needs-owner`), or when a person's
    decision is the only way on (watch-only task, GPU approval), or when the chat cannot be woken."""
    if terminal_task(n):
        return
    t = _m_state.task_load(n)
    f = t["failure"]
    if not f.get("fingerprint"):
        f["fingerprint"] = _m_decisions.fingerprint(t, f)
        _m_state.task_txn(n, lambda task: task["failure"].update(fingerprint=f["fingerprint"]))
    c = types.SimpleNamespace(n=n, a=a, t=t, f=f)
    for step in LADDER:
        d = step(c)
        if d:
            # Scope only a declared sample-local failure. Shared checks and budgets retain the task-wide stop.
            if (step in (same_signature, class_budget, fixer) and d.action == "coordinator"
                    and _m_state.tstage(c.t, f["stage"]).get("failure_scope") == "stage"
                    and f["cls"] in ("code", "resources", "slow")
                    and not retry_cap(c) and not systemic_failure(c.t, f) and not gpu_expired(c)):
                return to_coordinator(c.n, d.reason, c.a, hold_stage=f["stage"])
            return act(c, d)
