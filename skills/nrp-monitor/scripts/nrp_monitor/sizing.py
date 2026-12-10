"""NRP monitor sizing (mechanical extraction; R3a)."""
import json
import math
import re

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
    """Peak working-set bytes of the Job's pods (one container) since `since_ts`, from NRP's Prometheus; None when unavailable."""
    window = max(300, int(_m_state.now() - since_ts) + 120)
    expr = 'max(max_over_time(container_memory_working_set_bytes{namespace="%s",pod=~"%s-.*",container="%s"}[%ds]))' % (ns, job, container, window)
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


def memory_low_evidence(t, s, flagged_pod, working_set_only=False):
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
    previous = s.get("memory_peaks_gi", {})
    peaks = {k: max(v / 2**30, previous.get(k, 0)) for k, v in peaks.items()} | {k: v for k, v in previous.items() if k not in peaks}
    for name in peaks:
        ages.setdefault(name, None)
    oom = list(s.get("oom_limits_gi", []))
    for attempt in t.get("attempts", []):
        if attempt.get("stage") == s["id"] and str(attempt.get("sig", "")).startswith("oom@"):
            b = mem_bytes(attempt["sig"].split("@", 1)[1])
            if b: oom.append(b / 2**30)
    for p in pods:
        for cs in p.get("status", {}).get("containerStatuses", []) or []:
            if any((cs.get(k, {}).get("terminated") or {}).get("reason") == "OOMKilled" for k in ("state", "lastState")):
                pc = next((c for c in p.get("spec", {}).get("containers", []) if c["name"] == cs.get("name")), {})
                b = mem_bytes(pc.get("resources", {}).get("limits", {}).get("memory", ""))
                if b: oom.append(b / 2**30)
    need = max(list(peaks.values()) + oom + [true_peak / 2**30 if true_peak and not peaks else 0])   # memory.peak counts page cache
    right = math.ceil(need * 1.5)
    spread = max(peaks.values()) / statistics.median(peaks.values()) if peaks and statistics.median(peaks.values()) else None
    missing = sorted((set(ages) | {flagged_pod}) - set(peaks))
    verdict = "missing peaks: review" if not peaks or missing else ("sized correctly" if request <= 1.2 * right else "oversized")
    finished = set(s.get("memory_completed_pods", [])) | {p["metadata"]["name"] for p in pods if p.get("status", {}).get("phase") == "Succeeded"}
    low_whole_life = sorted(k for k, v in peaks.items() if k in finished and v < .2 * request)
    if spread and spread > 3 and low_whole_life and not missing: verdict = "inputs differ in size"
    _m_state.task_txn(t["name"], lambda t: _m_state.tstage(t, s["id"]).update(memory_peaks_gi=peaks, oom_limits_gi=sorted(set(oom)), memory_since=since, memory_completed_pods=sorted(finished)))
    return dict(peaks_gi=peaks, ages_seconds=ages, request_gi=request, limit_gi=limit, oom_limits_gi=oom,
                true_peak_gi=true_peak / 2**30 if true_peak else None, need_gi=need, right_gi=right, spread=spread, suggested_verdict=verdict, ramp_up=age < threshold,
                missing_peak_pods=missing, low_whole_life=low_whole_life, measured_runtime_seconds=runtime, remaining_seconds=max(0, runtime-age) if runtime else None)



def thanos_peak_cpu(ns, job, container, since_ts):
    """Whole-life peak CPU rate for one Job container; None without samples."""
    window = max(300, int(_m_state.now() - since_ts) + 120)
    rows = _m_cluster.thanos_query('max(max_over_time(rate(container_cpu_usage_seconds_total{namespace=%s,pod=~%s,container=%s}[5m])[%ds:30s]))' % (json.dumps(ns), json.dumps(re.escape(job) + "-.*"), json.dumps(container), window))
    return float(rows[0]["value"][1]) if rows else None


def cpu_request(peak, small):
    """Utilization sizing: 1.5 times peak, rounded up to millicores, with policy floor."""
    import math
    return str(max(float(small.get("cpu", 1)), math.ceil(peak * 1500) / 1000)) if peak is not None else None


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


