"""NRP monitor util (mechanical extraction; R3a)."""
import json
import re
import subprocess
from . import sizing as _m_sizing
from datetime import datetime, timezone


def flag_rule(line):
    """Which rule flagged a pod: `gpu`, `nrp` (a CPU/memory band NRP counts) or `lab` (the lab floor only), from the `rule=` token that
    nrp-util-check ends its line with; a line without one (an older nrp-util-check) is read from its tag. `unknown` when neither says."""
    from . import state as _m_state  # Local import breaks orchestration cycle; patches stay on the defining module.
    m = _m_state.FLAG_RULE_RE.search(line or "")
    if m:
        return m.group(1)
    if "[NRP violation]" in (line or ""):
        return "nrp"
    if re.search(r"\bgpu\b", line or ""):
        return "gpu"
    return "lab" if re.search(r"\[lab \d+% rule", line or "") else "unknown"


def waiver_stage(t, w):
    return next((s for s in t.get("stages", []) if s.get("job") == w.get("job")), None)


def waiver_active(t, w):
    """A util waiver holds while it has not run out and the very Job it was given for still runs (a resubmit or a finished Job ends it)."""
    from . import state as _m_state  # Local import breaks orchestration cycle; patches stay on the defining module.
    s = waiver_stage(t, w)
    return bool(s) and s.get("state") == "running" and s.get("submitted") == w.get("submitted") and _m_state.now() < w.get("until", 0)


def active_waiver(t, sid):
    """The live util waiver of stage `sid`'s Job, or None. Reads only what `util_waivers` holds, so a task written before waivers existed has none."""
    if not t:
        return None
    s = next((x for x in t.get("stages", []) if x.get("id") == sid), None)
    return next((w for w in t.get("util_waivers") or [] if s and w.get("job") == s.get("job") and waiver_active(t, w)), None)


def util_ok_extract(text):
    """The evidence text after the LAST `UTIL_OK:` line of a fix agent's answer (that line and the lines after it up to a blank line,
    HANDOFF_ENTRY or FOR_OWNER), whitespace collapsed, at most 400 characters; None when the answer has no such line."""
    from . import state as _m_state  # Local import breaks orchestration cycle; patches stay on the defining module.
    ms = list(_m_state.UTIL_OK_RE.finditer(text or ""))
    if not ms:
        return None
    m = ms[-1]
    parts = [m.group(1)]
    for l in text[m.end():].split("\n")[1:]:
        if not l.strip() or re.match(r"^[ \t>*_`#-]*(HANDOFF_ENTRY|FOR_OWNER)\b", l):
            break
        parts.append(l)
    out = " ".join(" ".join(parts).replace("*", "").replace("`", "").split())[:_m_state.UTIL_OK_REASON_MAX]
    return out


def util_waiver_check(t, f, claim):
    """(ok, why): whether the script accepts the fix agent's UTIL_OK. The script decides, never the agent's claim: the failure is class util;
    the flag came from the lab floor only (not an NRP band, not a GPU flag); the stage is not a GPU stage; the Job exists and is running now;
    the task still has waivers left."""
    from . import cluster as _m_cluster  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import config as _m_config  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import state as _m_state  # Local import breaks orchestration cycle; patches stay on the defining module.
    from .task import registry as _m_task_registry  # Local import breaks orchestration cycle; patches stay on the defining module.
    cap = _m_config.util_waiver_max()
    s = next((x for x in t["stages"] if x["id"] == f.get("stage")), None)
    if not claim:
        return False, "UTIL_OK gave no evidence"
    if f.get("cls") != "util":
        return False, "the failure class is %s, not util" % f.get("cls")
    rule = f.get("rule")
    if rule != "lab":
        return False, ("the flag came from rule %s (NRP-band and GPU flags are never waived)" % rule) if rule else \
            "the failure records no flag rule (written before waivers existed)"
    if s is None or s["job"] != f.get("job"):
        return False, "the failed stage is not in the task"
    if s.get("gpu_ok_until") or s.get("gpu_plan") or (s.get("manifest") and _m_task_registry.manifest_gpu(s["manifest"])):
        return False, "stage %s requests a GPU (GPU stages are never waived)" % s["id"]
    for note in (t.get("util") or [])[-5:]:                                   # another pod of the Job flagged outside NRP's bands or on a GPU
        m = re.match(r"^(\S+) \[(nrp|gpu)\] ", note)
        try:
            if m and _m_state.now() - datetime.fromisoformat(m.group(1)).timestamp() < 2 * 3600:
                return False, "another flag on this task's pods came from rule %s at %s" % (m.group(2), m.group(1))
        except ValueError:
            pass
    if len(t.get("util_waivers") or []) >= cap:
        return False, "this task has used its %d util waiver(s)" % cap
    st_ = _m_cluster.job_state(f["job"], t["namespace"])
    if st_ != "running":
        return False, "Job %s is %s now, not running" % (f["job"], st_)
    return True, ""


def util_waive(n, f, claim, a):
    """Accept the waiver: the stage goes back to running, the failure clears, no retry is used, nobody is messaged. Returns (ok, why)."""
    from . import config as _m_config  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import decisions as _m_decisions  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import notify as _m_notify  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import state as _m_state  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import wake as _m_wake  # Local import breaks orchestration cycle; patches stay on the defining module.
    t = _m_state.task_load(n)
    ok, why = util_waiver_check(t, f, claim)
    if not ok:
        return False, why
    hours = _m_config.util_waiver_hours()
    out = {}

    def acc(t):
        cur = t.get("failure")
        if not cur or cur.get("ts") != f.get("ts"):
            out["why"] = "the failure changed while the waiver was checked"
            return False
        s = _m_state.tstage(t, f["stage"])
        at = _m_state.now()
        w = {"job": f["job"], "pod": f.get("pod") or "", "stage": f["stage"], "reason": claim[:_m_state.UTIL_OK_REASON_MAX], "at": at,
             "until": at + hours * 3600, "submitted": s.get("submitted")}
        t.setdefault("util_waivers", []).append(w)
        t["failure"] = None
        s["state"] = "running"
        s.pop("util_deleted", None)
        t.pop("util_ok_claim", None)
        out["w"], out["k"] = w, len(t["util_waivers"])
        _m_state.tev(t, "util waiver %d of %d for %s until %s: %s" % (out["k"], _m_config.util_waiver_max(), f["job"], _m_state.iso(w["until"]), claim[:160]))
        try:
            when = datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            _m_wake.handoff_append(t, "%s | monitor | util waiver %d of %d | [util] stage %s" % (when, out["k"], _m_config.util_waiver_max(), f["stage"]),
                           [("Fix log", "Util flag waived until %s (the Job runs and only the lab floor flagged it): %s" % (_m_state.iso(w["until"]), claim[:_m_state.UTIL_OK_REASON_MAX]))])
        except Exception as e:
            _m_state.log("task %s: handoff entry for the waiver not written: %s: %s" % (t["name"], type(e).__name__, str(e)[:120]))
    if not _m_state.task_txn(n, acc):
        return False, out.get("why", "the task changed")
    _m_decisions.cost_event(n, "waiver_resolution", "2", "resolved", stage=f["stage"], fingerprint=f.get("fingerprint") or _m_decisions.fingerprint(t, f))
    _m_notify.digest("util-waived", "Job %s is running and only the lab utilization floor flags it (waiver %d of %d, until %s): %s"
           % (f["job"], out["k"], _m_config.util_waiver_max(), _m_state.iso(out["w"]["until"]), claim[:240]), n)
    return True, ""


