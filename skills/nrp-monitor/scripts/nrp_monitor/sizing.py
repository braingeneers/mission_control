"""NRP monitor sizing (mechanical extraction; R3a)."""
import json
import math
import re
import sys
import time
from pathlib import Path

from . import cluster as _m_cluster, state as _m_state


def cpu_quantity(value):
    text = str(value).strip()
    factor = {"m": .001, "u": .000001, "n": .000000001}.get(text[-1:], 1)
    return float(text[:-1] if factor != 1 else text) * factor






def true_memory_peak(text, container=None):
    """Read the helper's JSON lines. RSS fallback is evidence, not a cgroup true peak."""
    peaks = []
    for line in text.splitlines():
        if not line.startswith("NRP_MEMORY_PEAK "):
            continue
        try:
            row = json.loads(line.split(" ", 1)[1])
            value = row["bytes"]
            if (row.get("source") in ("cgroup_v2", "cgroup_v1") and
                    row.get("container") == container and
                    isinstance(value, int) and not isinstance(value, bool) and value > 0):
                peaks.append(value)
        except (ValueError, KeyError, TypeError):
            continue
    return max(peaks) if peaks else None


def saved_memory_peak(t, s, container=None, all_attempts=False):
    from . import state as _m_state  # Local import breaks orchestration cycle; patches stay on the defining module.
    logs = _m_state.task_dir(t["name"]) / "logs"
    paths = logs.glob(s["job"] + "-a*.txt") if all_attempts else [logs / ("%s-a%d.txt" % (s["job"], s.get("attempt", 1)))]
    peaks = []
    for path in paths:
        try:
            peak = true_memory_peak(path.read_text(), container)
            if peak: peaks.append(peak)
        except OSError:
            pass
    return max(peaks) if peaks else None




def mem_bytes(q):
    """Bytes of a Kubernetes memory quantity ('512Mi', '4Gi', '2G', '123456'); None when not understood."""
    from . import state as _m_state  # Local import breaks orchestration cycle; patches stay on the defining module.
    m = re.fullmatch(r"([\d.]+)([A-Za-z]{0,2})", str(q).strip())
    if not m or m.group(2) not in _m_state._MEM_UNITS:
        return None
    try:
        return float(m.group(1)) * _m_state._MEM_UNITS[m.group(2)]
    except ValueError:
        return None


def mem_text(b):
    import math
    return "%dGi" % math.ceil(b / 2 ** 30) if b >= 2 ** 30 else "%dMi" % max(64, math.ceil(b / 2 ** 20))


def zero_node_reason(doc):
    """Required selectors are AND; affinity terms are OR. Read errors fail open."""
    from . import cluster as _m_cluster
    from . import state as _m_state
    global UTIL_NODE_CACHE
    spec = doc["spec"]["template"]["spec"]
    selector = spec.get("nodeSelector") or {}
    required = spec.get("affinity", {}).get("nodeAffinity", {}).get("requiredDuringSchedulingIgnoredDuringExecution")
    if not selector and required is None:
        return None
    if "util_nodes" not in _m_state.PASS:
        try:
            r = _m_cluster.kubectl("get", "nodes", "-o", "json")
            UTIL_NODE_CACHE = json.loads(r.stdout)["items"] if r.returncode == 0 else None
        except Exception:
            UTIL_NODE_CACHE = None
        _m_state.PASS["util_nodes"] = len(UTIL_NODE_CACHE) if UTIL_NODE_CACHE is not None else -1
    nodes = UTIL_NODE_CACHE
    if nodes is None:
        return None
    def matches(e, labels):
        k, op, vals = e["key"], e["operator"], e.get("values", [])
        v = labels.get(k)
        if op == "In": return v in vals
        if op == "NotIn": return v not in vals
        if op == "Exists": return k in labels
        if op == "DoesNotExist": return k not in labels
        if op in ("Gt", "Lt"):
            try: return int(v) > int(vals[0]) if op == "Gt" else int(v) < int(vals[0])
            except (ValueError, TypeError, IndexError): return False
        return False
    for node in nodes:
        if node.get("spec", {}).get("unschedulable"):
            continue
        labels = node["metadata"].get("labels", {})
        if any(labels.get(k) != v for k, v in selector.items()):
            continue
        if required is None:
            return None
        for term in required.get("nodeSelectorTerms", []):
            if (term.get("matchExpressions") or term.get("matchFields")) and all(matches(e, labels) for e in term.get("matchExpressions", [])) and all(
                    matches(e, {"metadata.name": node["metadata"]["name"]}) for e in term.get("matchFields", [])):
                return None
    return "zero schedulable nodes match nodeSelector=%s required nodeAffinity=%s" % (selector, required)


UTIL_NODE_CACHE = None


def thanos_peak_mem(ns, job, container, since_ts, per_pod=False):
    """Peak program memory (RSS: anon + shmem, never the working set, which counts page cache) of the Job's pods (one container)
    since `since_ts`, from NRP's Prometheus; None when unavailable."""
    window = max(300, int(_m_state.now() - since_ts) + 120)
    expr = 'max(max_over_time(container_memory_rss{namespace="%s",pod=~"%s-.*",container="%s"}[%ds]))' % (ns, job, container, window)
    if per_pod:
        expr = expr.replace("max(max_over_time", "max by (pod) (max_over_time", 1)
    res = _m_cluster.thanos_query(expr)
    if per_pod:
        import math
        peaks = {}
        for r in res:
            try:
                value = float(r["value"][1])
                if math.isfinite(value) and value >= 0:
                    peaks[r["metric"]["pod"]] = value
            except (KeyError, ValueError, TypeError, IndexError):
                continue
        return peaks
    return float(res[0]["value"][1]) if res else None



def job_pod_ages(t, s, pods=None):
    """Ages from each pod's start time, falling back to its creation time."""
    from . import cluster as _m_cluster
    from . import state as _m_state
    if pods is None:
        pods = _m_cluster.job_pods(t["namespace"], s["job"])
    return {p["metadata"]["name"]: max(0, _m_state.now() - (
        _m_state.parse_ts(p.get("status", {}).get("startTime") or p["metadata"].get("creationTimestamp", ""))
        or _m_state.now())) for p in pods}


def memory_low_evidence(t, s, flagged_pod):
    from . import cluster as _m_cluster  # Local import breaks orchestration cycle; patches stay on the defining module.
    from . import state as _m_state  # Local import breaks orchestration cycle; patches stay on the defining module.
    from .task import registry as _m_task_registry  # Local import breaks orchestration cycle; patches stay on the defining module.
    import math
    import statistics
    doc = _m_task_registry.manifest_doc(s["manifest"])
    containers = doc["spec"]["template"]["spec"]["containers"]
    resources = containers[0].get("resources", {})
    request = (mem_bytes(resources.get("requests", {}).get("memory", "")) or 0) / 2**30
    limit = (mem_bytes(resources.get("limits", {}).get("memory", "")) or 0) / 2**30
    runtime = s.get("measured_runtime_seconds")
    threshold = float(runtime) * .25 if runtime else 1800
    pods = _m_cluster.job_pods(t["namespace"], s["job"])
    ages = job_pod_ages(t, s, pods)
    age = ages.get(flagged_pod, max(0, _m_state.now() - s.get("pod_started", _m_state.now())))
    since = min(s.get("memory_since", _m_state.now()), t.get("created", _m_state.now()), s.get("submitted", _m_state.now()),
                *(_m_state.now() - age for age in ages.values()))
    peaks = thanos_peak_mem(t["namespace"], s["job"], containers[0]["name"], since, per_pod=True)
    true_peak = container_memory_peak(t, s, containers[0]["name"], single=len(containers) == 1, all_attempts=True)
    previous = s.get("memory_rss_peaks_gi", {})
    peaks = {k: max(v / 2**30, previous.get(k, 0)) for k, v in peaks.items()} | {k: v for k, v in previous.items() if k not in peaks}
    for name in peaks:
        ages.setdefault(name, None)
    oom = [b / 2**30 for b, _ in effective_oom_limits(t, s)]       # recorded limits and signatures, a stale oom@ read as the limit the pod ran with
    # The limit each OOMKilled container was submitted with, from live pods and from the recorded pods that are gone.
    from . import pod_evidence as _m_pod_evidence  # Local import breaks orchestration cycle; patches stay on the defining module.
    gone = _m_pod_evidence.synthetic_pods(_m_pod_evidence.stage_records(t, s), {(p.get("metadata") or {}).get("name") for p in pods})
    for _pod, _container, text in _m_pod_evidence.oom_victims(pods + gone):
        b = mem_bytes(text)
        if b: oom.append(b / 2**30)
    # P is the peak of program memory (RSS) only; memory.peak and the working set count page cache and are never a sizing input.
    peak = max(peaks.values(), default=0)
    need = max([peak] + oom)
    oom_bytes = max(oom, default=0) * 2**30
    right = right_limit = None
    if peak or oom:
        request_mib, limit_mib = memory_sizing(peak * 2**30, pod_count(doc), math.ceil(oom_bytes * _m_state.OOM_FACTOR) if oom_bytes else 0)
        right, right_limit = request_mib / 1024, limit_mib / 1024
    spread = max(peaks.values()) / statistics.median(peaks.values()) if peaks and statistics.median(peaks.values()) else None
    missing = sorted((set(ages) | {flagged_pod}) - set(peaks))
    verdict = "missing peaks: review" if not peaks or missing or right is None else ("sized correctly" if right is not None and request <= 1.2 * right else "oversized")
    finished = set(s.get("memory_completed_pods", [])) | {p["metadata"]["name"] for p in pods if p.get("status", {}).get("phase") == "Succeeded"}
    low_whole_life = sorted(k for k, v in peaks.items() if k in finished and v < .2 * request)
    if spread and spread > 3 and low_whole_life and not missing: verdict = "inputs differ in size"
    _m_state.task_txn(t["name"], lambda t: _m_state.tstage(t, s["id"]).update(memory_rss_peaks_gi=peaks, oom_limits_gi=sorted(set(oom)), memory_since=since, memory_completed_pods=sorted(finished)))
    return dict(peaks_gi=peaks, ages_seconds=ages, request_gi=request, limit_gi=limit, oom_limits_gi=oom,
                true_peak_gi=true_peak / 2**30 if true_peak else None, need_gi=need, right_gi=right, right_limit_gi=right_limit, spread=spread, suggested_verdict=verdict, ramp_up=age < threshold,
                missing_peak_pods=missing, low_whole_life=low_whole_life, measured_runtime_seconds=runtime, remaining_seconds=max(0, runtime-age) if runtime else None)



def memory_floor(t, s, name, fleet, peak_bytes=0, rss_peaks=(), oom_gi=0, single=False):
    """What a monitor-chosen utilization restart may never go below for one container: (request MiB, limit MiB, P bytes), or None when
    nothing is known. P is the largest memory the pod has shown so far: the live RSS peak, every stored per-pod RSS peak, and any saved
    memory.peak (a floor only: it counts page cache, so it is never a sizing input elsewhere). The memory rule is applied to that P
    (limit = max(1.15 x P, P + 300 MiB), request = limit / 1.2, the OOM floor), and the stage's recorded size (an applied sizing record) is a
    floor too. A download-phase peak is only the peak so far: this keeps a restart from sizing below what the pod has already needed."""
    saved = container_memory_peak(t, s, name, single=single, all_attempts=True) or 0
    p = max([peak_bytes or 0, saved] + [float(x) * 2**30 for x in rss_peaks])
    oom_floor = math.ceil(oom_gi * 2**30 * _m_state.OOM_FACTOR) if oom_gi else 0
    request = limit = 0
    if p or oom_floor:
        request, limit = memory_sizing(p, fleet, oom_floor)
    recorded = ((s.get("sizing_applied") or {}).get("resources") or {}).get(name) or {}
    for kind in ("requests", "limits"):
        value = mem_bytes(str((recorded.get(kind) or {}).get("memory", "")))
        if value:
            request, limit = ((max(request, math.ceil(value / MIB)), limit) if kind == "requests"
                              else (request, max(limit, math.ceil(value / MIB))))
    limit = max(limit, request)
    return (request, limit, p) if limit else None


def raise_to_floor(memory, memory_limit, floor):
    """(memory, limit, raised): a proposed "NNNMi" request and limit lifted to the floor from memory_floor, never lowered."""
    if not floor or memory is None:
        return memory, memory_limit, False
    request, limit = floor[0], floor[1]
    have = (mem_bytes(memory) or 0) / MIB
    have_limit = (mem_bytes(memory_limit) or 0) / MIB if memory_limit else have
    if have >= request and have_limit >= limit:
        return memory, memory_limit, False
    return "%dMi" % max(have, request), "%dMi" % max(have_limit, limit), True


EXEMPT_MEMORY_B = 2_000_000_000       # NRP's small-pod exemption: request of at most 1 CPU and 2,000,000,000 bytes, limit within 20%
EXEMPT_LIMIT_B = 2_400_000_000