def measured_resources(peak_bytes, lowest_mean_bytes, mean_cores, fleet_size, oom_floor=0):
    """Derive rounded resources and the feasibility of their actual request."""
    import math
    if not all(positive_number(x) for x in (peak_bytes, lowest_mean_bytes, mean_cores)):
        raise SizingHold("program-memory peak, full post-ramp mean and mean CPU are required")
    if lowest_mean_bytes > peak_bytes:
        raise SizingHold("program-memory mean exceeds peak")
    equal = fleet_size >= EQUAL_RESOURCES_AT
    peak = math.ceil(peak_bytes)
    limit = max((peak * SIZING_MARGIN_PERCENT + 100 * MIB - 1) // (100 * MIB),
                (peak + (SIZING_MARGIN_MIB + 1) * MIB - 1) // MIB, math.ceil(oom_floor / MIB))
    request = limit if equal else (limit * 5 + 5) // 6
    cpu = max(100, math.ceil(mean_cores * 1000))
    utilization = lowest_mean_bytes / (request * MIB)
    verdict = "NRP-infeasible" if utilization < .2 else "lab-infeasible" if utilization < .4 else "pass"
    return {"requests": {"cpu": f"{cpu}m", "memory": f"{request}Mi"},
            "limits": {"cpu": f"{cpu if equal else cpu * 6 // 5}m", "memory": f"{limit}Mi"}}, verdict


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


def is_fanout(stage, doc):
    spec = doc["spec"]
    return stage.get("fanout") is True or max(spec.get("parallelism", 1), spec.get("completions", 1)) > 1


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
    if (not images or any(not re.fullmatch(r"sha256:[0-9a-f]{64}", x) for x in images.values())
            or not isinstance(tier, str) or not tier.strip() or type(count) is not int or count < 1
            or not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40,64}(?:\+[0-9a-f]{64})*", commit)
            or (has_bundle and any(len(x) != 64 for x in commit.split("+")))):
        raise SizingHold("sizing identity requires pinned images, fixed code, input tier and process count")
    return {"stage": stage["id"], "commit": commit, "images": images, "input_tier": tier, "process_count": count}


def oom_floor(task, stage, container, identity, samples, single=False):
    """Minimum limit from recorded OOMs: strictly above the limit that was killed (OOM'd limit x the Tier 0 factor).
    Unattributed historical OOMs conservatively apply to every container."""
    floor = max(stage.get("oom_limits_gi") or [0]) * 2**30
    latest = (stage.get("oom_sizing") or {}).get(container, {})
    for attempt in [*task.get("attempts", []), task.get("failure") or {}]:
        if attempt.get("stage") == stage["id"] and str(attempt.get("sig", "")).startswith("oom@"):
            floor = max(floor, mem_bytes(attempt["sig"].split("@", 1)[1]) or 0)
    floor = max(floor, latest.get("limit_bytes", 0))
    if (single and floor and latest.get("limit_bytes") == floor
            and latest.get("identity") and latest["identity"].get("stage") == identity["stage"]
            and any(latest["identity"].get(k) != identity[k] for k in ("commit", "images"))
            and all(0 < (mem_bytes(s.get("memory_limit_bytes")) or 0) < floor for s in samples)):
        return 0
    if not floor:
        return 0
    from . import state
    # The OOM'd limit itself already failed: the floor is the Tier 0 raise of it, so a re-sized retry cannot repeat the kill.
    return math.ceil(floor * state.OOM_FACTOR)


def phase_verdict(sample, gpu):
    durations = sample.get("phases_seconds") or {}
    runtime = sample.get("runtime_seconds")
    if not positive_number(runtime) or not isinstance(durations, dict):
        raise SizingHold("phase durations and runtime are required")
    if not {"download", "compute", "upload"} <= durations.keys():
        raise SizingHold("download, compute and upload durations are required (zero when absent)")
    if any(type(x) not in (int, float) or not 0 <= x <= runtime for x in durations.values()):
        raise SizingHold("invalid phase duration")
    for phase in ("download", "upload") if gpu else ("low_memory",):
        if durations.get(phase, 0) > max(300, .1 * runtime):
            raise SizingHold(f"{phase} phase is too long; prestage on CPU or shorten that phase")
    if gpu and (not positive_number(sample.get("gpu_percent")) or not 100 >= sample["gpu_percent"] >= 40):
        raise SizingHold("measured GPU utilization must meet the 40% floor")