def _gpu_runtime(pods, name):
    """Seconds since the newest GPU container started. Never substitute pod age."""
    from . import state

    pod = next((p for p in pods if p["metadata"]["name"] == name), None)
    if not pod:
        return None
    status = pod.get("status", {})
    starts = {c["name"]: state.parse_ts(c.get("state", {}).get("running", {}).get("startedAt"))
              for c in status.get("containerStatuses", [])}
    gpu_starts = []
    for container in pod["spec"]["containers"]:
        resources = container.get("resources", {})
        if any((resources.get(k) or {}).get("nvidia.com/gpu") not in (None, 0, "0")
               for k in ("requests", "limits")):
            start = starts.get(container["name"])
            if not start:
                return None
            gpu_starts.append(start)
    return max(0, state.now() - max(gpu_starts)) if gpu_starts else None


WARM_PCT, WARM_SAMPLES, NEVER_WARM_S, POST_WARM_S, IDLE_WINDOW_S = 80, 3, 900, 180, 600
QUERY_FAILS = 3             # consecutive failed history queries before the old flag-window stop applies
QUERY_FAIL_GAP_S = 1800     # failures further apart than this are not consecutive


def gpu_warm_judgement(samples, start, now, floor_pct, limit_s=NEVER_WARM_S):
    """One GPU's [(ts, percent)] since its container started -> (verdict, warmup seconds, post-warm mean of the last 10 minutes).
    Warmup ends at the first of 3 consecutive samples at 80% or more. Verdicts: wait, healthy, idle, never_warm.
    never_warm needs a sample at or after the deadline: metrics lag, so an older history says nothing about it yet."""
    samples = sorted((ts, v) for ts, v in samples if ts >= start)
    run = []
    for i, (ts, v) in enumerate(samples):
        if v < WARM_PCT:
            run = []
            continue
        run.append(i)
        first = samples[run[0]][0]
        if first - start > limit_s:
            break
        if len(run) >= WARM_SAMPLES:
            post = samples[run[0]:]
            last = [x for at, x in post if at >= samples[-1][0] - IDLE_WINDOW_S]
            mean = sum(last) / len(last)
            if post[-1][0] - first < POST_WARM_S:
                return "wait", first - start, None
            return "idle" if mean < floor_pct else "healthy", first - start, mean
    if not samples or samples[-1][0] - start < limit_s or (run and samples[run[0]][0] - start <= limit_s):
        return "wait", None, None                            # no telemetry is not evidence of an idle GPU
    return "never_warm", None, None