def canary_exempt_plan(doc, floors):
    """For a sizing canary a utilization restart may only do one thing: go to NRP's exempt size when the pod, sized by the one rule from
    its largest peak so far, fits inside the exemption. Returns (sizes, why): sizes for utilization_restart's container_resources
    (1 CPU, request 2,000,000,000 B, limit 2,400,000,000 B) or None; why gives the numbers (and the way out when it does not fit).
    floors: {container name: memory_floor(...) or None}."""
    import copy
    pod = copy.deepcopy(doc["spec"]["template"]["spec"])
    containers = pod.get("containers", [])
    if len(containers) != 1:
        return None, (f"the pod has {len(containers)} containers: an exempt size is only chosen for a single-container canary; "
                      "stage the download first (prestage Job) or stream inputs, or size it by hand; see spec C3")
    name = containers[0]["name"]
    floor = floors.get(name)
    if not floor:
        return None, f"no peak was observed for {name} yet, so no exempt size can be shown to fit; wait for evidence or size it by hand"
    request, limit, p = floor
    seen = (f"peak so far P={p / 2**30:.2f} GiB needs request {request}Mi / limit {limit}Mi ({request * MIB / 1e9:.2f} / {limit * MIB / 1e9:.2f} GB) "
            f"vs the exemption's {EXEMPT_MEMORY_B / 1e9:g} / {EXEMPT_LIMIT_B / 1e9:g} GB")
    sizes = {name: {"cpu": "1", "cpu_limit": "1", "memory": str(EXEMPT_MEMORY_B), "memory_limit": str(EXEMPT_LIMIT_B)}}
    containers[0]["resources"] = {"requests": {"cpu": "1", "memory": str(EXEMPT_MEMORY_B)},
                                  "limits": {"cpu": "1", "memory": str(EXEMPT_LIMIT_B)}}
    if request * MIB > EXEMPT_MEMORY_B or limit * MIB > EXEMPT_LIMIT_B or not pod_exempt(pod):
        return None, (seen + ": does not fit, so it is not restarted smaller; stage the download first (prestage Job) or stream inputs; see spec C3")
    return sizes, seen + ": fits NRP's exemption"


def known_pod_names(t, s):
    """The exact names of the Job's pods (live listing and this attempt's records) when at least as many are known as the Job
    has pods; otherwise () so that no pod's peak is left out."""
    from . import cluster as _m_cluster
    from . import pod_evidence as _m_pod_evidence
    from .task import registry as _m_task_registry
    try:
        count = pod_count(_m_task_registry.manifest_doc(s["manifest"]))
        names = {p["metadata"]["name"] for p in _m_cluster.job_pods(t["namespace"], s["job"])}
        names |= {n for n, r in _m_pod_evidence.stage_records(t, s).items()
                  if not r.get("compact") and r.get("attempt") == s.get("attempt", 1)}
    except Exception:
        return ()
    return tuple(sorted(names)) if len(names) >= count else ()


def thanos_peak_cpu(ns, job, container, since_ts, pods=()):
    """Whole-life peak CPU rate for one Job container; None without samples."""
    window = max(300, int(_m_state.now() - since_ts) + 120)
    # Job pods are JOB-xxxxx, or JOB-INDEX-xxxxx when Indexed: never another Job's JOB-full-xxxxx.
    pattern = "|".join(map(re.escape, pods)) if pods else re.escape(job) + "-([0-9]+-)?[a-z0-9]{5}"
    rows = _m_cluster.thanos_query('max(max_over_time(rate(container_cpu_usage_seconds_total{namespace=%s,pod=~%s,container=%s}[5m])[%ds:30s]))' % (json.dumps(ns), json.dumps(pattern), json.dumps(container), window))
    return float(rows[0]["value"][1]) if rows else None


def thanos_mean_cpu(ns, job, container, since_ts):
    """Whole-life mean CPU cores of one Job container (all its pods); None without samples."""
    window = max(300, int(_m_state.now() - since_ts) + 120)
    rows = _m_cluster.thanos_query('avg(avg_over_time(rate(container_cpu_usage_seconds_total{namespace=%s,pod=~%s,container=%s}[5m])[%ds:30s]))' % (json.dumps(ns), json.dumps(re.escape(job) + "-.*"), json.dumps(container), window))
    return float(rows[0]["value"][1]) if rows else None


def container_memory_peak(t, s, container, single=False, all_attempts=False):
    """Saved cgroup peak, allowing unnamed legacy evidence only for a single container."""
    peak = saved_memory_peak(t, s, container, all_attempts=all_attempts)
    if peak is None and single:
        peak = saved_memory_peak(t, s, all_attempts=all_attempts)
    return peak


MIB = 2**20
SIZING_MARGIN_PERCENT = 115
SIZING_MARGIN_MIB = 300
EQUAL_RESOURCES_AT = 100


class SizingHold(ValueError):
    """A stage waiting for evidence or capacity, outside the failure/retry ladder."""


