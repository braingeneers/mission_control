"""NRP monitor s3 (mechanical extraction; R3a)."""
import json
import os
import re
import subprocess
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from . import state as _m_state


S3_HEAD_WORKERS = 8


def s3_split(uri):
    """(bucket, key) of an s3://bucket/key URI that names ONE object, else None (bucket-only, empty key, or a trailing-slash 'folder')."""
    m = re.match(r"^s3://([^/]+)/(.+)$", uri) if isinstance(uri, str) else None
    return None if not m or m.group(2).endswith("/") else (m.group(1), m.group(2))


def s3_incluster_on():
    """NRP_MONITOR_S3_INCLUSTER: auto (default) = check through one in-cluster Job when the external endpoint fails; off = never."""
    return os.environ.get("NRP_MONITOR_S3_INCLUSTER", "auto").strip().lower() not in ("off", "0", "no", "false", "never")


def s3_check_job_manifest(name, args, script=_m_state.S3_JOB_SCRIPT):
    """Job that runs `bash -c SCRIPT s3check ARGS...` with the in-cluster Ceph endpoint (pods reach it when the laptop cannot reach the public one)."""
    from . import state as _m_state  # Local import breaks orchestration cycle; patches stay on the defining module.
    labels = {_m_state.OWNER_LABEL_KEY: _m_state.OWNER_LABEL, "nrp-monitor/kind": "s3check"}
    return {"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": name, "namespace": _m_state.NS, "labels": labels},
            "spec": {"activeDeadlineSeconds": 300, "backoffLimit": 0, "ttlSecondsAfterFinished": 3600,
                     "template": {"metadata": {"labels": labels}, "spec": {
                         "restartPolicy": "Never",
                         "affinity": {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": [
                             {"matchExpressions": [{"key": "kubernetes.io/hostname", "operator": "NotIn", "values": ["nrp-c17.nysernet.org"]}]}]}}},
                         "containers": [{"name": "s3check", "image": _m_state.S3_JOB_IMAGE, "imagePullPolicy": "IfNotPresent",
                                         "command": ["bash", "-c", script, "s3check"] + list(args),
                                         "env": [{"name": "AWS_SHARED_CREDENTIALS_FILE", "value": "/.aws/credentials"},
                                                 {"name": "AWS_CONFIG_FILE", "value": "/.aws/.s3cfg"},
                                                 {"name": "AWS_ENDPOINT_URL", "value": _m_state.S3_JOB_ENDPOINT},
                                                 {"name": "AWS_REQUEST_CHECKSUM_CALCULATION", "value": "when_required"},
                                                 {"name": "AWS_RESPONSE_CHECKSUM_VALIDATION", "value": "when_required"}],
                                         "resources": {"requests": {"cpu": "1", "memory": "512Mi", "ephemeral-storage": "1Gi"},
                                                       "limits": {"cpu": "1", "memory": "512Mi", "ephemeral-storage": "1Gi"}},
                                         "volumeMounts": [{"name": "prp-s3-credentials", "mountPath": "/.aws/credentials", "subPath": "credentials"},
                                                          {"name": "prp-s3-credentials", "mountPath": "/.aws/.s3cfg", "subPath": ".s3cfg"}]}],
                         "volumes": [{"name": "prp-s3-credentials", "secret": {"secretName": "prp-s3-credentials"}}]}}}}