def gpu_flag_action(n, sid, pod, line):
    """Handle a measured GPU flag. Return False for observations without a usable measurement."""
    from . import cluster as _m_cluster
    from . import config as _m_config
    from . import ladder as _m_ladder
    from . import notify as _m_notify
    from . import stage_jobs as _m_stage_jobs
    from . import state as _m_state
    from . import wake as _m_wake
    from .task import registry as _m_registry

    readings = re.findall(r"\bgpu (\d+(?:\.\d+)?)% \(gpu [^,]+, ([^)]*)\)", line)
    if not readings or "no DCGM series" in line:
        return False
    pct, model = min(readings, key=lambda item: float(item[0]))
    if float(pct) >= 100 * _m_config.gpu_floor():                       # only NRP's own floor authorizes a stop; a stricter lab floor goes to review
        return False
    t = _m_state.task_load(n)
    stage = _m_state.tstage(t, sid)
    if stage["state"] != "running":
        return True
    age = _gpu_runtime(_m_cluster.job_pods(t["namespace"], stage["job"]), pod)
    never_warm = max(NEVER_WARM_S, 60 * _m_config.gpu_ramp_up_minutes())
    verdict, warmup, post_mean = "wait", None, None
    grace = 60 * _m_config.gpu_ramp_up_minutes()                        # no stop is ever earlier than this
    if age is not None:
        now = _m_state.now()
        rows = _m_cluster.thanos_query('DCGM_FI_DEV_GPU_UTIL{namespace=%s,pod=%s}[%ds]' % (json.dumps(t["namespace"]), json.dumps(pod), int(age) + 60))
        warm = pod in (stage.get("gpu_warm_pods") or [])
        if warm and not isinstance(rows, _m_cluster.QueryFailed) and not any(float(ts) >= now - age for r in rows for ts, _ in r.get("values", [])):
            rows = _m_cluster.QueryFailed()                             # a pod already seen warm has a history: an empty answer is a failed read
        judged = [gpu_warm_judgement([(float(ts), float(v)) for ts, v in r.get("values", [])], now - age, now,
                                     100 * _m_config.gpu_floor(), never_warm) for r in rows]
        if any(j[1] is not None for j in judged) and not warm:          # remembered for a later pass whose history query fails
            _m_state.task_txn(n, lambda cur: _m_state.tstage(cur, sid).setdefault("gpu_warm_pods", []).append(pod))
        for wanted in ("idle", "never_warm", "wait", "healthy"):            # any GPU that fails stops the pod
            found = next((j for j in judged if j[0] == wanted), None)
            if found:
                verdict, warmup, post_mean = found
                break
        # No sample history at all: decide as before warmup judging, on the flag's window mean after the ramp-up.
        failed = isinstance(rows, _m_cluster.QueryFailed)
        fails = 0

        def count_failures(cur):
            nonlocal fails
            stage_ = _m_state.tstage(cur, sid)
            if not failed:                                  # a readable history ends only this pod's run of failures
                stage_.get("gpu_query_failures", {}).pop(pod, None)
                return
            seen = stage_.setdefault("gpu_query_failures", {})
            last, now_ = seen.get(pod), _m_state.now()
            fails = last["n"] + 1 if isinstance(last, dict) and now_ - last["ts"] <= QUERY_FAIL_GAP_S else 1
            seen[pod] = {"n": fails, "ts": now_}
            _m_state.tev(cur, "GPU history query failed for %s (%d in a row)" % (pod, fails))
        if failed or stage.get("gpu_query_failures"):
            _m_state.task_txn(n, count_failures)
        if failed:                    # skip and retry, unless never seen warm by the deadline or the query keeps failing
            verdict = "unread" if age >= never_warm and not warm else "wait"
            if verdict == "wait" and fails >= QUERY_FAILS and age >= grace:
                verdict = "query_failed"
        elif age >= grace and not any(float(ts) >= now - age for r in rows for ts, _ in r.get("values", [])):
            verdict = "no_samples"
        if verdict == "idle" and age < grace:
            verdict = "wait"
    if verdict in ("wait", "healthy"):
        def log_wait(cur):
            seen = _m_state.tstage(cur, sid).setdefault("gpu_ramp_up_logged", [])
            if pod not in seen:
                seen.append(pod)
                age_text = "GPU container start unknown" if age is None else "GPU container running %.2fm" % (age / 60)
                _m_state.tev(cur, "GPU ramp-up wait for %s (%s, %s; warmup deadline %gm): %s" % (pod, age_text, verdict, never_warm / 60, line))
        _m_state.task_txn(n, log_wait)
        return True

    cpu = next((value + "%" for key, _, _, value, _ in _m_state.FLAG_RES.findall(line) if key == "cpu"), "unreported")
    evidence = "pod %s after %.3gm GPU container runtime: GPU %s%% (%s), CPU %s" % (pod, age / 60, pct, model, cpu)
    if verdict == "idle":
        evidence += "; warmup %.0f s, post-warm GPU mean %.0f%% over the last 10 minutes at most (floor %.0f%%)" % (warmup, post_mean, 100 * _m_config.gpu_floor())
    elif verdict == "no_samples":
        evidence += "; no GPU sample history, stopped on the window mean"
    elif verdict == "query_failed":
        evidence += "; GPU history query failed %d passes in a row, stopped on the window mean" % fails
    elif verdict == "unread":
        evidence += "; GPU history query failed and the pod was never seen warm by %.0f s" % never_warm
    else:
        evidence += "; warmup not reached in %.0f s (no sustained GPU >= %d%%), post-warm mean none" % (age, WARM_PCT)
    sel = '{namespace=%s,pod=%s}[%ds]' % (json.dumps(t["namespace"]), json.dumps(pod), int(age) + 60)
    rows = _m_cluster.thanos_query("sum(increase(container_cpu_cfs_throttled_periods_total%s)) / sum(increase(container_cpu_cfs_periods_total%s))" % (sel, sel))
    share = float(rows[0]["value"][1]) if rows and "value" in rows[0] else None
    evidence += "; CPU throttled periods " + ("%.0f%%" % (100 * share) if share is not None and 0 <= share <= 1 else "unknown")
    logs = None
    try:
        saved = _m_stage_jobs.save_task_logs(t, stage, "NRP GPU safety stop: " + evidence)
        logs = saved[0] if saved else None
    except OSError as exc:
        _m_state.log("GPU safety stop %s: could not save diagnostics: %s" % (pod, exc))
    try:
        result = _m_cluster.delete_owned_job(t["namespace"], stage["job"])
        error = result.stderr.strip() if result.returncode and "NotFound" not in result.stderr else ""
        if result.returncode and not result.stderr.strip():
            error = "delete exited %s" % result.returncode
    except (OSError, subprocess.TimeoutExpired) as exc:
        error = str(exc)
    detail = "NRP GPU safety stop for Job %s: %s." % (stage["job"], evidence)
    if error:
        detail = "GPU safety stop DELETE FAILED (%s); stop Job now. " % error[:120] + detail
    else:
        fingerprint = stage.get("submitted_job_fingerprint")
        if not fingerprint:
            try:
                fingerprint = _m_stage_jobs.job_fingerprint(_m_registry.manifest_doc(stage["manifest"]))
            except Exception as exc:  # The Job is already gone; record the stop even when its manifest is unreadable.
                _m_state.log("GPU safety stop %s: could not fingerprint manifest: %s" % (pod, exc))
                fingerprint = None
        _m_ladder.task_fail(n, sid, "util", "util:gpu", detail, logs, extra={"rule": "gpu", "pod": pod})

    newly_notified = False

    def record(cur):
        nonlocal newly_notified
        s = _m_state.tstage(cur, sid)
        if not error:
            s.update(state="failed", util_deleted=detail, gpu_stopped_fingerprint=fingerprint)
            if (cur.get("util_event") or {}).get("stage") == sid:
                cur.pop("util_event")
        if s.get("gpu_stop_notified"):
            return False if error else None
        s["gpu_stop_notified"] = newly_notified = True
        _m_state.tev(cur, detail)
        cur.setdefault("util", []).append("%s [gpu] %s" % (_m_state.iso(), line))
        del cur["util"][:-10]
        if cur["status"] in _m_state.TASK_HELD:
            _m_wake.queue_task_webhook(cur, "gpu_stop", summary=detail)
    _m_state.task_txn(n, record)
    if newly_notified:
        _m_ladder.to_coordinator(n, detail, deputy=False)
        _m_notify.digest("util-stop", detail, n)
    return True


def task_pod_flag(st, n, sid, pod, kind, line):
    """Route measured GPU and NRP band flags to safety rules, and other util flags to review."""
    from . import ladder as _m_ladder  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import state as _m_state  # Local import breaks orchestration cycle; patches stay on the defining module.
    if kind == "STUCK":
        _m_ladder.task_fail(n, sid, "infra", "stuck:" + _m_state.norm_sig(line.split(" ", 2)[-1])[:60], "pod %s STUCK: %s" % (pod, line[:200]))
        return
    rule = flag_rule(line)
    if rule == "lab":
        sized = _m_state.tstage(_m_state.task_load(n), sid)
        if sized.get("cpu_rule") or (sized.get("sizing_applied") or {}).get("cpu"):      # CPU request from cpu_sizing: no lab CPU flag
            line = re.sub(r"\bcpu [\d.]+/[\d.]+ \(\d+%\)(, )?", "", line)
            if not re.search(r"\b(mem|gpu) ", line):
                st["strikes"].pop(pod, None)
                return
        current_task = _m_state.task_load(n)
        shadow_utilization(current_task, _m_state.tstage(current_task, sid), pod, line, "legacy utilization review")
    if rule == "lab" and active_waiver(_m_state.task_load(n), sid):               # the owner-side lab floor only, and the fix agent showed the Job is healthy
        st["strikes"].pop(pod, None)
        return
    t = _m_state.task_load(n)
    stage = _m_state.tstage(t, sid)
    if rule == "gpu" and gpu_flag_action(n, sid, pod, line):
        return
    if rule == "nrp":
        utilization_band_action(n, sid, pod, line)
        return
    evidence = _m_sizing.memory_low_evidence(t, stage, pod) if kind == "LOW" and any(k == "mem" and int(pct) < 20 for k, use, req, pct, mx in _m_state.FLAG_RES.findall(line)) else None
    if evidence and evidence["ramp_up"]:
        return
    if stage["state"] != "running":
        return
    event = {"stage": sid, "job": stage["job"], "cls": "util", "sig": "util:" + _m_state.norm_sig(line),
             "detail": line, "ts": _m_state.now(), "evidence": evidence, "rule": rule, "pod": pod}
    def record(t):
        t.setdefault("util", []).append("%s [%s] %s" % (_m_state.iso(), rule, line[:200]))
        del t["util"][:-10]
        if not t.get("util_event"):
            t["util_event"] = event
            _m_state.tev(t, "utilization observation (stage keeps running): " + line)
            if evidence:
                _m_state.tev(t, "memory request=%gGi limit=%gGi need=%gGi right=%sGi spread=%s: %s" % (
                    evidence["request_gi"], evidence["limit_gi"], evidence["need_gi"], "%.2f" % evidence["right_gi"] if evidence["right_gi"] is not None else "n/a",
                    evidence["spread"], evidence["suggested_verdict"]))
    _m_state.task_txn(n, record)