def positive_number(value):
    import math
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def memory_sizing(peak_bytes, fleet_size=1, oom_floor=0):
    """THE memory rule (spec B2), the only place it is computed: P = peak program memory (anon + shmem, never the working set);
    limit = max(1.15 x P, P + 300 MiB), at least the OOM floor; request = limit / 1.2 (ceil), equal to the limit at 100 pods or
    more. Returns (request MiB, limit MiB). Every prompt, template and code path that sizes memory goes through here."""
    peak = math.ceil(peak_bytes)
    limit = max((peak * SIZING_MARGIN_PERCENT + 100 * MIB - 1) // (100 * MIB),
                (peak + (SIZING_MARGIN_MIB + 1) * MIB - 1) // MIB, math.ceil(oom_floor / MIB))
    return (limit if fleet_size >= EQUAL_RESOURCES_AT else (limit * 5 + 5) // 6), limit


def cpu_millicores(mean_cores, fleet_size=1):
    """CPU rule (spec B2): request = measured mean cores (at least 0.1), limit within 1.2 x request (equal at 100 pods or more)."""
    request = max(100, math.ceil(mean_cores * 1000))
    return request, request if fleet_size >= EQUAL_RESOURCES_AT else request * 6 // 5


CPU_PEAK_HEADROOM = 1.10      # NRP: limits slightly above the highest anticipated peak


def cpu_sizing(mean_cores, peak_cores=None, manifest=None, fleet_size=1, low_mean=None):
    """THE CPU request rule. With a measured peak: the limit is at least peak x 1.10; the request is the smallest whole number of
    cores whose limit (1.2 x the request, equal at 100 pods or more) reaches that, never below the mean rounded up to 0.1 core.
    The result is never below the manifest's request (the pilot's sizing; the sampled peak is noisy): the larger one is kept
    and the limit follows it. Without a peak: the manifest's (request, limit) exactly as submitted. A request above
    the cap (the larger of the small-pod CPU value and the lowest input's mean `low_mean` / band floor) is never lowered: `needs_coordinator` holds the record. None when there is neither."""
    from . import config
    policy = config.util_policy()      # NRP does not check the CPU band at or under the small-pod CPU value
    cap = max(policy.get("small_pod_exempt", {}).get("cpu", 1), (mean_cores if low_mean is None else low_mean) / policy.get("cpu_band", [.2, 2.0])[0])
    if positive_number(peak_cores):
        equal = fleet_size >= EQUAL_RESOURCES_AT
        need = math.ceil(round(peak_cores * CPU_PEAK_HEADROOM * 1000, 6))       # millicores the limit must reach
        milli = max(math.ceil(need / (1000 if equal else 1200)) * 1000, math.ceil(round(mean_cores * 10, 6)) * 100)
        reason = "limit reaches measured peak x 1.10, request in whole cores"
        floor = math.ceil(round(cpu_quantity(manifest[0]) * 1000, 6)) if manifest and manifest[0] else 0
        if floor > milli:
            milli, reason = floor, "kept the manifest's request (above the measured-peak rule)"
        request, limit = f"{milli}m", f"{milli if equal else milli * 6 // 5}m"
    elif manifest and manifest[0]:
        request, limit = str(manifest[0]), str(manifest[1] or manifest[0])
        reason = "no measured CPU peak: kept the manifest's request and limit as submitted"
    else:
        return None
    over = cpu_quantity(request) > cap + 1e-9
    if over:
        reason += "; above NRP's band cap, not lowered: needs the coordinator"
    return {"peak": peak_cores, "mean": mean_cores, "low_mean": mean_cores if low_mean is None else low_mean, "cap": round(cap, 3), "request": request, "limit": limit,
            "reason": reason, "needs_coordinator": over}


def cpu_text(c):
    peak = "unknown" if c["peak"] is None else f"{c['peak']:.3g}"
    low = f", lowest input {c['low_mean']:.3g}" if c.get("low_mean", c["mean"]) < c["mean"] else ""
    return f"CPU request {c['request']} limit {c['limit']} (peak {peak}, mean {c['mean']:.3g}{low}, cap {c['cap']:.3g} cores): {c['reason']}"


def utilization_verdict(lowest_mean_bytes, request_bytes):
    """NRP's 20% band and the lab's 40% floor (the pass/refuse rule on the memory request): "NRP-infeasible", "lab-infeasible" or "pass"."""
    utilization = lowest_mean_bytes / request_bytes
    return "NRP-infeasible" if utilization < .2 else "lab-infeasible" if utilization < .4 else "pass"


def measured_resources(peak_bytes, lowest_mean_bytes, mean_cores, fleet_size, oom_floor=0, peak_cpu=None, manifest_cpu=None):
    """Derive rounded resources and the feasibility of their actual request. A missing post-ramp mean (a run too short to have
    one) gives the verdict "unmeasured": only a pod inside NRP's exemption can go on without it."""
    if not all(positive_number(x) for x in (peak_bytes, mean_cores)) or not (lowest_mean_bytes is None or positive_number(lowest_mean_bytes)):
        raise SizingHold("program-memory peak, full post-ramp mean and mean CPU are required")
    if lowest_mean_bytes is not None and lowest_mean_bytes > peak_bytes:
        raise SizingHold("program-memory mean exceeds peak")
    request, limit = memory_sizing(peak_bytes, fleet_size, oom_floor)
    cpu = cpu_sizing(mean_cores, peak_cpu, manifest_cpu, fleet_size)
    if cpu is None:
        raise SizingHold("no measured CPU peak and no manifest CPU request to keep")
    if lowest_mean_bytes is None:
        verdict = "unmeasured"
    else:
        verdict = utilization_verdict(lowest_mean_bytes, request * MIB)
    return {"requests": {"cpu": cpu["request"], "memory": f"{request}Mi"},
            "limits": {"cpu": cpu["limit"], "memory": f"{limit}Mi"}}, verdict


def parse_sizing_lines(text):
    rows = []
    for line in text.splitlines():
        if line.startswith("NRP_SIZING "):
            try:
                row = json.loads(line.split(" ", 1)[1])
                if isinstance(row, dict) and row.get("version") == 1:
                    rows.append(row)
            except ValueError:
                continue
    return rows


def pod_count(doc):
    spec = doc["spec"]
    return max(spec.get("parallelism", 1), spec.get("completions", 1), 1)


def render_canary_indexes(doc):
    """Canary Jobs only: let one failed index fail alone. A multi-index Indexed Job gets `backoffLimitPerIndex: 0` and
    `maxFailedIndexes` equal to its completions, and loses the Job-wide `backoffLimit` (it defaults to the maximum when a per-index
    limit is set; the registered file keeps backoffLimit 0 for validation). With the Job-wide limit of 0 the first failed pod fails
    the whole Job and the controller deletes the siblings still measuring (hschweig-s21-canary, 2026-12-10). The Job still always
    ends: every index either completes or fails once, and activeDeadlineSeconds is unchanged. Returns True when it changed the doc;
    a Job that is not an Indexed multi-index Job is left alone."""
    spec = doc.get("spec") or {}
    n = spec.get("completions")
    if spec.get("completionMode") != "Indexed" or type(n) is not int or n < 2:
        return False
    spec["backoffLimitPerIndex"] = 0
    spec["maxFailedIndexes"] = n
    spec.pop("backoffLimit", None)
    return True


PREVIEW = None          # {"docs": {path: parsed manifest}, "s3": {uri: json}} while a preview command runs, else None


class preview_cache:
    """A preview (sizing-gate / sizing-identity) judges many stages of one record against files that cannot change while it runs, so each
    manifest is parsed once, each S3 record is read once, and no later stage repeats either. Outside a preview nothing is cached (the monitor's
    long-lived passes always read the current file). Nests: an inner use shares the outer one's cache."""
    def __enter__(self):
        global PREVIEW
        self.outer = PREVIEW
        PREVIEW = PREVIEW if PREVIEW is not None else {"docs": {}, "s3": {}}
        return PREVIEW

    def __exit__(self, *exc):
        global PREVIEW
        PREVIEW = self.outer


def manifest_cached(path):
    """The parsed manifest at `path`. In a preview the same object is shared (read-only: copy before editing); otherwise a fresh parse."""
    from .task import registry
    if PREVIEW is None:
        return registry.manifest_doc(path)
    docs = PREVIEW["docs"]
    if path not in docs:
        docs[path] = registry.manifest_doc(path)
    return docs[path]


def s3_json_cached(uri):
    """read_s3_json(uri), once per uri while a preview runs."""
    if PREVIEW is None:
        return read_s3_json(uri)
    if uri not in PREVIEW["s3"]:
        PREVIEW["s3"][uri] = read_s3_json(uri)
    return PREVIEW["s3"][uri]


def stage_doc(stage):
    try:
        return manifest_cached(stage["manifest"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def group_stages(task, stage):
    """Stages that declare the same sizing.record share one record and form one fan-out (this stage included)."""
    uri = (stage.get("sizing") or {}).get("record")
    if not uri:
        return [stage]
    others = [x for x in task.get("stages", []) if x["id"] != stage["id"] and (x.get("sizing") or {}).get("record") == uri]
    return others + [stage]


def is_fanout(stage, doc, task=None):
    """More than one pod, an explicit fanout flag, a stage that declares a sizing record or canary (it is meant to be part of a
    fan-out whose siblings may not be registered yet), or a shared sizing record (many one-pod Jobs are one fan-out)."""
    spec = doc["spec"]
    sizing = stage.get("sizing") or {}
    return (stage.get("fanout") is True or max(spec.get("parallelism", 1), spec.get("completions", 1)) > 1
            or bool(sizing.get("record") or sizing.get("canary"))
            or (task is not None and len(group_stages(task, stage)) > 1))


def stage_images(doc):
    pod = doc["spec"]["template"]["spec"]
    return {c["name"]: c.get("image", "").rsplit("@", 1)[-1]
            for c in pod["containers"] + pod.get("initContainers", [])}


def stage_commit(task, doc):
    """Prefer the shipped byte digest when the workload uses an S3 code bundle."""
    pod = doc["spec"]["template"]["spec"]
    bundles = sorted({e.get("value", "") for c in pod["containers"] + pod.get("initContainers", [])
                      for e in c.get("env", []) if e.get("name") == "NRP_CODE_SHA256"})
    if bundles and all(re.fullmatch(r"[0-9a-f]{64}", x) for x in bundles):
        return "+".join(bundles)
    return (task.get("code") or {}).get("sha") or (task.get("code") or {}).get("commit")


def sizing_identity(task, stage, doc):
    settings = stage.get("sizing") or {}
    images, commit = stage_images(doc), stage_commit(task, doc)
    manifest_pod = doc["spec"]["template"]["spec"]
    has_bundle = any(e.get("name") in ("NRP_CODE_URI", "NRP_CODE_SHA256")
                     for c in manifest_pod["containers"] + manifest_pod.get("initContainers", []) for e in c.get("env", []))
    tier, count = settings.get("input_tier"), settings.get("process_count")
    if not settings:
        raise SizingHold(NO_SIZING_BLOCK)
    if (not images or any(not re.fullmatch(r"sha256:[0-9a-f]{64}", x) for x in images.values())
            or not isinstance(tier, str) or not tier.strip() or type(count) is not int or count < 1
            or not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40,64}(?:\+[0-9a-f]{64})*", commit)
            or (has_bundle and any(len(x) != 64 for x in commit.split("+")))):
        raise SizingHold("sizing identity requires pinned images, fixed code, input tier and process count")
    shared = len(group_stages(task, stage)) > 1
    return {"stage": "record:" + settings["record"] if shared and settings.get("record") else stage["id"],
            "commit": commit, "images": images, "input_tier": tier, "process_count": count}


NO_SIZING_BLOCK = "no sizing block on this stage: run on the production stage, or use --stage-json"
CANARY_EXEMPT = "canary: exempt (measuring Job), no record needed"
SMALL_GPU_MINUTES = 30


def small_gpu_check(task, stage, doc):
    """A small GPU stage (<= 30 GPU-minutes in total, data prestaged on CPU) is one pod with the model loaded once and no
    canary or record. Anything that would fan it out, or that is not small, is refused."""
    from . import cluster
    if stage.get("sizing_canary"):
        raise SizingHold("a measuring Job cannot be a small_gpu_stage")
    if not cluster.pod_gpu_request({"spec": doc["spec"]["template"]["spec"]}):
        raise SizingHold("small_gpu_stage is declared but the manifest requests no GPU")
    minutes = stage.get("gpu_minutes")
    if not positive_number(minutes):
        raise SizingHold("small_gpu_stage needs gpu_minutes: the estimated total GPU work of the whole stage, after prestaging")
    if is_fanout(stage, doc, task):
        raise SizingHold("merge into one pod: a small GPU stage runs as one GPU pod (model loaded once, inputs prestaged, items "
                         "processed back to back), not a fan-out")
    if minutes > SMALL_GPU_MINUTES:
        raise SizingHold(f"gpu_minutes {minutes:g} is over {SMALL_GPU_MINUTES}: use the canary path with shards that run at "
                         "least warm-up plus 10 minutes of real GPU work")


TRUSTED_OOM_SOURCES = ("limit from the pod", "limit from the applied sizing record")   # an oom@ detail that names where its limit came from is not stale


def stage_oom_records(task, stage):
    """The attempts and the open failure of this stage whose signature is oom@LIMIT (the dicts themselves, so a correction can edit them)."""
    return [r for r in [*task.get("attempts", []), task.get("failure") or {}]
            if r.get("stage") == stage["id"] and str(r.get("sig", "")).startswith("oom@")]


def stage_applied_limit(stage, container=None):
    """Memory limit (bytes) the stage's applied sizing gave `container`; the only container when none is named; 0 when it does not say."""
    resources = (stage.get("sizing_applied") or {}).get("resources") or {}
    row = resources.get(container) if container else (next(iter(resources.values())) if len(resources) == 1 else None)
    return mem_bytes(str(((row or {}).get("limits") or {}).get("memory", ""))) or 0


def correct_oom_limit(task, stage, limit_bytes, detail="", only_applied=False, container=None):
    """(bytes, source) of the limit the OOMKilled pod really ran with when `limit_bytes` (read from an `oom@X` signature) is larger than
    that; (limit_bytes, "") when nothing proves it wrong. Older code took X from the manifest file, which holds the unsized value of a
    record-sized stage, so X could name a limit the pod never had. Sources: the recorded pods' own limits (pod evidence), then the stage's
    applied sizing (sizing_applied). A signature whose detail says the limit came from the pod or the applied sizing is never touched
    (unless `only_applied`, the coordinator's explicit --from-applied). The result only ever lowers a value."""
    if not limit_bytes or (not only_applied and any(w in (detail or "") for w in TRUSTED_OOM_SOURCES)):
        return limit_bytes, ""
    if not only_applied:
        from . import pod_evidence as _m_pod_evidence  # Local import breaks orchestration cycle; patches stay on the defining module.
        pods = _m_pod_evidence.synthetic_pods(_m_pod_evidence.stage_records(task, stage), set())
        seen = [b for b in (mem_bytes(v[2]) for v in _m_pod_evidence.oom_victims(pods) if not container or v[1] == container) if b and b < limit_bytes]
        if seen:
            return max(seen), "pod evidence"
    applied = stage_applied_limit(stage, container)
    if applied and applied < limit_bytes:
        return applied, "sizing_applied"
    return limit_bytes, ""


def effective_oom_limits(task, stage, container=None):
    """[(limit bytes, where it came from)]: every OOM limit on record for this stage, wrong values already corrected to the limit the pod
    really ran with (correct_oom_limit), so the OOM floor and the explicit-resize check never read a stale `oom@4Gi`."""
    out, stale = [], set()
    for rec in stage_oom_records(task, stage):
        text = str(rec["sig"]).split("@", 1)[1]
        b = mem_bytes(text)
        if not b:
            continue
        true, source = correct_oom_limit(task, stage, b, rec.get("detail", ""), container=container)
        if source:
            stale.add(round(b))
            out.append((true, "attempt signature oom@%s, corrected to %s (%s)" % (text, mem_shown(true), source)))
        else:
            out.append((b, "attempt signature oom@%s" % text))
    for gi in stage.get("oom_limits_gi") or []:
        if round(gi * 2**30) not in stale:                      # a value a stale signature put there is dropped with it
            out.append((gi * 2**30, "recorded OOM limit %s" % mem_shown(gi * 2**30)))
    for name, row in (stage.get("oom_sizing") or {}).items():
        if row.get("limit_bytes") and (not container or name == container):
            out.append((row["limit_bytes"], "limit of the record-sized pod that was killed (%s)" % name))
    return out


def oom_floor_detail(task, stage, container, identity, samples, single=False):
    """(floor bytes, text): minimum limit from recorded OOMs, strictly above the limit that was killed (OOM'd limit x the Tier 0 factor),
    and the numbers behind it. Unattributed historical OOMs conservatively apply to every container."""
    candidates = effective_oom_limits(task, stage)
    floor, source = max(candidates, default=(0, ""), key=lambda x: x[0])
    latest = (stage.get("oom_sizing") or {}).get(container, {})
    if (single and floor and latest.get("limit_bytes") == floor
            and latest.get("identity") and latest["identity"].get("stage") == identity["stage"]
            and any(latest["identity"].get(k) != identity[k] for k in ("commit", "images"))
            and all(0 < (mem_bytes(s.get("memory_limit_bytes")) or 0) < floor for s in samples)):
        return 0, ""
    if not floor:
        return 0, ""
    from . import state
    # The OOM'd limit itself already failed: the floor is the Tier 0 raise of it, so a re-sized retry cannot repeat the kill.
    raised = math.ceil(floor * state.OOM_FACTOR)
    return raised, "OOM floor %s = %s x killed limit %s (%s)" % (mem_shown(raised), state.OOM_FACTOR, mem_shown(floor), source)


def oom_floor(task, stage, container, identity, samples, single=False):
    return oom_floor_detail(task, stage, container, identity, samples, single)[0]


def correct_stale_oom_limits(name, stage_id=None, only_applied=False, container=None, dry_run=False):
    """Correct, in the task's own state, every `oom@X` signature (attempts, the open failure) and the stage's recorded OOM limit that
    names a limit larger than the pod ran with: lower it to the true limit and record a task event "corrected OOM limit 4Gi -> 1342Mi
    (source: ...)". Runs in every monitor pass (narrow and safe: it only lowers a wrong value to a documented applied one) and from
    `task oom-limit NAME STAGE --from-applied`. Returns the event texts; writes nothing when there are none."""
    from . import state
    messages = []

    def apply(t):
        del messages[:]
        for stage in t.get("stages", []):
            if stage_id and stage["id"] != stage_id:
                continue
            for rec in stage_oom_records(t, stage):
                text = str(rec["sig"]).split("@", 1)[1]
                b = mem_bytes(text)
                true, source = correct_oom_limit(t, stage, b, rec.get("detail", ""), only_applied=only_applied, container=container)
                if not source or true >= b:
                    continue
                new_text = mem_shown(true)
                rec["sig"] = "oom@" + new_text
                rec["detail"] = ("OOMKilled at memory limit %s (corrected from %s; limit from %s)" % (
                    new_text, text, "the pod" if source == "pod evidence" else "the applied sizing record"))[:400]
                if stage.get("oom_limits_gi"):
                    stage["oom_limits_gi"] = sorted({true / 2**30 if abs(x * 2**30 - b) < 1024 else x for x in stage["oom_limits_gi"]})
                messages.append("stage %s: corrected OOM limit %s -> %s (source: %s)" % (stage["id"], text, new_text, source))
                if not dry_run:
                    state.tev(t, messages[-1])
        if dry_run or not messages:
            return False
    state.task_txn(name, apply)
    return messages


OOM_HOLD_EVENTS = 2         # a second OOM among the stages of one record holds the record's not-yet-started stages (coordinator choice, 2026-12-10)
OOM_HOLD_FRACTION = .10     # ... or OOMs on more than this share of the record's stages, whichever comes first


def note_record_oom(task, stage, limit_bytes):
    """Called in the failure transaction of a record-sized stage that was OOMKilled: keep one event on the STAGE (never on another stage,
    never in the S3 record) with the limit that was killed and the peak the monitor has seen, for the record-level check."""
    applied = stage.get("sizing_applied") or {}
    names = [n for n, v in (applied.get("resources") or {}).items() if limit_bytes and mem_bytes(v["limits"]["memory"]) == limit_bytes] \
        or list((applied.get("resources") or {}))
    peaks = [container_memory_peak(task, stage, n, single=len(applied.get("resources") or {}) == 1, all_attempts=True) or 0 for n in names]
    peaks.append(max((stage.get("memory_rss_peaks_gi") or {}).values(), default=0) * 2**30)
    from . import state
    stage.setdefault("sizing_oom_events", []).append({
        "record": applied.get("record"), "attempt": stage.get("attempt", 1), "ts": state.now(), "job": stage.get("job"),
        "limit_bytes": limit_bytes or None, "peak_bytes": max(peaks) or None, "input_bytes": stage.get("input_bytes")})


def record_oom_groups(task):
    """{record digest: {"uri", "events": [(stage, event)], "stages": [stage ids sharing the record]}} for the OOM events of this task that
    came after the last release of the hold (`task resume --release-record-hold`). The record is the sizing.record URI the stages declare."""
    released = task.get("sizing_oom_released") or {}
    out = {}
    for stage in task.get("stages", []):
        for event in stage.get("sizing_oom_events") or []:
            digest = event.get("record")
            if not digest or event.get("ts", 0) <= released.get(digest, 0):
                continue
            group = out.setdefault(digest, {"uri": (stage.get("sizing") or {}).get("record") or "?", "events": [], "stages": []})
            group["events"].append((stage, event))
            if not group["stages"]:
                group["stages"] = [x["id"] for x in group_stages(task, stage)]
    return out


def record_oom_tripped(group):
    """True when the record's OOMs reach the hold: OOM_HOLD_EVENTS events (a second OOM, on any stage of the record, the same stage
    again after its raised retry included), or OOMs on more than OOM_HOLD_FRACTION of the record's stages. One OOM never trips it."""
    events = len(group["events"])
    oomed = len({stage["id"] for stage, _ in group["events"]})
    return events >= OOM_HOLD_EVENTS or (events > 1 and oomed > OOM_HOLD_FRACTION * len(group["stages"]))


def mem_shown(b):
    """A memory size for people, exact (1342Mi stays 1342Mi; mem_text rounds up to a whole Gi above 1Gi, which is right for a request, not for evidence)."""
    return "%dGi" % (b / 2**30) if b >= 2**30 and b % 2**30 == 0 else "%dMi" % round(b / MIB)


def record_oom_lines(group, limit=8):
    """The evidence for the coordinator: one line per OOM, which input (stage, job, declared bytes), the peak against the limit."""
    lines = []
    for stage, event in group["events"][:limit]:
        inp = event.get("input_bytes")
        inp = max(inp) if isinstance(inp, list) and inp else inp
        peak, lim = event.get("peak_bytes"), event.get("limit_bytes")
        lines.append("stage %s (job %s, attempt %s%s): OOMKilled at limit %s, peak %s" % (
            stage["id"], event.get("job"), event.get("attempt"), ", input %.1f GB" % (inp / 1e9) if positive_number(inp) else "",
            mem_shown(lim) if lim else "unknown", "%s (%.0f%% of the limit)" % (mem_shown(peak), 100 * peak / lim) if peak and lim else
            (mem_shown(peak) if peak else "not recorded")))
    if len(group["events"]) > limit:
        lines.append("... and %d more" % (len(group["events"]) - limit))
    return lines


def stage_local_oom(task):
    """True when the task's open failure is an OOM on a record-sized stage whose record is NOT held: it concerns that stage only, so the
    task's other pending stages keep submitting while the failure is handled."""
    f = task.get("failure") or {}
    if not str(f.get("sig", "")).startswith("oom@"):
        return False
    stage = next((x for x in task.get("stages", []) if x["id"] == f.get("stage")), None)
    applied = (stage or {}).get("sizing_applied")
    return bool(applied) and applied.get("record") not in (task.get("sizing_oom_holds") or {})


def phase_verdict(sample, gpu):
    """Phase keys are optional: a missing key is zero, and a run with no timings at all counts as all compute.
    A GPU stage still needs both download and upload timings (zero when absent); without them it must be a small_gpu_stage."""
    runtime = sample.get("runtime_seconds")
    if not positive_number(runtime):
        raise SizingHold("runtime is required")
    durations = sample.get("phases_seconds")
    if durations is None:
        durations = {}
    if not isinstance(durations, dict):
        raise SizingHold("invalid phase durations")
    if gpu and not {"download", "upload"} <= durations.keys():
        raise SizingHold("a GPU stage needs download and upload durations (zero when absent), or declare small_gpu_stage "
                         "(30 GPU-minutes or less: one pod, no canary)")
    if any(type(x) not in (int, float) or not 0 <= x <= runtime for x in durations.values()):
        raise SizingHold("invalid phase duration")
    for phase in ("download", "upload") if gpu else ("low_memory",):
        if durations.get(phase, 0) > max(300, .1 * runtime):
            raise SizingHold(f"{phase} phase is too long; prestage on CPU or shorten that phase")
    if gpu and (not positive_number(sample.get("gpu_percent")) or not 100 >= sample["gpu_percent"] >= 40):
        raise SizingHold("measured GPU utilization must meet the 40% floor")


def resolve_canary(task, sizing):
    """(task, stage) of the measuring Job: a stage id in this task, or TASK/STAGE for a canary registered alone."""
    from . import state
    ref = (sizing or {}).get("canary")
    if not isinstance(ref, str):
        return None, None
    owner = task
    if "/" in ref:
        name, ref = ref.split("/", 1)
        owner = state.task_load(name)
        if not owner or owner.get("namespace") != task.get("namespace"):
            return None, None
    return owner, next((x for x in owner.get("stages", []) if x["id"] == ref), None)


def check_canary(task, stage, doc, identity=None):
    """Everything about the measuring Job that does not need the S3 record: done, small enough, same code and images, and
    (when it declares them) the same input tier and process count. Returns (canary task, canary stage, identity)."""
    from . import config
    from .task import registry
    sizing = stage.get("sizing") or {}
    owner, canary = resolve_canary(task, sizing)
    same_task = owner is task or (owner or {}).get("name") == task.get("name")
    if (not canary or (same_task and canary["id"] == stage["id"]) or not canary.get("sizing_canary")
            or canary.get("state") != "done"):
        raise SizingHold("a completed measuring Job with a sizing record is required before fan-out")
    canary_doc = manifest_cached(canary["manifest"])
    cap = min(3, config.util_policy().get("smoke_max_jobs", 3))
    if not 1 <= max(canary_doc["spec"].get(k, 1) for k in ("completions", "parallelism")) <= cap:
        raise SizingHold("measuring Job exceeds smoke_max_jobs")
    identity = identity or sizing_identity(task, stage, doc)
    if stage_images(canary_doc) != identity["images"] or stage_commit(owner, canary_doc) != identity["commit"]:
        raise SizingHold("measuring Job code/image differs from production")
    declared = canary.get("sizing_identity")
    if declared:
        for key, label in (("input_tier", "input tier"), ("process_count", "process count")):
            if declared.get(key) != identity[key]:
                raise SizingHold(f"measuring Job {label} {declared.get(key)!r} differs from production {identity[key]!r}")
    elif not same_task:
        raise SizingHold("a canary in another task must declare the input tier and process count it measured: "
                         f"nrp-monitor task sizing-declare {owner['name']} {canary['id']} --input-tier T --process-count N")
    return owner, canary, identity


def read_sizing_record(task, stage, doc):
    sizing = stage.get("sizing") or {}
    uri = sizing.get("record")
    from . import s3
    if not s3.s3_split(uri):
        raise SizingHold("a completed measuring Job with a sizing record is required before fan-out")
    _, _, identity = check_canary(task, stage, doc)
    record = s3_json_cached(uri)
    if record is None:
        raise SizingHold("sizing record is missing or unreadable")
    if not isinstance(record, dict) or record.get("version") != 1 or record.get("identity") != identity:
        raise SizingHold("sizing record does not match stage, code, images, input tier and process count")
    return record


def read_s3_json(uri):
    from .task import registry
    import subprocess
    try:
        result = subprocess.run([*registry.aws_cmd(), "s3", "cp", uri, "-"], capture_output=True,
                                text=True, timeout=20, check=True)
        return json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def build_sizing_record(task, stage, doc, markers):
    """Assemble the record from the measuring Job's own success markers; the agent never writes samples."""
    rows = []
    for marker in markers:
        found = (marker or {}).get("nrp_sizing") if isinstance(marker, dict) else None
        rows.extend(found if isinstance(found, list) else [found] if isinstance(found, dict) else [])
    if not rows:
        raise SizingHold("the measuring Job's markers carry no NRP_SIZING rows")
    _, canary = resolve_canary(task, stage.get("sizing"))
    if canary and canary.get("job") and canary.get("submitted"):        # rows without their own CPU peak get the whole canary Job's
        names = known_pod_names(resolve_canary(task, stage.get("sizing"))[0], canary)
        peaks = {c: thanos_peak_cpu(task["namespace"], canary["job"], c, canary["submitted"], names) for c in {r.get("container") for r in rows} if c}
        rows = [dict(r, peak_cpu_cores=peaks[r["container"]]) if peaks.get(r.get("container")) and not r.get("peak_cpu_cores") else r
                for r in rows]
    record = {"version": 1, "identity": sizing_identity(task, stage, doc), "samples": rows}
    record["cpu"] = record_cpu(rows, doc)
    missing = sum(not isinstance(m, dict) or not m.get("nrp_sizing") for m in markers)
    if missing:                                    # partial canary: some pods failed, the survivors' measurements are kept
        record["partial"] = {"markers": len(markers), "missing": missing}
    return record


def record_cpu(rows, doc):
    """{container: cpu_sizing result} written into the record: peak, mean, cap, request, reason and needs_coordinator."""
    out = {}
    for c in doc["spec"]["template"]["spec"]["containers"]:
        mine = [r for r in rows if r.get("container") == c["name"]]
        means = [r["mean_cpu_cores"] for r in mine if positive_number(r.get("mean_cpu_cores"))]
        peaks = [r["peak_cpu_cores"] for r in mine if positive_number(r.get("peak_cpu_cores"))]
        manifest = tuple(((c.get("resources") or {}).get(k) or {}).get("cpu") for k in ("requests", "limits"))
        sized = means and cpu_sizing(max(means), max(peaks, default=None), manifest, pod_count(doc), min(means))
        if sized:
            out[c["name"]] = sized
    return out


def replay_cpu(record, peak=None, manifest=None, fleet_size=1):
    """Offline: per container, the old request (whole-run mean) and the new one for a saved record. Reads nothing but `record`."""
    out = {}
    for name in sorted({r["container"] for r in record["samples"]}):
        mine = [r for r in record["samples"] if r["container"] == name]
        mean = max(r["mean_cpu_cores"] for r in mine)
        found = peak or max((r["peak_cpu_cores"] for r in mine if positive_number(r.get("peak_cpu_cores"))), default=None)
        old = "%dm" % cpu_millicores(mean, fleet_size)[0]
        out[name] = (old, cpu_sizing(mean, found, manifest, fleet_size, min(r["mean_cpu_cores"] for r in mine)))
    return out


def replay_main(argv=None):
    import argparse
    p = argparse.ArgumentParser(description="replay the CPU rule on a saved sizing record (offline)")
    p.add_argument("record")
    p.add_argument("--peak", type=float, help="measured peak cores (default: the record's)")
    p.add_argument("--manifest-cpu", help="manifest CPU request, used when there is no peak")
    p.add_argument("--pods", type=int, default=1)
    a = p.parse_args(argv)
    with open(a.record) as f:
        record = json.load(f)
    for name, (old, new) in replay_cpu(record, a.peak, (a.manifest_cpu, None), a.pods).items():
        print(f"{name}: old request {old}; new " + (cpu_text(new) if new else "unchanged manifest (no peak; pass --manifest-cpu)"))


def partial_reason(record):
    """Why a partial record can never gate a fan-out, or "". Every role must be measured (two heavy inputs and one typical):
    a missing heaviest input leaves the peak unknown, a missing typical input leaves the 40% lab floor unchecked. The canary is
    re-measured instead (the Job is re-run whole: Kubernetes cannot re-run one index)."""
    part = record.get("partial") if isinstance(record, dict) else None
    if not part:
        return ""
    roles = [x.get("input_role") for x in record.get("samples") or [] if isinstance(x, dict)]
    gone = []
    if roles.count("heavy") < 2:
        gone.append("heaviest-input")
    if roles.count("typical") < 1:
        gone.append("typical-input")
    return (f"sizing record is partial: {part.get('missing')} of {part.get('markers')} canary pods produced no measurement"
            + (f" ({' and '.join(gone)} measurement missing)" if gone else "")
            + "; a partial canary never gates a fan-out, re-measure the canary")


def note_partial_canary(task, stage, job):
    """A canary Job that ended with some indexes failed: keep the survivors' measurements and the index split in the stage state,
    once per attempt (the survivors' markers stay in S3; the failed pod's evidence is in the stage's pod_evidence and saved log).
    Returns the stored summary or None."""
    from . import state
    status = (job or {}).get("status") or {}
    failed, done = status.get("failedIndexes") or "", status.get("completedIndexes") or ""
    if not stage.get("sizing_canary") or not failed:
        return None
    attempt = stage.get("attempt", 1)
    if (stage.get("partial_canary") or {}).get("attempt") == attempt:
        return stage["partial_canary"]
    markers = []
    for uri in stage.get("done_s3", []):
        marker = read_s3_json(uri)
        markers.append(marker if isinstance(marker, dict) else None)
    rows = [x for m in markers if m for x in ((m.get("nrp_sizing") if isinstance(m.get("nrp_sizing"), list) else [m.get("nrp_sizing")]) or [])
            if isinstance(x, dict)]
    keep = ("input", "input_role", "container", "peak_anon_shmem_bytes", "lowest_10m_anon_shmem_bytes", "mean_cpu_cores", "exit_code")
    note = {"attempt": attempt, "failed_indexes": failed, "completed_indexes": done, "markers_present": sum(m is not None for m in markers),
            "markers_expected": len(markers), "survivors": [{k: x[k] for k in keep if k in x} for x in rows][:6], "ts": state.now()}

    def save(cur):
        state.tstage(cur, stage["id"])["partial_canary"] = note
        state.tev(cur, "canary %s ended with failed indexes [%s]; completed [%s]; %d of %d pods left a measurement. Fan-out stays blocked, "
                  "the canary is re-measured" % (stage["id"], failed, done or "none", note["markers_present"], note["markers_expected"]))
    state.task_txn(task["name"], save)
    return note


def write_sizing_record(uri, record):
    import subprocess
    from .task import registry
    try:
        r = subprocess.run([*registry.aws_cmd(), "s3", "cp", "-", uri], input=json.dumps(record), capture_output=True,
                           text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)[:200]
    return r.returncode == 0, r.stderr[:200]


def evaluate_record(task, stage, record, group=None):
    """The verdict of one record for every stage that shares it, without touching any state. Raises SizingHold on a refusal."""
    import copy
    group = group or group_stages(task, stage)
    docs = {x["id"]: stage_doc(x) for x in group}
    total = sum(pod_count(d) for d in docs.values() if d)
    for member in group:
        doc = docs[member["id"]]
        if doc is None:
            raise SizingHold(f"stage {member['id']}: its manifest cannot be read")
        if sizing_identity(task, member, doc) != record["identity"]:
            raise SizingHold(f"stage {member['id']}: it does not share the record's identity (commit, images, input tier, process count)")
        try:
            apply_sizing_record(task, member, copy.deepcopy(doc), record, 1, extra_pods=total - pod_count(doc))
        except SizingHold as exc:
            raise SizingHold(f"stage {member['id']}: {exc}") from None


AUTO_RETRIES = 3


def auto_records(n):
    """Write the sizing record as soon as a measuring Job is done, for every production stage waiting on it, and judge it.
    A pass is a digest row only. The owner is woken only when the verdict is a refusal (redesign, NRP- or lab-infeasible,
    warm-up over 15 minutes, batch shorter than production, ...) or the record cannot be built. Runs once per finished canary
    (keyed on its done timestamp); `task sizing-record` stays as the manual re-run."""
    from . import ladder, notify, state
    task = state.task_load(n)
    if not task or ladder.terminal_task(n) or task.get("status") in state.TASK_HELD:
        return
    seen = set()
    for stage in task["stages"]:
        sizing = stage.get("sizing")
        if not sizing or stage.get("state") != "pending" or sizing.get("record") in seen:
            continue
        owner, canary = resolve_canary(task, sizing)
        if not canary or canary.get("state") != "done" or not canary.get("sizing_canary"):
            continue
        seen.add(sizing["record"])
        group = [x for x in group_stages(task, stage) if x.get("state") == "pending"]
        mark = (stage.get("sizing_auto") or {})
        if mark.get("canary_done") == canary.get("done_ts") and mark.get("final"):
            continue
        tries = mark.get("tries", 0) if mark.get("canary_done") == canary.get("done_ts") else 0
        outcome, message = "pass", ""
        try:
            doc = stage_doc(stage)
            if doc is None:
                raise SizingHold("the production manifest cannot be read")
            check_canary(task, stage, doc)
            markers = [read_s3_json(u) for u in canary.get("done_s3", [])]
            if not markers or any(m is None for m in markers):
                outcome, message = "retry", "the measuring Job's success markers could not be read"
            else:
                record = build_sizing_record(task, stage, doc, markers)
                ok, why = write_sizing_record(sizing["record"], record)
                if not ok:
                    outcome, message = "retry", "the record could not be written: " + why
                else:
                    try:
                        evaluate_record(task, stage, record)
                    except SizingHold as exc:
                        outcome, message = "refused", str(exc)
        except SizingHold as exc:
            outcome, message = "unbuilt", str(exc)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            outcome, message = "unbuilt", f"{type(exc).__name__}: {str(exc)[:160]}"
        if outcome == "retry":
            tries += 1
            if tries < AUTO_RETRIES:
                state.task_txn(n, lambda cur, g=group, t=tries: [state.tstage(cur, x["id"]).update(
                    sizing_auto={"canary_done": canary.get("done_ts"), "tries": t, "final": False}) for x in g])
                continue
            outcome, message = "unbuilt", message + f" (after {tries} passes)"
        label = f"{owner['name']}/{canary['id']}" if owner is not task and owner.get("name") != task.get("name") else canary["id"]
        stamp = {"canary_done": canary.get("done_ts"), "tries": tries, "final": True, "verdict": outcome, "ts": state.now()}
        def mark_all(cur, g=group, stamp=stamp, message=message, label=label):
            for x in g:
                state.tstage(cur, x["id"]).update(sizing_auto=dict(stamp))
            state.tev(cur, f"sizing record for {', '.join(x['id'] for x in g)} from {label}: {stamp['verdict']}"
                      + (f" ({message})" if message else ""))
        state.task_txn(n, mark_all)
        names = ", ".join(x["id"] for x in group)
        if outcome == "pass":
            notify.digest("sizing-record", f"record written for {names} from {label}: verdict pass", n)
        else:
            text = (f"sizing record for {names}: " + ("REFUSED: " if outcome == "refused" else "could not be built: ") + message
                    + ". Redesign or re-measure; `nrp-monitor task sizing-record` re-runs it by hand.")
            notify.digest("sizing-record", text, n)
            ladder.to_coordinator(n, text, deputy=False)


def cmd_sizing_declare(args):
    """Declare the input tier and process count an already-registered measuring Job measured (needed for a cross-task canary)."""
    from . import state
    task = state.task_load(args.name)
    stage = next((x for x in (task or {}).get("stages", []) if x["id"] == args.stage), None)
    if not stage or not stage.get("sizing_canary"):
        print(f"{args.name}/{args.stage} is not a measuring Job (sizing_canary)")
        return 1
    if not args.input_tier.strip() or args.process_count < 1:
        print("an input tier and a positive process count are required")
        return 1
    def put(cur):
        state.tstage(cur, args.stage)["sizing_identity"] = {"input_tier": args.input_tier, "process_count": args.process_count}
        state.tev(cur, f"stage {args.stage}: measured input tier {args.input_tier!r}, process count {args.process_count} declared")
    state.task_txn(args.name, put)
    print(f"declared {args.input_tier!r} x {args.process_count} on {args.name}/{args.stage}")
    return 0


MANIFEST_NOT_FOUND = "ERROR: manifest not found"
MANIFEST_NOT_FOUND_EXIT = 3          # distinct from 1 (HELD / refused) and 2 (usage)


def preview_exit(err):
    """The exit code for a preview that could not start: 3 for a missing manifest, 1 for anything else."""
    return MANIFEST_NOT_FOUND_EXIT if str(err).startswith(MANIFEST_NOT_FOUND) else 1


def stage_json_files(args):
    value = getattr(args, "stage_json", None)
    return [value] if isinstance(value, str) else list(value or [])


def draft_stages(args):
    """The draft stages of --stage-json FILE [FILE ...]: a file holds one stage object, a list of stage objects, or a whole
    TASK.json (its `stages`). Returns (stages, namespace named by a TASK.json or None, error). Nothing is registered."""
    from . import state
    out, namespace, files = [], None, stage_json_files(args)
    for name in files:
        try:
            data = json.loads(Path(name).expanduser().read_text())
        except (OSError, ValueError) as exc:
            return None, None, f"cannot read {name}: {exc}"
        if isinstance(data, dict) and isinstance(data.get("stages"), list):
            if isinstance(data.get("namespace"), str):
                namespace = namespace or data["namespace"]
            items = data["stages"]
        else:
            items = data if isinstance(data, list) else [data]
        if not items or not all(isinstance(x, dict) for x in items):
            return None, None, "--stage-json must hold one stage object, a list of them, or a TASK.json"
        for item in items:
            draft = dict(item)
            draft.setdefault("id", args.stage if len(files) == 1 and len(items) == 1 and args.stage else
                             "draft" if len(files) == 1 and len(items) == 1 else Path(name).stem)
            draft.setdefault("state", "pending")
            if getattr(args, "manifest", None) and len(files) == 1 and len(items) == 1:
                draft["manifest"] = args.manifest
            if not draft.get("manifest"):
                return None, None, f"the draft stage {draft['id']} needs a manifest path (in the JSON or --manifest)"
            if getattr(args, "manifest", None) and len(files) == 1 and len(items) == 1:
                draft["manifest"] = str(Path(draft["manifest"]).expanduser())          # typed on the command line: relative to here
            else:
                from .task import registry
                draft["manifest"] = registry.resolve_manifest_path(draft["manifest"], name)    # beside the JSON file, like `task add`
            if not Path(draft["manifest"]).is_file():
                return None, None, f"{MANIFEST_NOT_FOUND}: {draft['manifest']}"
            out.append(draft)
    ids = [x["id"] for x in out]
    if len(set(ids)) != len(ids):
        return None, None, "the draft stages need distinct ids (found " + ", ".join(sorted({i for i in ids if ids.count(i) > 1})) + " twice)"
    return out, namespace or state.NS, None


def draft_stage(args, task):
    """The stage a preview runs on: the registered one, or a draft read from --stage-json (nothing is registered)."""
    if stage_json_files(args):
        drafts, _, err = draft_stages(args)
        return (drafts[0] if drafts else None), err
    if not args.stage:
        return None, "give a stage id or --stage-json FILE"
    stage = next((x for x in (task or {}).get("stages", []) if x["id"] == args.stage), None)
    if not stage or not stage.get("manifest"):
        return None, f"No manifest for stage {args.stage}"
    return stage, None


OVERLAY_SIZING_KEYS = ("work_unit", "items_per_pod")          # the draft's sizing keys that overlay a registered stage
OVERLAY_IDENTITY_KEYS = ("canary", "record", "input_tier", "process_count")   # the registered stage's value stands; a draft that differs is refused
INPUT_KEYS = ("input_bytes", "input_gb")


def overlay_draft(registered, draft):
    """A draft whose id matches a registered stage is that stage with the draft's sizing fields laid over it: the registered state, record,
    attempts and every other field stay, and only `input_bytes` / `input_gb` and `sizing.work_unit` / `sizing.items_per_pod` come from the
    draft; the manifest is the registered stage's (the monitor's pinned copy) unless the draft's manifest parses to the same content, so a draft
    that points at an unpinned repo manifest is still judged on what the monitor will submit. Returns (stage, error): a draft that names a
    different canary, record, input tier or process count than the registered stage is an error (the registered values would silently win).
    `merged["manifest_kept"]` is set to the draft's manifest path when the registered one was kept over a different draft manifest."""
    import copy
    merged = copy.deepcopy(registered)
    if draft.get("manifest") and draft["manifest"] != merged.get("manifest"):
        try:
            same = manifest_cached(draft["manifest"]) == manifest_cached(merged["manifest"])
        except (OSError, ValueError, KeyError, TypeError):
            same = True                      # the registered manifest cannot be read: the draft's is all there is
        if same:
            merged["manifest"] = draft["manifest"]
        else:
            merged["manifest_kept"] = draft["manifest"]
    if any(k in draft for k in INPUT_KEYS):
        for key in INPUT_KEYS:
            merged.pop(key, None)
            if key in draft:
                merged[key] = draft[key]
    if isinstance(draft.get("sizing"), dict) and isinstance(merged.get("sizing"), dict):
        differs = [k for k in OVERLAY_IDENTITY_KEYS if k in draft["sizing"] and draft["sizing"][k] != merged["sizing"].get(k)]
        if differs:
            return None, (f"draft stage {draft['id']} has the id of a registered stage but a different sizing.{differs[0]} "
                          f"({draft['sizing'][differs[0]]!r}, registered {merged['sizing'].get(differs[0])!r}); a draft with a registered id overlays "
                          "only input_bytes / input_gb and sizing.work_unit / sizing.items_per_pod, so use another id to preview other sizing")
        merged["sizing"].update({k: draft["sizing"][k] for k in OVERLAY_SIZING_KEYS if k in draft["sizing"]})
    return merged, None


def overlay_drafts(task, drafts):
    """(drafts as the preview sees them, error): a draft with a registered stage's id becomes that stage with the draft's sizing fields."""
    registered = {x["id"]: x for x in (task or {}).get("stages", [])}
    out = []
    for draft in drafts:
        if draft["id"] in registered:
            merged, err = overlay_draft(registered[draft["id"]], draft)
            if err:
                return None, err
            out.append(merged)
        else:
            out.append(draft)
    return out, None


def with_drafts(task, drafts):
    """A copy of the task in which the drafts stand in for any registered stage of the same id (a draft joins its record group)."""
    import copy
    view = copy.copy(task)
    ids = {x["id"] for x in drafts}
    view["stages"] = [x for x in task["stages"] if x["id"] not in ids] + list(drafts)
    return view


def with_draft(task, draft):
    return with_drafts(task, [draft])


def preview_target(args):
    """(task view, stages to judge, error) for a preview. A registered task is judged as it stands (with the drafts standing in for
    their stage ids); a NAME that is not registered yet is previewed as a new task with only the drafts and the account's state."""
    from . import state
    task = state.task_load(args.name)
    if not stage_json_files(args):
        if not task:
            return None, None, f"Unknown task {args.name}"
        stage, err = draft_stage(args, task)
        return (task, [stage], None) if not err else (None, None, err)
    drafts, namespace, err = draft_stages(args)
    if err:
        return None, None, err
    if not task:
        task = {"name": args.name, "namespace": namespace, "status": "running", "created": state.now(), "stages": []}
    drafts, err = overlay_drafts(task, drafts)
    if err:
        return None, None, err
    kept = [x["id"] for x in drafts if x.pop("manifest_kept", None)]
    if kept:                                                  # stderr: `sizing-identity` prints JSON on stdout
        print(f"note: kept the registered (pinned) manifest of {len(kept)} stage(s) whose --stage-json draft names another manifest "
              f"({', '.join(kept[:5])}{'...' if len(kept) > 5 else ''}); the draft supplies only input_bytes / input_gb and sizing.work_unit / "
              "sizing.items_per_pod", file=sys.stderr)
    view = with_drafts(task, drafts)
    judged = [x for x in drafts if x["id"] == args.stage] if args.stage else drafts
    if not judged:
        return None, None, f"no draft stage {args.stage} in --stage-json"
    return view, judged, None


def cmd_sizing_record(args):
    """Write the sizing record for a production stage from its canary's markers (automatic when the canary finishes;
    this re-runs it by hand)."""
    from . import state
    task = state.task_load(args.name)
    stage = next((x for x in (task or {}).get("stages", []) if x["id"] == args.stage), None)
    if not stage or not stage.get("sizing"):
        print(f"Stage {args.stage} has no sizing block")
        return 1
    _, canary = resolve_canary(task, stage["sizing"])
    partial = bool(canary and canary.get("state") != "done" and canary.get("partial_canary"))   # failed indexes, survivors measured
    if not canary or (canary["state"] != "done" and not partial):
        print("HELD: the measuring Job has not finished")
        return 1
    markers = [read_s3_json(uri) for uri in canary.get("done_s3", [])]
    try:
        record = build_sizing_record(task, stage, stage_doc(stage) or registry_doc(stage), markers)
    except SizingHold as exc:
        print(f"HELD: {exc}")
        return 1
    if args.dry_run:
        print(json.dumps(record, indent=1))
        return 0
    if record.get("partial") or partial:
        print(f"HELD: {partial_reason(record) or 'the canary ended with failed indexes'}; nothing written (use --dry-run to see the survivors)")
        return 1
    ok, why = write_sizing_record(stage["sizing"]["record"], record)
    print("wrote " + stage["sizing"]["record"] if ok else "FAILED: " + why)
    return 0 if ok else 1


def registry_doc(stage):
    """A private copy of the stage's parsed manifest: callers (prepare_submission) edit it."""
    import copy
    doc = manifest_cached(stage["manifest"])
    return doc if PREVIEW is None else copy.deepcopy(doc)


def cmd_sizing_identity(args):
    with preview_cache():
        return sizing_identity_preview(args)


def sizing_identity_preview(args):
    view, stages, err = preview_target(args)
    if err:
        print(err)
        return preview_exit(err)
    found, code = {}, 0
    for stage in stages:
        if stage.get("sizing_canary") and not stage.get("sizing"):
            found[stage["id"]], code = NO_SIZING_BLOCK, 1
            continue
        try:
            found[stage["id"]] = sizing_identity(view, stage, registry_doc(stage))
        except (OSError, ValueError) as exc:
            found[stage["id"]] = str(exc) if str(exc) == NO_SIZING_BLOCK else f"HELD: {exc}"
            code = 1
    if len(stages) == 1:
        only = found[stages[0]["id"]]
        print(only if isinstance(only, str) else json.dumps(only, indent=1))
    else:
        print(json.dumps(found, indent=1))
    return code


BYTES_TOLERANCE = 0.05     # the canary may cover 5% fewer bytes than the heaviest production pod (pods are packed by bytes, not exactly)


def check_batch_bytes(task, stage, name, samples):
    """The batch-size rule for `sizing.work_unit: "bytes"` (pods packed by bytes, so the item count says nothing about the work): the
    heaviest production pod of the record's group (declared `input_bytes` / `input_gb` per stage) must not exceed, beyond BYTES_TOLERANCE,
    the most bytes any measuring pod covered. The canary's bytes come from its stage declaration (a number for every pod, or a list with one
    entry per index), else from the record's rows (`input_bytes`). One side missing is a hold that names it."""
    group = group_stages(task, stage)
    lacking = [x.get("id") or "?" for x in group if declared_input_bytes(x) is None]
    if lacking:
        raise SizingHold(f"{name}: sizing.work_unit is bytes but production stage(s) {', '.join(lacking)} declare no input_bytes / input_gb "
                         "(the bytes each production pod reads); declare it on every stage of the record")
    production = max(declared_input_bytes(x) for x in group)
    _, canary = resolve_canary(task, stage.get("sizing"))
    pods = declared_input_pods(canary) if canary else None
    if pods and len(pods) > 1 and canary.get("manifest"):
        try:
            count = pod_count(registry_doc(canary))
        except (OSError, ValueError, KeyError, TypeError):
            count = len(pods)
        if count != len(pods):
            raise SizingHold(f"{name}: canary stage {canary['id']} declares input_bytes for {len(pods)} pods but runs {count}; "
                             "declare one number or one entry per index")
    from_record = [x["input_bytes"] for x in samples if positive_number(x.get("input_bytes"))]
    measured = max(pods) if pods else max(from_record) if from_record else None
    if measured is None:
        raise SizingHold(f"{name}: sizing.work_unit is bytes but the canary stage {(canary or {}).get('id') or (stage.get('sizing') or {}).get('canary')} "
                         "declares no input_bytes / input_gb and the sizing record carries no input_bytes; declare the bytes each measuring pod "
                         "reads on the canary stage (one number, or a list with one entry per index)")
    if measured < production * (1 - BYTES_TOLERANCE):
        raise SizingHold(f"{name}: canary batch smaller than production in bytes ({measured / 1e9:.1f} GB at most per measuring pod, "
                         f"{production / 1e9:.1f} GB per production pod, tolerance {BYTES_TOLERANCE:.0%}); run a canary pod that reads "
                         "as many bytes as a production pod")


def apply_sizing_record(task, stage, doc, record, fleet_size, extra_pods=0):
    """Size each measured workload container, keeping explicitly provisioned init scratch."""
    import hashlib
    from . import cluster, config
    pod = doc["spec"]["template"]["spec"]
    count = max(doc["spec"].get("completions", 1), doc["spec"].get("parallelism", 1)) + extra_pods     # the whole shared-record group
    digest = hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()
    why_partial = partial_reason(record)
    if why_partial:
        raise SizingHold(why_partial)
    held = (task.get("sizing_oom_holds") or {}).get(digest)
    if held and stage.get("state", "pending") == "pending" and not stage.get("submitted"):
        raise SizingHold("this record is held after OOMs on %d of its stages (%s); it needs re-measuring (a new record), or the coordinator "
                         "releases it with `nrp-monitor task resume NAME --release-record-hold`" % (held.get("events", 0), held.get("summary", "")))
    if stage.get("sizing_stale") == digest and stage.get("sizing_oom_pending") != digest:
        raise SizingHold("the record is stale (fleet measurements or an OOM); run a fresh measuring Job")
    floor = max(.4, config.util_policy().get("lab_floor") or 0)
    for container in pod["containers"] + pod.get("initContainers", []):
        res = container.setdefault("resources", {})
        amounts = [mem_bytes(res.get(k, {}).get("ephemeral-storage")) for k in ("requests", "limits")]
        if (not all(positive_number(value) for value in amounts) or amounts[0] > amounts[1]
                or amounts[1] > amounts[0] * 1.2):
            raise SizingHold(f"{container['name']}: ephemeral-storage request/limit are required within 20%")
        if fleet_size + count - 1 >= EQUAL_RESOURCES_AT:
            res["requests"]["ephemeral-storage"] = res["limits"]["ephemeral-storage"]
    measurements = record.get("samples")
    if not isinstance(measurements, list) or any(not isinstance(s, dict) for s in measurements):
        raise SizingHold("sizing record has no measurements")
    inputs = {s.get("input") for s in measurements if isinstance(s.get("input"), str) and s["input"]}
    if len(inputs) != 3:
        raise SizingHold("record must cover three inputs (two heaviest, one typical)")
    sizes, means, ramp, verdicts, facts, cpus = {}, {}, RAMP_MIN_S, {}, {}, {}
    explicit = explicit_resize(task, stage, doc)
    for container in pod["containers"]:
        samples = [s for s in measurements if s.get("container") == container["name"]]
        if (len(samples) != len(inputs) or {s.get("input") for s in samples} != inputs
                or sum(s.get("input_role") == "heavy" for s in samples) != 2
                or sum(s.get("input_role") == "typical" for s in samples) != 1):
            raise SizingHold(f"{container['name']}: measurements must cover two heavy inputs and one typical input")
        gpu = bool(cluster.pod_gpu_request({"spec": {"containers": [container]}}))
        for sample in samples:
            # The post-ramp mean is only an input to the utilization verdict; a run too short to have one leaves it None and
            # only a pod inside NRP's exemption can go on without it (checked below, on the whole sized pod).
            problem = sample_problem(sample)
            if problem:
                raise SizingHold(f"{container['name']}: successful cgroup v2 measurements are required: {problem}")
            phase_verdict(sample, gpu)
        short = [x for x in samples if x.get("short_run")]
        if short:
            unit = (stage.get("sizing") or {}).get("work_unit", "items")
            if unit == "bytes":
                check_batch_bytes(task, stage, container["name"], samples)
            elif unit != "items":
                raise SizingHold(f"{container['name']}: sizing.work_unit must be \"items\" or \"bytes\", not {unit!r}")
            else:
                batch = (stage.get("sizing") or {}).get("items_per_pod")
                measured = [x.get("items") for x in short]
                if not positive_number(batch):
                    raise SizingHold(f"{container['name']}: the canary batch finished before warm-up plus a ten-minute window "
                                     "(short_run); declare sizing.items_per_pod, the items per production pod")
                if not all(positive_number(x) for x in measured):
                    raise SizingHold(f"{container['name']}: a short run must report its item count (progress json items)")
                if batch > min(measured):
                    raise SizingHold(f"{container['name']}: canary batch shorter than production ({min(measured):g} items per pod "
                                     f"measured, {batch:g} per production pod); run a canary batch the size of a production pod")
        reached = [s["time_to_band_seconds"] for s in samples if positive_number(s.get("time_to_band_seconds"))]
        slow_band = (f"{container['name']}: it takes {max(reached):.0f} s to reach NRP's band, over the "
                     f"{RAMP_MAX_S // 60}-minute ramp window; prestage, stream or redesign before fan-out") if reached and max(reached) > RAMP_MAX_S else ""
        ramp = max(ramp, ramp_window(max(reached) if len(reached) == len(samples) else None))
        means_seen = [s["lowest_10m_anon_shmem_bytes"] for s in samples]
        lowest = None if any(x is None for x in means_seen) else min(means_seen)
        peak = max(s["peak_anon_shmem_bytes"] for s in samples)
        high_cpu = max(s["mean_cpu_cores"] for s in samples)
        om, om_text = oom_floor_detail(task, stage, container["name"], record["identity"], samples, len(pod["containers"]) == 1)
        peak_cpu = max((s["peak_cpu_cores"] for s in samples if positive_number(s.get("peak_cpu_cores"))), default=None)
        manifest_cpu = tuple((container["resources"].get(k) or {}).get("cpu") for k in ("requests", "limits"))
        resources, verdict = measured_resources(peak, lowest, high_cpu, fleet_size + count - 1, om, peak_cpu, manifest_cpu)
        record_resources = resources
        mine = explicit.get(container["name"])
        if mine:
            # The coordinator's explicit resize stands over the record and the OOM floor; only the numbers below it are checked.
            limit_b = mem_bytes(mine["limits"]["memory"]) or 0
            if om and limit_b < om:
                raise SizingHold("%s: the explicit resize (memory limit %s) is below the OOM floor: %s; resize to at least %s"
                                 % (container["name"], mem_shown(limit_b), om_text, mem_shown(om)))
            resources = {kind: {k: mine[kind][k] for k in ("cpu", "memory")} for kind in ("requests", "limits")}
            verdict = "unmeasured" if lowest is None else utilization_verdict(lowest, mem_bytes(resources["requests"]["memory"]))
        if not mine:
            cpus[container["name"]] = cpu_sizing(high_cpu, peak_cpu, manifest_cpu, fleet_size + count - 1,
                                                 min(s["mean_cpu_cores"] for s in samples))
        # The lab floor judges CPU only on the coordinator's own numbers; a request from cpu_sizing is judged by NRP's band cap.
        if verdict == "pass" and (lowest < floor * mem_bytes(resources["requests"]["memory"])
                                  or (mine and min(s["mean_cpu_cores"] for s in samples) < floor * cpu_quantity(resources["requests"]["cpu"]))):
            verdict = "lab-infeasible"
        facts[container["name"]] = verdict_numbers(stage, resources, record_resources, om_text, peak, lowest, bool(mine), floor,
                                                   min(s["mean_cpu_cores"] for s in samples))
        verdicts[container["name"]] = (verdict, slow_band)
        sized = {kind: dict(values) for kind, values in resources.items()}
        container["resources"].setdefault("requests", {}).update(sized["requests"])
        container["resources"].setdefault("limits", {}).update(sized["limits"])
        sizes[container["name"]] = resources
        means[container["name"]] = lowest
    # The utilization rules (NRP's 20% band and the lab 40% floor) do not apply to a pod NRP exempts (D6): no more than 1 CPU and
    # 2,000,000,000 bytes of requests, init containers included, no GPU. Judged on the sized pod, so a stage whose right size
    # falls inside the exemption is sized there instead of sent to redesign. Anything else still refuses before fan-out.
    exempt = pod_exempt(pod)
    for name, (verdict, slow_band) in verdicts.items():
        if exempt:
            continue
        if verdict != "pass":
            raise SizingHold(f"{name}: " + (("a full post-ramp ten-minute window is required, but "
                                             + (no_window_reason([x for x in measurements if x.get("container") == name])
                                                or "the run was too short to have one")
                                             + "; or the pod must fit NRP's exemption (1 CPU, 2,000,000,000 bytes)")
                                            if verdict == "unmeasured" else f"{verdict}; redesign before fan-out ({facts[name]})"))
        if slow_band:
            raise SizingHold(slow_band)
        if cpus.get(name, {}).get("needs_coordinator"):
            raise SizingHold(f"{name}: needs the coordinator: {cpu_text(cpus[name])}")
    applied = {"record": digest, "identity": record["identity"], "resources": sizes, "means": means,
               "verdict": "exempt" if exempt and any(v != "pass" for v, _ in verdicts.values()) else "pass", "ramp_seconds": ramp,
               "exempt": exempt, "cpu": cpus}
    if explicit:
        applied["explicit_resize"] = explicit_marker(stage)["ts"]
    return applied


def verdict_numbers(stage, resources, record_resources, om_text, peak, lowest, explicit, lab_floor, mean_cpu):
    """The numbers behind an infeasible verdict, for sizing-gate, `task show` and the digest: the sized request and limit, the floor and
    where it comes from (record peak, OOM limit and its source, recorded size), the mean used, and the bands it was judged against."""
    request_b, limit_b = (mem_bytes(resources[k]["memory"]) or 0 for k in ("requests", "limits"))
    rule_request, rule_limit = memory_sizing(peak)
    recorded = ((stage.get("sizing_applied") or {}).get("resources") or {})
    recorded = next(iter(recorded.values()), None) if len(recorded) == 1 else None
    parts = ["sized memory request %s / limit %s%s" % (mem_shown(request_b), mem_shown(limit_b), " (the coordinator's explicit resize)" if explicit else "")]
    floors = ["record peak %s -> rule limit %s" % (mem_shown(peak), mem_shown(rule_limit * MIB))]
    floors.append(om_text or "no OOM floor")
    if recorded:
        floors.append("recorded size %s / %s" % tuple(mem_shown(mem_bytes(recorded[k]["memory"]) or 0) for k in ("requests", "limits")))
    parts.append("floor from " + "; ".join(floors))
    parts.append("post-ramp mean %s = %.0f%% of the request (NRP needs 20%%, the lab floor is %.0f%%); mean CPU %.2f cores" % (
        mem_shown(lowest), 100 * lowest / request_b, 100 * lab_floor, mean_cpu) if lowest and request_b else "no post-ramp mean")
    return "; ".join(parts)


def explicit_marker(stage):
    """The coordinator's resize on this stage: {"ts", "resources"} from `task resize`. A resize made before this was recorded left no marker;
    it is read from the state it left: a stage the coordinator sized (`coordinator_sized`) and reset to pending, its replacement named, not
    submitted since."""
    mark = stage.get("explicit_resize")
    if mark:
        return mark
    if (stage.get("coordinator_sized") and stage.get("sizing_replacement") and stage.get("state") == "pending" and not stage.get("submitted")):
        return {"ts": stage["coordinator_sized"], "resources": None}
    return None


def explicit_resize(task, stage, doc):
    """{container: resources as written in the manifest} when the stage carries an explicit coordinator `task resize` made AFTER its latest
    OOM and not edited since: it stands over the sizing record and the OOM floor (which are checked, not applied). Empty otherwise. A
    resize made before the latest OOM, or on a stage without an OOM, is overridden by the record as before."""
    from . import stage_jobs as _m_stage_jobs
    mark = explicit_marker(stage)
    ooms = stage_oom_records(task, stage)
    if not mark or not ooms or mark["ts"] < max(r.get("ts", 0) for r in ooms):
        return {}
    cs = doc["spec"]["template"]["spec"]["containers"]
    if mark.get("resources") is not None and _m_stage_jobs.resource_values(doc) != mark["resources"]:
        return {}                                                # the manifest was edited after the resize: not the coordinator's resize any more
    out = {}
    for c in cs:
        res = c.get("resources") or {}
        try:
            if all(mem_bytes(str((res.get(k) or {}).get("memory", ""))) and cpu_quantity((res.get(k) or {}).get("cpu", "")) > 0 for k in ("requests", "limits")):
                out[c["name"]] = res
        except (ValueError, TypeError):
            return {}
    return out if len(out) == len(cs) else {}


def sample_problem(sample):
    """Why one NRP_SIZING row cannot be used, naming the actual cause ("" when it can)."""
    if sample.get("version") != 1:
        return f"the row has version {sample.get('version')!r}, not 1"
    if sample.get("exit_code") != 0:
        return f"the measured run exited with {sample.get('exit_code')!r}, not 0 (input {sample.get('input')})"
    for key, text in (("peak_anon_shmem_bytes", "no cgroup v2 memory peak (anon + shmem) was read"),
                      ("mean_cpu_cores", "no mean CPU was read")):
        if not positive_number(sample.get(key)):
            return f"{text} (input {sample.get('input')})"
    low = sample.get("lowest_10m_anon_shmem_bytes")
    if low is not None and not positive_number(low):
        return f"the post-ramp mean is not a positive number (input {sample.get('input')})"
    if (low or 0) > sample["peak_anon_shmem_bytes"]:
        return f"the post-ramp mean exceeds the peak (input {sample.get('input')})"
    return ""


def no_window_reason(samples):
    """Why the rows have no post-ramp mean, with the numbers: the run ended inside the ramp, or too little of it followed the band."""
    for sample in samples:
        if sample.get("lowest_10m_anon_shmem_bytes") is not None:
            continue
        runtime, ramp, band = sample.get("runtime_seconds"), sample.get("configured_ramp_seconds", sample.get("ramp_seconds")), sample.get("time_to_band_seconds")
        if not positive_number(runtime) or not positive_number(ramp):
            continue
        where = (f"run ended inside the ramp ({runtime:.0f} s < {ramp:.0f} s)" if runtime < ramp
                 else f"only {max(0, runtime - ramp):.0f} s of the {runtime:.0f} s run came after the {ramp:.0f} s ramp")
        if not positive_number(band):
            return (f"{where} and the pod never reached NRP's band, so no shorter ramp could be used; "
                    "batch more items per pod or lower --ramp-seconds")
        return (f"{where} and only {max(0, runtime - band):.0f} s remained after time_to_band ({band:.0f} s; at least {MIN_SHORT_RUN_S} s "
                "are needed); batch more items per pod or lower --ramp-seconds")
    return ""


def pod_exempt(pod):
    """Thresholds use aggregate app requests and each init container's maximum."""
    from . import cluster
    if cluster.pod_gpu_request({"spec": pod}):
        return False
    def totals(containers):
        return (sum(cpu_quantity(c["resources"]["requests"]["cpu"]) for c in containers),
                sum(mem_bytes(c["resources"]["requests"]["memory"]) for c in containers))
    try:
        amounts = [totals(pod["containers"])] + [totals([c]) for c in pod.get("initContainers", [])]
        return all(cpu <= 1 and mem <= 2_000_000_000 for cpu, mem in amounts)
    except (TypeError, ValueError, KeyError):
        return False


def account_ledger(namespace, fresh=False):
    from . import cluster, state
    import subprocess
    def retrieve():
        try:
            snap = json.loads(subprocess.run(["nrp-util-check", "-n", namespace, "--sizing-ledger"], check=True,
                                             capture_output=True, text=True, timeout=90).stdout)
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
        # Only Running pods younger than their stage's ramp window are "starting" (NRP's rules ignore Pending pods).
        windows = {}
        for name in state.task_names():
            task = state.task_load(name)
            if task and task.get("namespace") == namespace:
                windows.update({x["job"]: stage_ramp(x) for x in task.get("stages", []) if x.get("job") and x.get("sizing_applied")})
        if "ramping" in snap:
            snap["starting"] = sum(1 for p in snap["ramping"] if p["age"] < windows.get(p.get("job"), RAMP_MAX_S))
        return snap
    if not state.USER_ANN:
        return None
    if not fresh:
        return cluster._cached(("sizing-ledger", namespace), retrieve)
    if cluster.SNAPSHOT is None:                                                       # outside a pass: always a new read
        return retrieve()
    # A fresh read is ~3 s and a held stage asks again for every stage behind it. Inside a pass, reuse a read of at most
    # LEDGER_REUSE_S that no create/delete/apply in this namespace has outdated (cluster.kubectl drops the key on any such call).
    key = ("sizing-ledger-fresh", namespace)
    hit = cluster.SNAPSHOT.get(key)
    if hit and time.monotonic() - hit[0] < LEDGER_REUSE_S:
        return hit[1]
    snap = retrieve()
    cluster.SNAPSHOT[key] = (time.monotonic(), snap)
    return snap


LEDGER_REUSE_S = 30


def ledger_hold(ledger, fanout, exempt, max_jobs, ramped=None):
    """Why a submit must wait for the account, or "". `ramped` (default: fanout) applies the three-pods-ramping cap."""
    if ramped is None:
        ramped = fanout
    if ledger is None:
        return "account sizing data is unavailable" if fanout else ""
    if ledger["jobs"] >= max_jobs:
        return f"account already has {max_jobs} unfinished Jobs"
    if len(ledger["nrp"]) >= 2:
        names = [o.get("pod", "?") if isinstance(o, dict) else str(o) for o in ledger["nrp"]]
        shown = ", ".join(names[:5]) + (" (+%d more)" % (len(names) - 5) if len(names) > 5 else "")
        return "account has at least two NRP band offenders: " + shown
    if ramped and ledger["starting"] >= RAMP_SLOTS and not exempt:
        return "account already has three non-exempt pods starting"
    if fanout and ledger["missing"]:
        return "account sizing or ownership data is missing"
    if fanout and len(ledger["lab"]) > max(.1 * ledger["running"], 5):
        return "account exceeds the lab-only offender cap"
    return ""


FIRST_WAVE = 10
RAMP_SLOTS = 3
WAVE_STEP_S = 60
WAVE_TIMEOUT_S = 1800
NRP_CAP = 2
RAMP_MIN_S = 300
RAMP_MAX_S = 900
GRANDFATHER_UNTIL = "2026-12-17"


def ramp_window(time_to_band):
    """Per-stage ramp window: the measured time to NRP's band, between 5 and 15 minutes; 15 without a measurement."""
    if not positive_number(time_to_band):
        return RAMP_MAX_S
    return int(min(RAMP_MAX_S, max(RAMP_MIN_S, math.ceil(time_to_band))))


def stage_ramp(stage, default=RAMP_MAX_S):
    value = (stage.get("sizing_applied") or {}).get("ramp_seconds")
    return value if positive_number(value) else default


def grandfather_until():
    """Epoch of the end of the exemption (config.json `sizing_grandfather_until`, YYYY-MM-DD, default 2026-12-17).
    An unreadable value means the exemption is over."""
    import calendar
    import time
    from . import state
    text = str(state.OWNER.get("sizing_grandfather_until") or GRANDFATHER_UNTIL)
    try:
        return calendar.timegm(time.strptime(text, "%Y-%m-%d"))
    except ValueError:
        return 0


def gate_applies(task):
    """The record gate covers tasks registered at or after `sizing_gate_since` (epoch seconds, config.json; unset = all),
    and every task once the grandfather date has passed. Work registered before the rollout keeps running under the ledger
    caps only until then; running Jobs are never touched, only new submits need a record."""
    from . import state
    since = config_gate_since()
    if since is None or state.now() >= grandfather_until():
        return True
    return (task.get("created") or 0) >= since


def grandfathered_tasks():
    """Names of live tasks that still submit without a record only because of the exemption."""
    from . import state
    if state.now() >= grandfather_until() or config_gate_since() is None:
        return []
    out = []
    for name in state.task_names():
        task = state.task_load(name)
        if task and task.get("status") not in ("done", "cancelled") and not gate_applies(task) \
                and any(x.get("state") != "done" for x in task.get("stages", [])):
            out.append(name)
    return out


def config_gate_since():
    from . import state
    value = state.OWNER.get("sizing_gate_since")
    return value if positive_number(value) else None


def first_wave(requested, exempt, starting):
    """Pods in the first Job spec: at most ten, and at most three non-exempt pods ramping at once account-wide."""
    return max(1, min(requested, FIRST_WAVE, FIRST_WAVE if exempt else RAMP_SLOTS - starting))


def next_wave(wave, ledger, exempt, now):
    """The parallelism to patch in now, or None. Waves are staggered, and wait for a clean account (a first-wave fan-out
    must be past its ramp window and measured before the rest opens). A wave that has waited WAVE_TIMEOUT_S opens anyway
    while the account's NRP offenders are under the cap; missing account data always blocks."""
    if ledger is None or ledger["missing"] or len(ledger["nrp"]) >= NRP_CAP:
        return None
    waited = now - wave.get("stepped", 0)
    if waited < WAVE_STEP_S:
        return None
    current, requested = wave["current"], wave["requested"]
    if current >= requested:
        return None
    timed_out = waited >= WAVE_TIMEOUT_S
    slots = FIRST_WAVE if exempt else RAMP_SLOTS - ledger["starting"]
    if slots <= 0:
        if not timed_out:
            return None
        slots = RAMP_SLOTS
    if current >= FIRST_WAVE and not wave.get("rest") and not timed_out:
        # the first wave must be past ramp-up and measured, with a clean account, before the rest opens
        if (ledger["starting"] or ledger["nrp"] or len(ledger["lab"]) > max(.1 * ledger["running"], 5)
                or waited < wave.get("ramp", RAMP_MAX_S)):
            return None
    cap = requested if current >= FIRST_WAVE else min(requested, FIRST_WAVE)
    return min(cap, current + slots)


def group_hold(task, stage, doc, ledger, exempt, window, now):
    """Stages that share a sizing record are one fan-out: their Jobs open in waves together. At most three non-exempt pods
    (ten exempt) may still be inside their ramp window across the group, and once the first ten pods are out the rest wait for a
    clean, measured account. Returns the reason to wait, or ""."""
    group = group_stages(task, stage)
    siblings = [x for x in group if x["id"] != stage["id"]]
    if not siblings:
        return ""
    def pods(x):
        d = stage_doc(x)
        return pod_count(d) if d else 1
    sent = [x for x in siblings if x.get("submitted")]
    opening = sum(pods(x) for x in sent if x.get("state") == "running" and now - x["submitted"] < window)
    if opening >= (FIRST_WAVE if exempt else RAMP_SLOTS):
        return (f"{opening} pods of the shared record are still inside their ramp window "
                f"(at most {FIRST_WAVE if exempt else RAMP_SLOTS} at a time)")
    if sum(pods(x) for x in sent) >= FIRST_WAVE and ledger is not None and (
            ledger["starting"] or ledger["nrp"] or len(ledger["lab"]) > max(.1 * ledger["running"], 5)):
        return "the first wave of the shared record has not been measured clean on the account yet"
    return ""


def prepare_submission(task, stage, doc, ledger, now=None):
    """Check the record, then compute the pod and account restrictions before apply.
    Returns {"sizing": applied record decision or None, "wave": wave state or None}.
    Tasks registered before `sizing_gate_since` keep their fan-outs as registered (no record, no waves); the account
    caps (offenders, Jobs, lab cap, missing data) still apply to them. A small_gpu_stage needs no record (one GPU pod)."""
    from . import config, state
    now = now or state.now()
    gated = gate_applies(task)
    canary = bool(stage.get("sizing_canary"))
    if stage.get("small_gpu_stage"):
        small_gpu_check(task, stage, doc)
        why = ledger_hold(ledger, False, False, config.max_jobs(), ramped=False)
        if why:
            raise SizingHold(why)
        return {"sizing": None, "wave": None}
    group = group_stages(task, stage)
    fanout = is_fanout(stage, doc, task) and not canary
    pending = [x for x in group if x["id"] != stage["id"] and x.get("state") == "pending"]
    decision = None
    if fanout and gated:
        for member in group:
            mine, theirs = stage.get("sizing") or {}, member.get("sizing") or {}
            if any(mine.get(k) != theirs.get(k) for k in ("canary", "input_tier", "process_count")) or (
                    mine.get("work_unit", "items") != theirs.get("work_unit", "items")):
                raise SizingHold(f"stage {member['id']} shares this record but declares a different canary, input tier, process count or work unit")
        record = read_sizing_record(task, stage, doc)
        if ledger is None:
            raise SizingHold("account sizing data is unavailable")
        extra = sum(pod_count(d) for d in (stage_doc(x) for x in pending) if d)
        decision = apply_sizing_record(task, stage, doc, record, max(ledger["jobs"], ledger["pods"]) + 1, extra_pods=extra)
    exempt = pod_exempt(doc["spec"]["template"]["spec"])
    why = ledger_hold(ledger, fanout, exempt, config.max_jobs(), ramped=gated and (fanout or canary))
    if why:
        raise SizingHold(why)
    if fanout and ledger is not None and pending and ledger["jobs"] + 1 + len(pending) > config.max_jobs():
        raise SizingHold(f"the account has no room under {config.max_jobs()} Jobs for all {len(pending) + 1} Jobs of this shared record")
    opening = 0
    if fanout and gated and len(group) > 1:
        window = (decision or {}).get("ramp_seconds", RAMP_MAX_S)
        why = group_hold(task, stage, doc, ledger, exempt, window, now)
        if why:
            raise SizingHold(why)
        opening = sum(pod_count(d) for d in (stage_doc(x) for x in group if x["id"] != stage["id"] and x.get("state") == "running"
                      and x.get("submitted") and now - x["submitted"] < window) if d)
    wave = None
    if ledger is not None and gated and (fanout or canary):
        # Opens in a first wave; the monitor raises parallelism later (advance_waves).
        spec = doc["spec"]
        requested = spec.get("parallelism", 1)
        spec["parallelism"] = first_wave(requested, exempt, max(ledger["starting"], opening))
        if spec["parallelism"] < requested:
            wave = {"requested": requested, "current": spec["parallelism"], "stepped": 0, "exempt": exempt,
                    "ramp": (decision or {}).get("ramp_seconds", RAMP_MAX_S)}
    return {"sizing": decision, "wave": wave}


def advance_waves(args, _):
    """Each pass: open the next staggered sub-wave of a running fan-out whose first wave has been admitted.
    Prevention only; it raises parallelism and never deletes or restarts anything."""
    import time
    from . import cluster, state
    if args.dry_run:
        return
    ledgers = {}
    for name in state.task_names():
        task = state.task_load(name)
        if not task or task.get("status") in ("done", "cancelled"):
            continue
        for stage in task["stages"]:
            wave = stage.get("wave")
            if not wave or stage.get("state") != "running" or wave["current"] >= wave["requested"]:
                continue
            ns = task["namespace"]
            if ns not in ledgers:
                ledgers[ns] = account_ledger(ns, fresh=True)
            ledger = ledgers[ns]
            now = state.now()
            nxt = next_wave(wave, ledger, wave["exempt"], now)
            if nxt is None:
                continue
            r = cluster.kubectl("-n", task["namespace"], "patch", "job", stage["job"], "--type=merge",
                                "-p", json.dumps({"spec": {"parallelism": nxt}}))
            if r.returncode:
                state.log(f"{name}/{stage['id']}: wave patch failed: {(r.stderr or r.stdout).strip()[:150]}")
                continue
            def record(cur, sid=stage["id"], nxt=nxt, now=now):
                live = state.tstage(cur, sid)
                if live.get("wave"):
                    live["wave"].update(current=nxt, stepped=now, rest=live["wave"].get("rest") or nxt > FIRST_WAVE)
                state.tev(cur, f"stage {sid}: wave opened to parallelism {nxt} of {wave['requested']}")
            state.task_txn(name, record)
            ledgers.pop(ns, None)       # starting pods in that namespace changed


RAMP_LARGE_INPUT_S = 600              # below this a stage with large inputs warns (memory_peak.py's own default)
LARGE_INPUT_BYTES = 5 * 10**9         # declared input per pod at or above this is "large": its download is a long low-memory start
MIN_SHORT_RUN_S = 60                  # memory_peak.py MIN_SHORT_RUN_SECONDS
RAMP_ARG_RE = re.compile(r"--ramp-seconds(?:=|\s+)(\d+)")


def declared_ramp(stage, doc):
    """(seconds, where) of the ramp the stage declares: its `ramp_seconds` field, else the smallest `--ramp-seconds N` in a container's
    command or args (the memory_peak.py warm-up). (None, "") when it declares none (memory_peak.py then uses its default of 600)."""
    value = stage.get("ramp_seconds")
    if type(value) in (int, float) and value >= 0:
        return value, "the stage's ramp_seconds"
    found = []
    try:
        pod = doc["spec"]["template"]["spec"]
        for container in pod.get("containers", []) + pod.get("initContainers", []):
            text = " ".join(str(x) for x in (container.get("command") or []) + (container.get("args") or []))
            found += [int(m) for m in RAMP_ARG_RE.findall(text)]
    except (KeyError, TypeError, AttributeError):
        pass
    return (min(found), "--ramp-seconds") if found else (None, "")


def declared_input_pods(stage):
    """The input bytes per pod the task file declares, as a list (`input_bytes` or `input_gb`: one number for every pod, or a list with
    one entry per pod/index; `task add` saves bytes), or None."""
    for key, scale in (("input_bytes", 1), ("input_gb", 10**9)):
        value = stage.get(key)
        items = value if isinstance(value, list) else [value]
        if items and all(type(x) in (int, float) and x > 0 for x in items):
            return [x * scale for x in items]
    return None


def declared_input_bytes(stage):
    """The heaviest input size per pod the task file declares, or None."""
    pods = declared_input_pods(stage)
    return max(pods) if pods else None


def record_time_to_band(stage, cache=None):
    """The longest measured time_to_band in the stage's sizing record, or None (no record, unreadable, or never reached)."""
    from . import s3
    uri = (stage.get("sizing") or {}).get("record")
    if not s3.s3_split(uri):
        return None
    if cache is not None and uri in cache:
        record = cache[uri]
    else:
        record = s3_json_cached(uri)
        if cache is not None:
            cache[uri] = record
    samples = record.get("samples") if isinstance(record, dict) else None
    reached = [x["time_to_band_seconds"] for x in samples or [] if isinstance(x, dict) and positive_number(x.get("time_to_band_seconds"))]
    return max(reached) if reached else None


def ramp_warnings(stage, doc=None, cache=None):
    """Warnings (never a refusal) when the stage's ramp is too short for its low-memory start phase: its declared ramp is below the record's
    measured time_to_band, or there is no record and the ramp is under 600 s while the declared input is large. The window the record derives
    for the monitor stays clamped to 5-15 minutes (ramp_window); this only checks what the stage itself declares."""
    if doc is None:
        doc = stage_doc(stage) if stage.get("manifest") else None
    ramp, where = declared_ramp(stage, doc)
    if ramp is None:
        return []
    band = record_time_to_band(stage, cache)
    name = stage.get("id") or stage.get("job") or "stage"
    if band is not None:
        if ramp < band:
            return [f"stage {name}: ramp {ramp:g} s ({where}) is shorter than the record's time_to_band ({band:.0f} s), so the low-memory start "
                    f"phase falls inside the measured window and the mean reads too low; use a ramp of at least {math.ceil(band)} s"]
        return []
    size = declared_input_bytes(stage)
    if size is not None and size >= LARGE_INPUT_BYTES and ramp < RAMP_LARGE_INPUT_S:
        return [f"stage {name}: no sizing record yet, ramp {ramp:g} s ({where}) is under {RAMP_LARGE_INPUT_S} s and the declared input is large "
                f"({size / 1e9:.1f} GB per pod): its download is a long low-memory start; use a ramp of at least {RAMP_LARGE_INPUT_S} s "
                "or measure the time to band first"]
    return []


def gate_verdict(view, stage, ledger, cache=None):
    """(passed, text) for one stage: the same prepare_submission the registered stage meets at submit, then the ramp warnings."""
    ok, text = gate_core(view, stage, ledger)
    try:
        notes = ramp_warnings(stage, cache=cache)
    except Exception as exc:                      # a warning never breaks a verdict
        notes = []
        state_log(f"ramp warning check failed for {stage.get('id')}: {exc}")
    return ok, text + "".join(f"\n  WARNING: {w}" for w in notes)


def state_log(text):
    from . import state
    state.log(text)


def gate_core(view, stage, ledger):
    if stage.get("sizing_canary"):
        return True, CANARY_EXEMPT
    manifest = stage.get("manifest")
    if manifest and not Path(manifest).is_file():
        return False, f"{MANIFEST_NOT_FOUND}: {manifest}"
    try:
        result = prepare_submission(view, stage, registry_doc(stage), ledger)
    except (OSError, ValueError) as exc:
        return False, f"HELD: {exc}"
    if result["sizing"] or result["wave"]:
        return True, "PASS: " + json.dumps(result)
    return True, "PASS: no fan-out record required" + ("" if gate_applies(view) else " (task predates sizing_gate_since)")


def cmd_sizing_gate(args):
    with preview_cache():
        return sizing_gate_preview(args)


def sizing_gate_preview(args):
    view, stages, err = preview_target(args)
    if err:
        print(err)
        return preview_exit(err)
    ledger = account_ledger(view["namespace"])
    cache = {}
    verdicts = [(stage["id"],) + gate_verdict(view, stage, ledger, cache) for stage in stages]
    missing = any(text.startswith(MANIFEST_NOT_FOUND) for _, _, text in verdicts)
    if len(verdicts) == 1:
        print(verdicts[0][2])
        return 0 if verdicts[0][1] else (MANIFEST_NOT_FOUND_EXIT if missing else 1)
    for sid, ok, text in verdicts:
        print(f"{sid}: {text}")
    held = sum(not ok for _, ok, _ in verdicts)
    print(f"{len(verdicts)} stages previewed: {len(verdicts) - held} pass, {held} held")
    return (MANIFEST_NOT_FOUND_EXIT if missing else 1) if held else 0


if __name__ == "__main__":
    replay_main()