def read_sizing_record(task, stage, doc):
    from . import config, s3
    from .task import registry
    import subprocess
    sizing = stage.get("sizing") or {}
    uri = sizing.get("record")
    canary = next((s for s in task["stages"] if s["id"] == sizing.get("canary")), None)
    if (not s3.s3_split(uri) or not canary or canary["id"] == stage["id"] or not canary.get("sizing_canary")
            or canary["state"] != "done"):
        raise SizingHold("a completed measuring Job with a sizing record is required before fan-out")
    canary_doc = registry.manifest_doc(canary["manifest"])
    cap = min(3, config.util_policy().get("smoke_max_jobs", 3))
    if not 1 <= max(canary_doc["spec"].get(k, 1) for k in ("completions", "parallelism")) <= cap:
        raise SizingHold("measuring Job exceeds smoke_max_jobs")
    identity = sizing_identity(task, stage, doc)
    if stage_images(canary_doc) != identity["images"] or stage_commit(task, canary_doc) != identity["commit"]:
        raise SizingHold("measuring Job code/image differs from production")
    record = read_s3_json(uri)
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
    return {"version": 1, "identity": sizing_identity(task, stage, doc), "samples": rows}


def cmd_sizing_record(args):
    """Write the sizing record for a production stage from its canary's markers (the only supported writer)."""
    import subprocess
    from . import state
    from .task import registry
    task = state.task_load(args.name)
    stage = next((x for x in (task or {}).get("stages", []) if x["id"] == args.stage), None)
    if not stage or not stage.get("sizing"):
        print(f"Stage {args.stage} has no sizing block")
        return 1
    canary = next((x for x in task["stages"] if x["id"] == stage["sizing"]["canary"]), None)
    if not canary or canary["state"] != "done":
        print("HELD: the measuring Job has not finished")
        return 1
    markers = [read_s3_json(uri) for uri in canary.get("done_s3", [])]
    try:
        record = build_sizing_record(task, stage, registry.manifest_doc(stage["manifest"]), markers)
    except SizingHold as exc:
        print(f"HELD: {exc}")
        return 1
    if args.dry_run:
        print(json.dumps(record, indent=1))
        return 0
    r = subprocess.run([*registry.aws_cmd(), "s3", "cp", "-", stage["sizing"]["record"]], input=json.dumps(record),
                       capture_output=True, text=True, timeout=60)
    print("wrote " + stage["sizing"]["record"] if r.returncode == 0 else "FAILED: " + r.stderr[:200])
    return r.returncode


def cmd_sizing_identity(args):
    from . import state
    from .task.registry import manifest_doc
    task = state.task_load(args.name)
    stage = next((x for x in (task or {}).get("stages", []) if x["id"] == args.stage), None)
    if not stage or not stage.get("manifest"):
        print(f"No manifest for stage {args.stage}")
        return 1
    try:
        print(json.dumps(sizing_identity(task, stage, manifest_doc(stage["manifest"])), indent=1))
    except (OSError, SizingHold) as exc:
        print(f"HELD: {exc}")
        return 1
    return 0