def process_util_event(n, a):
    from . import agents as _m_agents  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import ladder as _m_ladder  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import notify as _m_notify  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import state as _m_state  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import task_agents as _m_task_agents  # Local import breaks orchestration cycle; patches stay on the defining module.
    if _m_ladder.terminal_task(n):
        return
    t = _m_state.task_load(n)
    event = t.get("util_event")
    if not event or t.get("failure") or a.dry_run:
        return
    if _m_state.tstage(t, event["stage"])["state"] != "running":
        _m_state.task_txn(n, lambda t: t.pop("util_event", None))
        return
    context = dict(t, failure=event)
    numbers = json.dumps(event.get("evidence"), sort_keys=True)
    if event.get("rule") == "nrp":                                        # below NRP's own floor: the review may not end in "no change"
        _m_state.task_txn(n, lambda cur: cur.pop("util_event", None))
        return utilization_band_action(n, event["stage"], event.get("pod", ""), event["detail"])
    if event.get("rule") == "gpu" and gpu_flag_action(n, event["stage"], event.get("pod", ""), event["detail"]):
        _m_state.task_txn(n, lambda cur: cur.pop("util_event", None))
        return
    prompt = _m_ladder.triage_prompt(context) + "\nMemory evidence (GiB): " + numbers + "\n" + _m_state.MEMORY_RULE
    line, _ = _m_task_agents.run_task_agent(n, prompt, a, kind="triage")
    if _m_agents.is_unavailable(line):
        return
    runs = _m_state.task_load(n).get("agent_runs") or []
    verdict = runs[-1].get("verdict", "ESCALATE") if runs else "ESCALATE"
    if verdict not in _m_state.TRIAGE_CLOSE and t.get("mode") == "watch":
        _m_notify.digest("util-review", "watch-only task: judge recommends fixer review; running Job left alone. " + line, n)
    elif verdict not in _m_state.TRIAGE_CLOSE:
        context["failure"]["triage_text"] = "%s: %s" % (verdict, runs[-1].get("verdict_text", line) if runs else line)
        line, _ = _m_task_agents.run_task_agent(n, _m_task_agents.task_prompt(context) + "\nMemory evidence (GiB): " + numbers + "\n" + _m_state.MEMORY_RULE, a)
        if _m_agents.is_unavailable(line):
            return
    _m_state.task_txn(n, lambda t: (t.pop("util_event", None), _m_state.tstage(t, event["stage"]).update(util_reviewed=_m_state.now()), _m_state.tev(t, "utilization review: " + line)))


def util_nrp_review(n, t, event, context, numbers, a):
    """An NRP-floor observation: the fixer resizes/restarts, or (watch-only, or the fixer left the same Job running) the coordinator chat is
    woken visibly. Never closed as "no change"."""
    from . import agents as _m_agents  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import notify as _m_notify  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import state as _m_state  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import task_agents as _m_task_agents  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import wake as _m_wake  # Local import breaks orchestration cycle; patches stay on the defining module.
    sid = event["stage"]
    before = _m_state.tstage(t, sid).get("submitted")
    line = "watch-only task: no fixer"
    if t.get("mode") != "watch":
        line, _ = _m_task_agents.run_task_agent(n, _m_task_agents.task_prompt(context) + "\nMemory evidence (GiB): " + numbers + "\n" + _m_state.MEMORY_RULE + "\n" + _m_state.NRP_UTIL_RULE, a)
        if _m_agents.is_unavailable(line):
            return
    cur = _m_state.task_load(n)
    s = _m_state.tstage(cur, sid)
    acted = s.get("submitted") != before or s["state"] != "running" or (cur.get("failure") or {}).get("stage") == sid
    text = ("NRP task %s: Job %s is below NRP's 20%% utilization floor (an NRP violation: NRP refuses new pods on the whole account when "
            "pods stay below it). %s Resize now with the sizing rule: P = whole-life peak of program memory (RSS, anon + shmem), "
            "limit = max(1.15 x P, P + 300 MiB), request = limit / 1.2 (equal to the limit at 100 pods or more); never from the working set or a cgroup "
            "memory.peak / profile peak (they count page cache); restart only if the stage resumes from saved progress, "
            "otherwise decide now whether to delete it. \"No change\" is not an allowed answer. Evidence (GiB): %s. Look: `nrp-monitor task show %s`."
            % (n, event["job"], event["detail"][:200], numbers[:900], n))

    def f(t):
        t.pop("util_event", None)
        _m_state.tstage(t, sid).update(util_reviewed=_m_state.now())
        _m_state.tev(t, "utilization review (NRP floor): " + line)
        if not acted:
            woke = _m_wake.queue_task_webhook(t, "util_nrp", summary=text)
            _m_state.tev(t, "NRP floor not fixed by the review; coordinator chat %s" % ("woken" if woke else "has no wake target (digest only)"))
    _m_state.task_txn(n, f)
    if not acted:
        _m_notify.digest("util-review", "NRP violation not fixed by the review; coordinator chat woken: " + event["detail"][:200], n)




def check_orphans(a, st):
    """the owner's running Jobs that no task, chain or registration covers go to the digest once."""
    from . import cluster as _m_cluster  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import notify as _m_notify  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import state as _m_state  # Local import breaks orchestration cycle; patches stay on the defining module.
    try:
        js = _m_cluster.jobs_in(_m_state.NS)
    except Exception:
        return
    known = set()
    for n in _m_state.task_names():
        known |= {s["job"] for s in (_m_state.task_load(n) or {}).get("stages", [])}
    known |= {j for j, r in st["jobs"].items() if r.get("status") == "watching"}
    seen = _m_notify.read_json(_m_state.ORPHANS, {})
    live = {j for j, i in js.items() if i["ours"] and i["state"] in ("running", "pending") and j not in known}
    for j in sorted(live - set(seen)):
        if not a.dry_run:
            _m_notify.digest("unregistered", "Job %s is running but no task or chain watches it" % j)
        seen[j] = _m_state.iso()
    seen = {j: v for j, v in seen.items() if j in live}
    if not a.dry_run:
        _m_notify.write_json(_m_state.ORPHANS, seen)