def incluster_job(script, args, log_flag):
    """Run ONE short in-cluster Job (read-only S3 script), wait at most S3_JOB_WAIT_S, return its logs (str) or None when it could not
    be created or gave no logs; cleanup checks the Job owner. `log_flag` is the `kubectl logs` size flag, e.g. --tail=60."""
    from . import cluster as _m_cluster  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import state as _m_state  # Local import breaks orchestration cycle; patches stay on the defining module.
    name = "nrpmon-s3check-%s" % uuid.uuid4().hex[:8]
    text = None
    try:
        r = _m_cluster.kubectl("-n", _m_state.NS, "create", "-f", "-", input=json.dumps(s3_check_job_manifest(name, args, script)), timeout=60)
        if r.returncode:
            _m_state.log("s3 in-cluster check: could not create Job: %s" % (r.stderr or r.stdout).strip()[-150:])
            return None
        end = time.time() + _m_state.S3_JOB_WAIT_S
        while True:
            g = _m_cluster.kubectl("-n", _m_state.NS, "get", "job", name, "-o", "jsonpath={.status.succeeded}/{.status.failed}", timeout=30)
            ok_, bad_ = (g.stdout.strip().split("/") + ["", ""])[:2] if g.returncode == 0 else ("", "")
            if ok_ not in ("", "0") or bad_ not in ("", "0"):
                break
            if time.time() >= end:
                _m_state.log("s3 in-cluster check: Job %s not finished in %ds" % (name, _m_state.S3_JOB_WAIT_S))
                break
            time.sleep(_m_state.S3_JOB_POLL_S)
        lg = _m_cluster.kubectl("-n", _m_state.NS, "logs", "job/" + name, log_flag, timeout=60)
        text = lg.stdout if lg.returncode == 0 else None
    except Exception as e:
        _m_state.log("s3 in-cluster check: %s: %s" % (type(e).__name__, str(e)[:120]))
    finally:
        try:
            result = _m_cluster.delete_owned_job(_m_state.NS, name)
            if result.returncode:
                _m_state.log(result.stderr.strip())
        except Exception as e:
            _m_state.log("s3 in-cluster check: delete of Job %s failed: %s" % (name, str(e)[:100]))
    _m_state.log("s3 in-cluster Job %s ran (%s)" % (name, "logs read" if text is not None else "no logs"))
    return text


def s3_incluster(uris):
    """{uri: True|False|None} from ONE short in-cluster Job (EXISTS/MISSING/ERROR lines). Anything not answered EXISTS or MISSING stays
    None (callers keep their retry and escalation)."""
    from . import state as _m_state  # Local import breaks orchestration cycle; patches stay on the defining module.
    uris = [u for u in dict.fromkeys(uris) if s3_split(u)]
    res = {u: None for u in uris}
    if not uris:
        return res
    for line in (incluster_job(_m_state.S3_JOB_SCRIPT, uris, "--tail=%d" % (len(uris) + 50)) or "").splitlines():
        w = line.strip().split(" ", 1)
        if len(w) == 2 and w[1] in res and w[0] in ("EXISTS", "MISSING", "ERROR"):
            res[w[1]] = True if w[0] == "EXISTS" else False if w[0] == "MISSING" else None
    _m_state.log("s3 in-cluster check: %d URIs, %d exist, %d missing, %d unanswered" % (
        len(uris), sum(v is True for v in res.values()), sum(v is False for v in res.values()), sum(v is None for v in res.values())))
    return res


def s3_check_many(uris, c=None):
    """{uri: True|False|None}: the external head-object for each; every URI it could not answer (not a 404) goes through ONE in-cluster Job
    (unless NRP_MONITOR_S3_INCLUSTER=off). None is never success."""
    from . import state as _m_state  # Local import breaks orchestration cycle; patches stay on the defining module.
    uniq = list(dict.fromkeys(uris))
    if len(uniq) > 1:                                                   # one aws CLI start per HEAD (~1 s): ask in parallel, not in a row
        with ThreadPoolExecutor(max_workers=min(S3_HEAD_WORKERS, len(uniq))) as pool:
            out = dict(zip(uniq, pool.map(lambda u: s3_exists(u, c), uniq)))
    else:
        out = {u: s3_exists(u, c) for u in uniq}
    todo = [u for u, v in out.items() if v is None and s3_split(u)]
    if todo and s3_incluster_on():
        _m_state.log("s3 external check failed for %d URI(s); falling back to one in-cluster Job" % len(todo))
        _m_state.PASS["s3_incluster"] = _m_state.PASS.get("s3_incluster", 0) + len(todo)
        out.update(s3_incluster(todo))
    return out