def apply_sizing_record(task, stage, doc, record, fleet_size):
    """Size each measured workload container, keeping explicitly provisioned init scratch."""
    import hashlib
    from . import cluster, config
    pod = doc["spec"]["template"]["spec"]
    count = max(doc["spec"].get("completions", 1), doc["spec"].get("parallelism", 1))
    digest = hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()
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
    sizes, means, ramp = {}, {}, RAMP_MIN_S
    for container in pod["containers"]:
        samples = [s for s in measurements if s.get("container") == container["name"]]
        if (len(samples) != len(inputs) or {s.get("input") for s in samples} != inputs
                or sum(s.get("input_role") == "heavy" for s in samples) != 2
                or sum(s.get("input_role") == "typical" for s in samples) != 1):
            raise SizingHold(f"{container['name']}: measurements must cover two heavy inputs and one typical input")
        gpu = bool(cluster.pod_gpu_request({"spec": {"containers": [container]}}))
        for sample in samples:
            if (sample.get("version") != 1 or sample.get("exit_code") != 0
                    or not all(positive_number(sample.get(k)) for k in
                               ("peak_anon_shmem_bytes", "lowest_10m_anon_shmem_bytes", "mean_cpu_cores"))
                    or sample["lowest_10m_anon_shmem_bytes"] > sample["peak_anon_shmem_bytes"]):
                raise SizingHold("successful cgroup v2 measurements and a full post-ramp ten-minute window are required")
            phase_verdict(sample, gpu)
        reached = [s["time_to_band_seconds"] for s in samples if positive_number(s.get("time_to_band_seconds"))]
        if reached and max(reached) > RAMP_MAX_S:
            raise SizingHold(f"{container['name']}: it takes {max(reached):.0f} s to reach NRP's band, over the "
                             f"{RAMP_MAX_S // 60}-minute ramp window; prestage, stream or redesign before fan-out")
        ramp = max(ramp, ramp_window(max(reached) if len(reached) == len(samples) else None))
        lowest = min(s["lowest_10m_anon_shmem_bytes"] for s in samples)
        peak = max(s["peak_anon_shmem_bytes"] for s in samples)
        high_cpu = max(s["mean_cpu_cores"] for s in samples)
        om = oom_floor(task, stage, container["name"], record["identity"], samples, len(pod["containers"]) == 1)
        resources, verdict = measured_resources(peak, lowest, high_cpu, fleet_size + count - 1, om)
        if verdict == "pass" and (lowest < floor * mem_bytes(resources["requests"]["memory"])
                                  or min(s["mean_cpu_cores"] for s in samples) < floor * cpu_quantity(resources["requests"]["cpu"])):
            verdict = "lab-infeasible"
        if verdict != "pass":
            raise SizingHold(f"{container['name']}: {verdict}; redesign before fan-out")
        for kind, values in resources.items():
            container["resources"][kind].update(values)
        sizes[container["name"]] = resources
        means[container["name"]] = lowest
    return {"record": digest, "identity": record["identity"], "resources": sizes, "means": means, "verdict": "pass",
            "ramp_seconds": ramp}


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
    return retrieve() if fresh else cluster._cached(("sizing-ledger", namespace), retrieve)


def ledger_hold(ledger, fanout, exempt, max_jobs, ramped=None):
    """Why a submit must wait for the account, or "". `ramped` (default: fanout) applies the three-pods-ramping cap."""
    if ramped is None:
        ramped = fanout
    if ledger is None:
        return "account sizing data is unavailable" if fanout else ""
    if ledger["jobs"] >= max_jobs:
        return f"account already has {max_jobs} unfinished Jobs"
    if len(ledger["nrp"]) >= 2:
        return "account has at least two NRP band offenders"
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


def prepare_submission(task, stage, doc, ledger):
    """Check the record, then compute the pod and account restrictions before apply.
    Returns {"sizing": applied record decision or None, "wave": wave state or None}.
    Tasks registered before `sizing_gate_since` keep their fan-outs as registered (no record, no waves); the account
    caps (offenders, Jobs, lab cap, missing data) still apply to them."""
    from . import config
    gated = gate_applies(task)
    canary = bool(stage.get("sizing_canary"))
    fanout = is_fanout(stage, doc) and not canary
    decision = None
    if fanout and gated:
        record = read_sizing_record(task, stage, doc)
        if ledger is None:
            raise SizingHold("account sizing data is unavailable")
        decision = apply_sizing_record(task, stage, doc, record, max(ledger["jobs"], ledger["pods"]) + 1)
    exempt = pod_exempt(doc["spec"]["template"]["spec"])
    why = ledger_hold(ledger, fanout, exempt, config.max_jobs(), ramped=gated and (fanout or canary))
    if why:
        raise SizingHold(why)
    wave = None
    if ledger is not None and gated and (fanout or canary):
        # Opens in a first wave; the monitor raises parallelism later (advance_waves).
        spec = doc["spec"]
        requested = spec.get("parallelism", 1)
        spec["parallelism"] = first_wave(requested, exempt, ledger["starting"])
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


def cmd_sizing_gate(args):
    from . import state
    from .task.registry import manifest_doc
    task = state.task_load(args.name)
    if not task:
        print(f"Unknown task {args.name}")
        return 1
    stage = next((s for s in task["stages"] if s["id"] == args.stage), None)
    if not stage or not stage.get("manifest"):
        print(f"No manifest for stage {args.stage}")
        return 1
    try:
        result = prepare_submission(task, stage, manifest_doc(stage["manifest"]), account_ledger(task["namespace"]))
    except (OSError, SizingHold) as exc:
        print(f"HELD: {exc}")
        return 1
    if result["sizing"] or result["wave"]:
        print("PASS: " + json.dumps(result))
    else:
        print("PASS: no fan-out record required" + ("" if gate_applies(task) else " (task predates sizing_gate_since)"))
    return 0