def _first_floor(t, s, cs, fleet, evidence):
    """memory_floor for the first container: the largest memory its pods have shown (live peaks, stored per-pod peaks, memory.peak),
    its OOM limits and the stage's recorded size."""
    peaks = list((evidence.get("peaks_gi") or {}).values()) + list((s.get("memory_rss_peaks_gi") or {}).values())
    return _m_sizing.memory_floor(t, s, cs[0]["name"], fleet, rss_peaks=peaks,
                                  oom_gi=max(list(evidence.get("oom_limits_gi") or []) + [0]), single=len(cs) == 1)


def large_input_hint(s):
    """A stage that declares 5 GB or more of input per pod reads low while it downloads: say so on the stop."""
    size = _m_sizing.declared_input_bytes(s)
    if size is None or size < _m_sizing.LARGE_INPUT_BYTES:
        return ""
    return ("; declared input %.1f GB per pod: likely its low-memory download phase; raise --ramp-seconds, prestage Job or stream inputs "
            "(spec C3)" % (size / 1e9))


def canary_stop_plan(t, s, pod):
    """(sizes, text) for a sizing canary flagged at the stop: its exempt-size restart when it fits, else the numbers. Never raises."""
    from .task import registry as _m_task_registry
    try:
        doc = _m_task_registry.manifest_doc(s["manifest"])
        cs = doc["spec"]["template"]["spec"]["containers"]
        evidence = _m_sizing.memory_low_evidence(t, s, pod)
        floors = {cs[0]["name"]: _first_floor(t, s, cs, _m_sizing.pod_count(doc), evidence)}
        return _m_sizing.canary_exempt_plan(doc, floors)
    except Exception as exc:
        return None, "peak evidence unavailable (%s: %s); no restart was attempted" % (type(exc).__name__, str(exc)[:120])


def exempt_cpu_block(t, s, containers, sizes, since):
    """Why an exempt-size restart may not lower CPU under the peak rule (the new limit must reach peak x 1.10), or None."""
    for c in containers:
        new, res = sizes[c["name"]], c.get("resources", {})
        if not any(_m_sizing.cpu_quantity(new[key]) < _m_sizing.cpu_quantity((res.get(kind) or {}).get("cpu") or "0")
                   for key, kind in (("cpu", "requests"), ("cpu_limit", "limits"))):
            continue
        peak = _m_sizing.thanos_peak_cpu(t["namespace"], s["job"], c["name"], since, _m_sizing.known_pod_names(t, s))
        if peak is None:
            return "CPU not lowered: no measured peak"
        if round(peak * _m_sizing.CPU_PEAK_HEADROOM, 6) > _m_sizing.cpu_quantity(new["cpu_limit"]):
            return "CPU not lowered: measured peak %.3g cores needs a limit above %s" % (peak, new["cpu_limit"])
    return None