def s3_prepass(a):
    """Once per pass, before chains and tasks run: gather the success markers (running stages whose Job finished or vanished) and
    gates (pending stages' after_s3) that will be checked, check them all, and keep the answers in S3_PASS for this pass.
    Only here is the in-cluster fallback used, so a pass makes at most one S3-check Job however many URIs failed."""
    from . import cluster as _m_cluster  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import state as _m_state  # Local import breaks orchestration cycle; patches stay on the defining module.
    _m_state.S3_PASS, _m_state.S3_PASS_AT = {}, {}
    if a.dry_run or not s3_incluster_on():
        return
    want, conf = [], {}

    def jobs_of(ns):
        try:
            return _m_cluster.jobs_in(ns)
        except Exception:
            return None

    for n in [x for x in _m_state.task_names() if (_m_state.task_load(x) or {}).get("status") in _m_state.TASK_LIVE]:
        t = _m_state.task_load(n)
        js = jobs_of(t["namespace"])
        if js is None:
            continue
        for s in t["stages"]:
            if s["state"] == "running" and (js.get(s["job"]) or {"state": "ok"})["state"] == "ok":
                want += s["done_s3"]
            elif s["state"] == "pending" and (s.get("after_s3") or s.get("waiting_on")) and all(_m_state.tstage(t, x)["state"] == "done" for x in s["after"]):
                want += s.get("after_s3", [])
    for u, v in s3_check_many([u for u in dict.fromkeys(want) if s3_split(u)], None).items():
        if v is not None:
            _m_state.S3_PASS[u] = v
            _m_state.S3_PASS_AT[u] = time.time()


def s3_endpoint(c=None):
    """The endpoint an external HEAD uses: NRP_MONITOR_S3_ENDPOINT, else the task's s3_endpoint, else the lab default."""
    from . import state as _m_state  # Local import breaks orchestration cycle; patches stay on the defining module.
    return os.environ.get("NRP_MONITOR_S3_ENDPOINT") or (c or {}).get("s3_endpoint") or _m_state.DEFAULT_S3


def s3_head(uri, c=None):
    """ONE exact `aws s3api head-object`, never answered from the pass cache. Returns {"ok": True|False|None, "endpoint", "profile",
    "bucket", "key", "result"}: ok True = the key exists, False = a definite 404 Not Found, None = could not tell (403, 5xx, network,
    timeout, expired token, odd output, a URI that is not one object). `result` is the plain-words HEAD outcome for events and logs."""
    from . import config as _m_config  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import state as _m_state  # Local import breaks orchestration cycle; patches stay on the defining module.
    c = c or {}
    bk = s3_split(uri)
    ep = s3_endpoint(c)
    out = {"ok": None, "endpoint": ep or "(aws default)", "profile": c.get("aws_profile") or "(default)",
           "bucket": bk[0] if bk else "", "key": bk[1] if bk else uri, "result": ""}
    if bk is None:
        out["result"] = "not a single-object s3://bucket/key URI"
        _m_state.log("s3 head %s: %s" % (uri, out["result"]))
        return out
    cmd = ["aws"]
    if ep:
        cmd += ["--endpoint-url", ep]
    if c.get("aws_profile"):
        cmd += ["--profile", c["aws_profile"]]
    try:
        r = subprocess.run(cmd + ["s3api", "head-object", "--bucket", bk[0], "--key", bk[1], "--output", "json"],
                           capture_output=True, text=True, timeout=120, env=_m_config.aws_env())
    except Exception as e:
        out["result"] = "no answer: %s: %s" % (type(e).__name__, str(e)[:100])
        _m_state.log("s3 head %s: %s" % (uri, str(e)[:100]))
        return out
    if r.returncode == 0:
        try:
            if isinstance(json.loads(r.stdout), dict):
                out.update(ok=True, result="200 OK (key exists)")
                return out
        except ValueError:
            pass
        out["result"] = "rc=0 but unreadable output"
        _m_state.log("s3 head %s rc=0 but unreadable output" % uri)
        return out
    err = r.stderr or ""
    if "(404)" in err and "HeadObject" in err:                            # HEAD has no body: "An error occurred (404) when calling the HeadObject operation: Not Found"
        out.update(ok=False, result="404 Not Found (rc=%s)" % r.returncode)
        return out
    out["result"] = "rc=%s %s" % (r.returncode, err.strip()[-100:])      # 403, 5xx, could not connect, expired token...
    _m_state.log("s3 head %s rc=%s %s" % (uri, r.returncode, err.strip()[-100:]))
    return out