def utilization_band_action(n, sid, pod, line, scheduled=False):
    """An NRP band flag always has a bounded lifetime, even for watch-only tasks."""
    from . import stage_jobs as _m_stage_jobs
    from . import cluster as _m_cluster
    from . import config as _m_config
    from . import ladder as _m_ladder
    from . import notify as _m_notify
    from . import sizing as _m_sizing
    from . import state as _m_state
    from .task import registry as _m_task_registry
    from . import timeouts as _m_timeouts
    from . import wake as _m_wake
    import math
    t = _m_state.task_load(n)
    s = _m_state.tstage(t, sid)
    if s["state"] != "running":
        return
    runtime = s.get("measured_runtime_seconds")
    ramp_up = min(float(runtime) * .25, 900) if runtime else 600
    if s.get("sizing_applied"):                                     # measured time-to-band from the sizing record (5-15 min)
        ramp_up = _m_sizing.stage_ramp(s)
    m_age = _m_state.AGE_RE.search(line)          # nrp-util-check's own age first; the pod list only when the line has none
    if m_age:
        age = int(m_age.group(1)) * 60
    else:
        try:
            age = _m_sizing.job_pod_ages(t, s).get(pod)
        except Exception:
            age = None
        if age is None:                           # unknown age never holds a band action back (it would wait forever)
            age = ramp_up
    if not scheduled and age < ramp_up:
        def record_ramp_up(cur):
            stage = _m_state.tstage(cur, sid)
            seen = stage.setdefault("nrp_ramp_up_logged", [])
            if pod not in seen:
                seen.append(pod)
                del seen[:-50]
                _m_state.tev(cur, "band flag during ramp-up (age %gm < %gm): not acted on yet" % (age / 60, ramp_up / 60))
        _m_state.task_txn(n, record_ramp_up)
        return
    first = s.get("nrp_flag_since", _m_state.now())
    _m_state.task_txn(n, lambda cur: _m_state.tstage(cur, sid).setdefault("nrp_flag_since", first))
    grace = float(_m_state.OWNER.get("nrp_violation_grace_minutes", 30)) * 60
    if not scheduled:
        _m_state.task_txn(n, lambda cur: _m_state.tstage(cur, sid).setdefault(
            "nrp_stop_observation", {"deadline": first + grace, "pod": pod, "line": line}))

    try:
        count = sum(1 for o in _m_cluster.namespace_offenders(t["namespace"]) if o["ours"])
    except Exception:
        count = 0
    stop = scheduled or _m_state.now() - first >= grace or count >= int(_m_config.util_policy().get("account_block_after_violating_pods", 4)) - 1
    canary_note = ""
    if stop and s.get("sizing_canary") and not s.get("coordinator_sized"):
        # A canary is never shrunk below what it needed: it restarts at NRP's exempt size when its peak fits there, otherwise it is
        # stopped as before and the coordinator gets the numbers and the way out (nothing restarts smaller).
        exempt_sizes, canary_note = canary_stop_plan(t, s, pod)
        if exempt_sizes:
            containers = _m_task_registry.manifest_doc(s["manifest"])["spec"]["template"]["spec"]["containers"]
            blocked = exempt_cpu_block(t, s, containers, exempt_sizes, s.get("submitted", first))
            if blocked:
                exempt_sizes, canary_note = None, canary_note + "; " + blocked
        if exempt_sizes:
            ok, why = _m_stage_jobs.utilization_restart(n, sid, container_resources=exempt_sizes)
            if ok:
                _m_state.task_txn(n, lambda cur: _m_state.tev(
                    cur, "sizing canary %s: NRP band stop replaced by a restart at exempt size (%s)" % (sid, canary_note)))
                return
            canary_note += "; the exempt-size restart failed: " + why
    if stop:
        shadow_utilization(t, s, pod, line, "NRP safety stop")
        r = _m_stage_jobs.delete_stage_job(t, s, "NRP violation safety stop")
        hint = large_input_hint(s)
        reason = "NRP band violation safety stop: " + line + hint
        if canary_note:
            reason += "; sizing canary: " + canary_note
        if hint or canary_note:        # the stop event is cut at 300 characters: the numbers and the way out get their own line
            _m_state.task_txn(n, lambda cur: _m_state.tev(cur, "stop note" + (" (sizing canary %s): %s" % (sid, canary_note) if canary_note else "") + hint))
        if r.returncode and "NotFound" not in r.stderr:
            reason += " DELETE FAILED: " + r.stderr[:150]
        else:
            _m_state.task_txn(n, lambda cur: _m_state.tstage(cur, sid).update(state="pending", util_deleted=True))
            from . import sizing_health
            sizing_health.event("stop", age_s=age, job=s.get("job"))
        if not s.get("nrp_stopped"):
            _m_state.task_txn(n, lambda cur: _m_state.tstage(cur, sid).update(nrp_stopped=True))
            _m_ladder.to_coordinator(n, reason, deputy=False)
            if _m_state.task_load(n)["status"] != "NEEDS_OWNER":
                _m_notify.push("NRP task %s: %s" % (n, reason[:250]), "nrp-stop:" + n + ":" + str(first), refs=["task:" + n])
        _m_notify.digest("util-stop", reason, n)
        return
    doc = _m_task_registry.manifest_doc(s["manifest"])
    cs = doc["spec"]["template"]["spec"]["containers"]
    evidence = _m_sizing.memory_low_evidence(t, s, pod)
    fleet = _m_sizing.pod_count(doc)
    mean_cpu = _m_sizing.thanos_mean_cpu(t["namespace"], s["job"], cs[0]["name"], s.get("submitted", first))
    def band_cpu(c, mean):
        peak = _m_sizing.thanos_peak_cpu(t["namespace"], s["job"], c["name"], s.get("submitted", first), _m_sizing.known_pod_names(t, s))
        res = c.get("resources", {})
        return None if mean is None else _m_sizing.cpu_sizing(mean, peak, tuple(res.get(k, {}).get("cpu") for k in ("requests", "limits")), fleet)
    cpu_info = {cs[0]["name"]: band_cpu(cs[0], mean_cpu)}
    cpu, cpu_limit = [(cpu_info[cs[0]["name"]] or {}).get(k) for k in ("request", "limit")]
    right, right_limit = evidence["right_gi"], evidence["right_limit_gi"]
    mem = "%dMi" % round(right * 1024) if right is not None else None
    mem_limit = "%dMi" % round(right_limit * 1024) if right_limit is not None else None
    floors = {cs[0]["name"]: _first_floor(t, s, cs, fleet, evidence)}
    mem, mem_limit, raised = _m_sizing.raise_to_floor(mem, mem_limit, floors[cs[0]["name"]])
    details = '"No change" is not an allowed answer. mean/request: %s; memory peak=%sGi proposed request=%s limit=%s; CPU mean=%s proposed=%s; grace deadline=%s' % (line, evidence["need_gi"], mem, mem_limit, mean_cpu, cpu, _m_state.iso(first + grace))
    if raised:
        details += "; memory never goes below the largest peak seen so far (P=%.2fGi, memory.peak and the recorded size count too)" % (floors[cs[0]["name"]][2] / 2**30)
    for key, use, req, pct, mx in _m_state.FLAG_RES.findall(line):
        proposed = _m_sizing.cpu_quantity(cpu) if key == "cpu" and cpu else _m_sizing.mem_bytes(mem) / 2**30 if key == "mem" and mem else None
        band = _m_config.util_policy().get("cpu_band" if key == "cpu" else "memory_band", [.2, 1.5])
        if key == "mem":   # judged on the lower of working set and RSS (nrp-util-check), so the spiky check uses it too
            rss = re.search(r"\brss ([\d.]+)Gi", line)
            use = min(float(use), float(rss.group(1))) if rss else use
        if proposed and float(use) < band[0] * proposed:
            details += "; spiky: constant request cannot fit this band; use smaller shards or make the stage resumable"
    sizes = {cs[0]["name"]: {"cpu": cpu, "memory": mem, "cpu_limit": cpu_limit, "memory_limit": mem_limit}}
    for c in cs[1:]:
        peak = _m_sizing.thanos_peak_mem(t["namespace"], s["job"], c["name"], s.get("submitted", first))
        oom = max(s.get("oom_limits_gi", []) or [0]) * 2**30
        cmean = _m_sizing.thanos_mean_cpu(t["namespace"], s["job"], c["name"], s.get("submitted", first))
        cpu_info[c["name"]] = band_cpu(c, cmean)
        ccpu, ccpu_limit = [(cpu_info[c["name"]] or {}).get(k) for k in ("request", "limit")]
        cmem = cmem_limit = None
        if peak is not None or oom:
            cmem_mib, cmem_limit_mib = _m_sizing.memory_sizing(peak or 0, fleet, math.ceil(oom * _m_state.OOM_FACTOR) if oom else 0)
            cmem, cmem_limit = "%dMi" % cmem_mib, "%dMi" % cmem_limit_mib
            floors[c["name"]] = _m_sizing.memory_floor(t, s, c["name"], fleet, peak_bytes=peak or 0, oom_gi=oom / 2**30)
            cmem, cmem_limit, _ = _m_sizing.raise_to_floor(cmem, cmem_limit, floors[c["name"]])
        sizes[c["name"]] = {"cpu": ccpu, "memory": cmem, "cpu_limit": ccpu_limit, "memory_limit": cmem_limit}
        details += "; container %s peak memory=%s CPU mean=%s proposed=%s" % (c["name"], peak, cmean, sizes[c["name"]])
    may_restart = (not s.get("coordinator_sized") and _m_timeouts.stage_resumable(s)
                   and all(v["cpu"] and v["memory"] for v in sizes.values()))
    canary = bool(s.get("sizing_canary"))
    if canary:       # a canary is never resized from its evidence: exempt size when its peak fits there, else the coordinator decides
        exempt_sizes, canary_text = _m_sizing.canary_exempt_plan(doc, floors)
        blocked = exempt_sizes and exempt_cpu_block(t, s, cs, exempt_sizes, s.get("submitted", first))
        if blocked:
            exempt_sizes, canary_text = None, canary_text + "; " + blocked
        details += "; sizing canary: " + canary_text
        sizes = exempt_sizes or sizes
        may_restart = bool(exempt_sizes) and not s.get("coordinator_sized")
    cpu_note = "; ".join("%s %s" % (name, _m_sizing.cpu_text(c)) for name, c in cpu_info.items() if c)
    details += "; " + cpu_note
    if not canary and any(c and c["needs_coordinator"] for c in cpu_info.values()):
        may_restart = False
    if may_restart and not canary and not s.get("sizing_applied"):     # a canary's exempt size ends NRP's checks: allowed
        # A low-CPU flag is answered only by a lower CPU request (or growth something needs): else the restart only resets the clock.
        low = next(((float(use), float(req)) for key, use, req, _, _ in _m_state.FLAG_RES.findall(line)     
                    if key == "cpu" and float(use) < _m_config.util_policy().get("cpu_band", [.2, 1.5])[0] * float(req)), None)
        rss = re.search(r"\brss [\d.]+Gi (\d+)%", line)           # memory is judged on the lower of working set and RSS
        memory_low = any(key == "mem" and min(int(pct), int(rss.group(1)) if rss else int(pct))
                         <= 100 * _m_config.util_policy().get("memory_band", [.2, 1.5])[0]    # printed rounded: 19.6% shows as 20%
                         for key, _, _, pct, _ in _m_state.FLAG_RES.findall(line))
        live = {c["name"]: c for c in _m_stage_jobs.submitted_size(s)}       # exact values, not the line's two decimals
        def change(name, kind, key):                                          # proposed minus submitted; None when not comparable
            new = sizes[name][key if kind == "requests" else key + "_limit"]
            old = live.get(name, {}).get(kind, {}).get(key)
            read = _m_sizing.cpu_quantity if key == "cpu" else _m_sizing.mem_bytes
            if not (new and old):
                return None
            try:
                return read(new) - read(old)
            except (ValueError, TypeError):                                   # unreadable: counts as growth, so the old path runs
                return float("inf")
        memory = [(kind, change(name, kind, "memory")) for name in sizes for kind in ("requests", "limits")]
        cpu_changes = [change(name, "requests", "cpu") for name in sizes]
        grows = any((d or 0) > 0 for _, d in memory) or sum(d or 0 for d in cpu_changes) > 1e-9
        memory_cut = memory_low and any(kind == "requests" and (d or 0) < 0 for kind, d in memory)   # flagged memory that shrinks
        lower = None in cpu_changes or sum(cpu_changes) < -1e-9
        if low and not grows and not memory_cut and not lower:
            may_restart = False
            info = cpu_info[cs[0]["name"]] or {}
            details = "Low-CPU flag, not restarted (no lower CPU request): request %g, last-10-minute use %g, peak %s, cap %s cores. %s" % (
                sum(_m_sizing.cpu_quantity(c["requests"].get("cpu", "0")) for c in live.values()), low[0], "unknown" if info.get("peak") is None else "%g" % info["peak"], info.get("cap", "unknown"), details)
    shadow_utilization(t, s, pod, line, "legacy resize/restart" if may_restart else "coordinator review")
    live_resources = {c["name"]: c.get("resources", {}) for c in cs}
    proposed_resources = {name: {k: {field: values.get(field if k == "requests" else field + "_limit") for field in ("cpu", "memory")
                                     if values.get(field if k == "requests" else field + "_limit")}
                                 for k in ("requests", "limits")} for name, values in sizes.items()}
    if canary and may_restart and not restart_changes_size(live_resources, proposed_resources):
        may_restart = False             # already at the exempt size: nothing to restart into
    unsettled = [why for why, hit in (("the pod is still in ramp-up", evidence.get("ramp_up")),
                                      ("pods without a peak yet: " + ", ".join(evidence.get("missing_peak_pods") or [])[:200],
                                       evidence.get("missing_peak_pods"))) if hit]
    if may_restart and not canary and unsettled and restart_shrinks_memory(live_resources, proposed_resources):
        # A peak taken before the pod reached its real peak would size it too small (the problem 19 OOMs): no automatic shrink then.
        may_restart = False
        details += "; automatic memory shrink refused (%s): the coordinator decides" % "; ".join(unsettled)
    if may_restart and not restart_changes_size(live_resources, proposed_resources):
        _m_notify.digest("sizing-shadow", f"{sid} {pod}: would refuse the legacy no-op restart", n)
    from . import sizing_health
    if may_restart and not sizing_health.breaker_active():

        ok, why = _m_stage_jobs.utilization_restart(n, sid, container_resources=sizes)
        if ok:
            if not canary:
                _m_state.task_txn(n, lambda cur: (_m_state.tstage(cur, sid).update(cpu_rule=True), _m_state.tev(cur, "restart sizing: " + cpu_note))[0])
            return
        details += "; restart failed: " + why
    if not s.get("nrp_woken"):
        try:
            pods = _m_cluster.job_pods(t["namespace"], s["job"])
        except (OSError, subprocess.TimeoutExpired):
            pods = []
        uid = next((meta.get("uid") for item in pods
                    if (meta := item.get("metadata", {})).get("name") == pod), None)

        def queue_review(cur):
            stage = _m_state.tstage(cur, sid)
            if stage["state"] != "running" or stage.get("submitted") != s.get("submitted") or stage.get("nrp_woken"):
                return
            observed = f"{pod} (UID {uid})" if uid else pod
            check = (f"Before acting on this warning, confirm pod {observed} is still running in {cur['namespace']} "
                     f"for stage {sid}. If the pod is gone, replaced, or no longer running, record this as a stale wake "
                     "and end this wake without changing the stage or its replacement.")
            stage["nrp_woken"] = _m_wake.queue_task_webhook(
                cur, "util_nrp", summary=check + "\n" + details,
                observation={"stage": sid, "submitted": s.get("submitted"), "pod": pod, "uid": uid},
            ) or True
            _m_state.tev(cur, details)

        _m_state.task_txn(n, queue_review)
        _m_notify.digest("util-review", details, n)


def restart_changes_size(current, proposed):
    """Compare all CPU and memory requests and limits against the running size."""
    for name, kinds in proposed.items():
        for kind, resources in kinds.items():
            for key, value in resources.items():
                old = current.get(name, {}).get(kind, {}).get(key)
                if old is None:
                    continue
                read = _m_sizing.cpu_quantity if key == "cpu" else _m_sizing.mem_bytes
                previous = read(old)
                if previous and abs(read(value) - previous) >= previous * .2 - 1e-9:
                    return True
    return False


def restart_shrinks_memory(current, proposed):
    """True when any proposed memory request or limit is below the running one."""
    for name, kinds in proposed.items():
        for kind, resources in kinds.items():
            old = current.get(name, {}).get(kind, {}).get("memory")
            if old and resources.get("memory") and _m_sizing.mem_bytes(resources["memory"]) < _m_sizing.mem_bytes(old):
                return True
    return False


def shadow_window(progress, observed, now, duration):
    """Accumulate consecutive observations; overlapping windows cannot count twice."""
    if not observed:
        return {}
    if progress and 0 <= now - progress["last"] <= 600:
        return {"first": progress["first"], "last": now, "ready": now - progress["first"] >= duration}
    return {"first": now, "last": now, "ready": False}


def shadow_utilization(task, stage, pod, line, live):
    """Shadow logging never touches the live path: any failure here is logged and swallowed."""
    try:
        _shadow_utilization(task, stage, pod, line, live)
    except Exception as exc:
        from . import state
        state.log(f"shadow decision failed for {stage.get('id')}/{pod}: {exc}")