def s3_exists(uri, c, wait_only=False):
    """EXACT object check: True (this key exists) / False (404 Not Found) / None (could not tell). Fail-closed.
    Uses `aws s3api head-object`, never `aws s3 ls`: `ls s3://b/k` is a PREFIX match, so `.../DONE` was satisfied by `.../DONE.1`
    (and `DONE.1` by `DONE.10`), the monitor declared an Indexed Job finished while shards were still running and deleted its pods
    (finch-feature-followup, 2026-11-06). None = 403/5xx/network/timeout/odd output/a URI that is not one object; callers retry and
    escalate after repeated passes, they never treat None as success. `c` may be {} (aws_profile, s3_endpoint).
    The pass cache (S3_PASS) answers True for the whole pass (a marker does not un-exist) but a cached MISSING answer only for
    S3_NEG_TTL_S: passes run for minutes (731 s on 2026-12-10) and the marker is often written during one. Problem 18: a marker
    missing at the start of a pass was reported missing at its end, 6.5 min after it was written.
    wait_only=True (a gate that only decides "wait or go", never fails anything) accepts the pass answer whatever its age: the gate is
    asked again next pass, and a stale "missing" costs one more wait, never a wrong failure."""
    from . import state as _m_state  # Local import breaks orchestration cycle; patches stay on the defining module.
    if s3_split(uri) is None:
        return s3_head(uri, c)["ok"]                                                         # logs the bad URI
    if _m_state.S3_PASS is not None and uri in _m_state.S3_PASS:                              # answered earlier in this pass (s3_prepass)
        v = _m_state.S3_PASS[uri]
        if v is not False or wait_only:
            return v
        at = (_m_state.S3_PASS_AT or {}).get(uri)
        if at is not None and time.time() - at < _m_state.S3_NEG_TTL_S:                       # fresh enough to trust a 404; older: ask again
            return False
    return s3_head(uri, c)["ok"]


def s3_outputs_check(uris, c=None):
    """The check before a stage whose Job succeeded may be called an outputs failure. Returns (verdict, text, uri): verdict "present" (every
    marker exists), "missing" (a marker is DEFINITELY absent: exact HEADs that bypass every cache all answered 404, the first now and
    S3_RECHECK_N more S3_RECHECK_GAP_S apart), or "unknown" (some HEAD could not tell: 403/5xx/network/timeout; that is an infra
    retry for the caller, never an outputs failure). `text` names the endpoint, bucket/key and the exact HEAD result; `uri` is the marker it stopped at."""
    from . import state as _m_state  # Local import breaks orchestration cycle; patches stay on the defining module.
    for u in uris:
        h = s3_head(u, c)
        tries = 1
        while h["ok"] is False and tries <= _m_state.S3_RECHECK_N:                           # a 404: ask again, the cached/early answer may be stale
            time.sleep(_m_state.S3_RECHECK_GAP_S)
            h = s3_head(u, c)
            tries += 1
        where = "endpoint %s, profile %s, bucket %s, key %s" % (h["endpoint"], h["profile"], h["bucket"], h["key"])
        if h["ok"] is True:
            if tries > 1:
                _m_state.log("s3 outputs check %s: missing at first, exists on HEAD %d (%s): the early answer was stale" % (u, tries, where))
            continue
        if h["ok"] is None:
            return "unknown", "exact HEAD could not tell after %d attempt(s): %s (%s)" % (tries, h["result"], where), u
        return "missing", "exact HEAD answered 404 Not Found on all %d attempts over %ds (%s)" % (
            tries, _m_state.S3_RECHECK_GAP_S * (tries - 1), where), u
    return "present", "", None


def save_logs(c, s, reason):
    """Last ~200 log lines + describe of the Job and its pods, kept because pods vanish."""
    from . import cluster as _m_cluster  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import state as _m_state  # Local import breaks orchestration cycle; patches stay on the defining module.
    ns, job = c["namespace"], s["job"]
    parts = ["# chain %s step %s job %s  saved %s\n# reason: %s\n" % (c["name"], s["id"], job, _m_state.iso(), reason)]
    for title, args in (("logs (last 200 lines)", ["logs", "job/" + job, "--all-containers", "--tail=200"]),
                        ("describe job", ["describe", "job", job]),
                        ("describe pods", ["describe", "pods", "-l", "job-name=" + job])):
        try:
            r = _m_cluster.kubectl("-n", ns, *args, timeout=120)
            body = (r.stdout if r.returncode == 0 else "(kubectl failed rc=%d: %s)\n%s" % (r.returncode, r.stderr.strip()[:200], r.stdout))
        except Exception as e:
            body = "(kubectl error: %s)" % str(e)[:150]
        parts.append("\n## %s\n%s" % (title, body[-40000:]))
    p = _m_state.CHAINS / c["name"] / "logs" / ("%s.txt" % s["id"])
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(parts)[-100000:])
    return str(p)