def _shadow_utilization(task, stage, pod, line, live):
    from . import notify, sizing, state, timeouts
    rule = flag_rule(line)
    age_match = state.AGE_RE.search(line)
    runtime = stage.get("measured_runtime_seconds")
    ramp = min(.25 * runtime, 900) if runtime else 600
    if stage.get("sizing_applied"):
        ramp = sizing.stage_ramp(stage)
    if not age_match or int(age_match.group(1)) * 60 < ramp + 600 or "10m mean:" not in line:
        return
    replacement = stage.get("sizing_replacement")
    if replacement and stage.get("sizing_reflagged") != replacement:
        from . import sizing_health
        sizing_health.event("reflag", replacement=replacement)       # D8 input: a restarted stage is flagged again
        state.task_txn(task["name"], lambda cur: state.tstage(cur, stage["id"]).update(sizing_reflagged=replacement))
    stats = stage.get("sizing_applied") or {}
    previous = (stage.get("sizing_windows") or {}).get(pod, {})
    current = shadow_window(previous if previous.get("rule") == rule else {}, True, state.now(), 600 if rule == "nrp" else 1800)
    current["rule"] = rule
    if rule == "nrp":
        ledger = _m_sizing.account_ledger(task["namespace"])
        offenders = ledger["nrp"] if ledger else []
        newest = max(offenders, key=lambda o: o["created"])["pod"] if len(offenders) >= 2 else None
        proposed = ("stop newest offender" if newest == pod else "stop after second ten-minute window" if current["ready"]
                    else "wake coordinator once for redesign; no qualifying measured resize")
    elif current["ready"]:
        if runtime and 0 <= runtime - int(age_match.group(1)) * 60 < 1800:
            proposed = "let finish within 30 minutes"
        elif timeouts.stage_resumable(stage) and stats and not stage.get("sizing_shadow_restart"):
            proposed = "stop for redesign; record locks current size, so restart would be a no-op"
        else:
            proposed = "stop and block for redesign"
    else:
        proposed = "observe the lab floor"
    if current["ready"] and rule == "lab" and previous.get("ready") and stats:
        proposed += "; invalidate sizing record on repeated flag"
    def record(cur):
        observations = state.tstage(cur, stage["id"]).setdefault("sizing_windows", {})
        observations[pod] = dict(current, proposed=proposed, live=live)
        for name in list(observations)[:-400]:
            del observations[name]
    state.task_txn(task["name"], record)
    if (previous.get("proposed"), previous.get("live")) != (proposed, live):
        notify.digest("sizing-shadow", f"{stage['id']} {pod}: would {proposed}; live: {live}", task["name"])


STOP_OUTAGE_GRACE_S = 1800


def pod_running(namespace, pod):
    """True/False from a successful kubectl read, None when the read failed."""
    import json as _json
    from . import cluster as _m_cluster  # Local import breaks orchestration cycle; patches stay on the defining module.
    r = _m_cluster.kubectl("-n", namespace, "get", "pod", pod, "-o", "json")
    if r.returncode:
        return False if "NotFound" in (r.stderr or "") else None
    try:
        doc = _json.loads(r.stdout)
    except ValueError:
        return None
    return doc.get("status", {}).get("phase") == "Running" and not doc.get("metadata", {}).get("deletionTimestamp")


def due_nrp_stops():
    """Scheduled NRP safety stops (D7). At the deadline a successful read decides: still out of band stops, in band or gone
    releases. While metrics are down the deadline is kept and re-checked every pass; the stop then happens only once a read
    works, or 30 minutes past the deadline if a pod read still shows it Running. Missing data alone never deletes."""
    from . import state
    from . import cluster as _m_cluster  # Local import breaks orchestration cycle; patches stay on the defining module.
    for name in state.task_names():
        task = state.task_load(name)
        if not task or task.get("status") in ("done", "cancelled"):
            continue
        for stage in task["stages"]:
            observation = stage.get("nrp_stop_observation") or {}
            if stage.get("state") != "running" or observation.get("deadline", float("inf")) > state.now():
                continue
            pod, line = observation["pod"], observation["line"]
            def release(cur, sid=stage["id"]):
                live = state.tstage(cur, sid)
                live.pop("nrp_stop_observation", None)
                live.pop("nrp_flag_since", None)
            try:
                flagged = {o["pod"]: o["line"] for o in _m_cluster.namespace_offenders(task["namespace"])}
            except Exception:
                flagged = None
            if flagged is not None:
                if pod in flagged:
                    utilization_band_action(name, stage["id"], pod, flagged[pod], scheduled=True)
                else:
                    state.task_txn(name, release)               # back in band, finished or gone
                continue
            if state.now() - observation["deadline"] < STOP_OUTAGE_GRACE_S:
                continue                                        # metrics are down: keep the deadline, look again next pass
            running = pod_running(task["namespace"], pod)
            if running:
                utilization_band_action(name, stage["id"], pod, line, scheduled=True)
            elif running is False:
                state.task_txn(name, release)


def reset_recovered(mine, band_flagged):
    """A successful read in which a task's pods are not outside NRP's bands ends their flag clock and any scheduled stop,
    so a later re-flag starts a fresh grace period instead of stopping at once. mine: {pod: owner Job}."""
    from . import state as _m_state  # Local import breaks orchestration cycle; patches stay on the defining module.
    stages = {}
    for pod, owner in mine.items():
        located = _m_state.task_of_job(owner) if owner else None
        if located:
            stages.setdefault(located, []).append(pod)
    for (name, sid), pods in stages.items():
        if any(p in band_flagged for p in pods):
            continue
        task = _m_state.task_load(name)
        stage = next((x for x in (task or {}).get("stages", []) if x["id"] == sid), None)
        if stage and stage.get("state") == "running" and (stage.get("nrp_flag_since") or stage.get("nrp_stop_observation")):
            _m_state.task_txn(name, lambda cur, sid=sid: [_m_state.tstage(cur, sid).pop(k, None)
                                                            for k in ("nrp_flag_since", "nrp_stop_observation", "nrp_ramp_up_logged")])
