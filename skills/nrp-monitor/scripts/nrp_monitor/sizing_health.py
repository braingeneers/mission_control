"""Weekly sizing observations and safeguards for replacement actions."""
import hashlib
import json
import urllib.error
import urllib.request
from collections import Counter
from html.parser import HTMLParser

from . import notify, sizing, state


def event(kind, **fields):
    path = state.STATE / "sizing-events.jsonl"
    try:
        state.STATE.mkdir(parents=True, exist_ok=True)
        with path.open("a") as stream:
            stream.write(json.dumps(dict(fields, t=state.now(), kind=kind)) + "\n")
    except (OSError, TypeError, ValueError) as exc:        # accounting must not break a submit, a stop or an observation
        state.log(f"sizing event {kind} not recorded: {exc}")


def recent(hours):
    path = state.STATE / "sizing-events.jsonl"
    if not path.exists():
        return []
    cut = state.now() - 3600 * hours
    rows = []
    for line in path.read_text().splitlines():
        try:
            row = json.loads(line)
            if row["t"] >= cut:
                rows.append(row)
        except (ValueError, KeyError, TypeError):
            continue
    return rows


def breaker_active():
    return bool(notify.read_json(state.STATE / "sizing-breaker.json", {}).get("active"))


def breaker_reason(rows, deletion_cap):
    replaced = {r["replacement"] for r in rows if r["kind"] == "restart" and r.get("replacement")}
    flagged = {r["replacement"] for r in rows if r["kind"] == "reflag" and r.get("replacement")}
    deletes = sum(r["kind"] in ("restart", "stop") for r in rows)
    if deletes > deletion_cap:
        return f"{deletes} utilization deletions in the last hour (cap {deletion_cap})"
    if replaced and len(replaced & flagged) / len(replaced) > .3:
        return f"{len(replaced & flagged)}/{len(replaced)} replacement stages re-flagged in the last hour"
    return ""


BREAKER_FILE = "sizing-breaker.json"
BREAKER_CLEAR_AFTER_S = 24 * 3600


def trigger_now():
    """The breaker's trigger condition over the last hour, ignoring events from before it was last cleared."""
    cleared = notify.read_json(state.STATE / BREAKER_FILE, {}).get("cleared", 0)
    rows = [r for r in recent(1) if r["t"] > cleared]
    return breaker_reason(rows, int(state.OWNER.get("sizing_deletions_per_hour", 10)))


def clear_breaker(why):
    path = state.STATE / BREAKER_FILE
    old = notify.read_json(path, {})
    notify.write_json(path, {"active": False, "cleared": state.now(), "why": why, "was": old.get("reason", "")})
    notify.digest("sizing-breaker", f"resize/restart circuit breaker cleared ({why}); it was: {old.get('reason', 'unknown')}")


def check_breaker():
    """Trip on a trigger condition; clear itself after 24 h without one (or by `nrp-monitor sizing-breaker clear`)."""
    path = state.STATE / BREAKER_FILE
    current = notify.read_json(path, {})
    why = trigger_now()
    if current.get("active"):
        if not why and state.now() - current.get("since", 0) >= BREAKER_CLEAR_AFTER_S:
            clear_breaker("24 h with no trigger condition")
        return
    if why:
        notify.write_json(path, dict(current, active=True, reason=why, since=state.now()))
        notify.digest("sizing-breaker", "resize/restart actions are observe-only (circuit breaker): " + why)
        notify.push("NRP sizing circuit breaker set to observe-only. " + why, "sizing-circuit-breaker")


def cmd_sizing_breaker(args):
    current = notify.read_json(state.STATE / BREAKER_FILE, {})
    if args.action == "clear":
        if not current.get("active"):
            print("circuit breaker is not active")
            return 0
        clear_breaker("cleared by the owner")
        print("circuit breaker cleared; resize/restart actions are live again")
        return 0
    if current.get("active"):
        print(f"ACTIVE since {state.iso(current['since'])}: {current.get('reason')} (clears itself after 24 h without a trigger)")
    else:
        print("not active" + (f" (last cleared {state.iso(current['cleared'])}: {current.get('why')})" if current.get("cleared") else ""))
    return 0


def grandfather_lines():
    """The digest says how many live tasks still submit fan-outs without a record only because of the exemption."""
    if sizing.config_gate_since() is None:
        return []
    names = sizing.grandfathered_tasks()
    until = state.OWNER.get("sizing_grandfather_until") or sizing.GRANDFATHER_UNTIL
    if not names:
        return ["", f"## Sizing gate", f"- No live task is grandfathered (exemption ends {until})."]
    return ["", "## Sizing gate",
            f"- {len(names)} live task(s) are grandfathered: their fan-out submits need no sizing record until {until}, then they do "
            f"(running Jobs are never touched): " + ", ".join(sorted(names)[:12]) + (" ..." if len(names) > 12 else "")]


class PolicyText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.active = False
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag == "main":
            self.active = True

    def handle_endtag(self, tag):
        if tag == "main":
            self.active = False

    def handle_data(self, data):
        if self.active and data.strip():
            self.parts.append(" ".join(data.split()))


def fetch(url):
    """nrp.ai refuses the default Python client (HTTP 403); identify as a generic monitor."""
    request = urllib.request.Request(url, headers={"User-Agent": "nrp-monitor-policy-check/1.0"})
    return urllib.request.urlopen(request, timeout=10)


def policy_fingerprints():
    page = "https://nrp.ai/documentation/userdocs/start/policies/"
    with fetch(page) as response:
        parser = PolicyText()
        parser.feed(response.read().decode())
    if not parser.parts:
        raise ValueError("NRP policy page has no main text")
    url = "https://thanos.nrp-nautilus.io/api/v1/rules?type=record"
    with fetch(url) as response:
        groups = json.load(response)["data"]["groups"]
    expressions = sorted({(r["name"], " ".join(r["query"].split())) for g in groups if g["name"] == "req.rules"
                          for r in g["rules"] if "memory" in r["name"]})
    if not expressions:
        raise ValueError("Thanos req.rules has no memory expressions")
    return {"policy": hashlib.sha256("\n".join(parser.parts).encode()).hexdigest(),
            "memory_rules": hashlib.sha256(json.dumps(expressions).encode()).hexdigest()}


PREFLIGHT_REPO = "nrp-nautilus/sdsc-marketplace"
PREFLIGHT_FILE = "plugins/nrp-nautilus/skills/nrp/scripts/nrp_preflight.py"
PREFLIGHT_PR = 1
MERGED_TEXT = "NRP's nrp_preflight.py is now on the main branch of %s (PR #%d merged): add NRP's skill as a catalog member and remove the bundled copy" % (
    PREFLIGHT_REPO, PREFLIGHT_PR)


def upstream_preflight_sha(repo, ref):
    """sha256 of nrp_preflight.py at `ref` of `repo`, or None when that ref has no such file (HTTP 404). Other failures raise OSError."""
    url = "https://raw.githubusercontent.com/%s/%s/%s" % (repo, ref, PREFLIGHT_FILE)
    try:
        with fetch(url) as response:
            return hashlib.sha256(response.read()).hexdigest()
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise


def preflight_upstream():
    """{"main": sha256 or None, "pr": sha256 or None, "pr_head": commit}: the script on NRP's main branch and at the head of PR #1."""
    with fetch("https://api.github.com/repos/%s/pulls/%d" % (PREFLIGHT_REPO, PREFLIGHT_PR)) as response:
        head = json.load(response)["head"]
    repo = (head.get("repo") or {}).get("full_name") or PREFLIGHT_REPO
    return {"main": upstream_preflight_sha(PREFLIGHT_REPO, "main"), "pr": upstream_preflight_sha(repo, head["sha"]), "pr_head": head["sha"]}


def check_preflight_drift():
    """Compare the bundled nrp_preflight.py (nrp_monitor/vendor/nrp_preflight/UPSTREAM.md) with NRP's main branch and PR #1 head.
    Raises OSError/ValueError/KeyError/TypeError when GitHub cannot be read (the caller sends that to the digest only)."""
    from .task import registry
    bundled = registry.bundled_preflight()
    if bundled is None:
        notify.digest("sizing-drift", "the bundled nrp_preflight.py is missing from this install: reinstall nrp-monitor")
        return
    mine = hashlib.sha256(bundled.read_bytes()).hexdigest()
    upstream = preflight_upstream()
    if upstream["main"]:
        notify.push(MERGED_TEXT, "preflight-pr-merged:" + upstream["main"])
    differs = [name for name, sha in (("main", upstream["main"]), ("PR #%d head" % PREFLIGHT_PR, upstream["pr"])) if sha and sha != mine]
    if differs:
        notify.push("NRP's nrp_preflight.py on %s differs from the bundled copy (sha256 %s): update the bundled copy" % (" and ".join(differs), mine[:12]),
                    "preflight-drift:%s:%s:%s" % (mine[:12], (upstream["main"] or "-")[:12], (upstream["pr"] or "-")[:12]))


def check_drift():
    path = state.STATE / "sizing-policy-drift.json"
    old = notify.read_json(path, {})
    if state.now() - old.get("checked", 0) < 7 * 86400:
        return
    failed = False
    try:
        current = policy_fingerprints()
    except (OSError, ValueError, KeyError, TypeError) as exc:
        notify.digest("sizing-drift", "NRP policy drift check unavailable: " + str(exc)[:180])
        current, failed = {}, True
    changed = [key for key, value in current.items() if key in old and old[key] != value]
    if changed:
        notify.push("NRP sizing policy changed: " + ", ".join(changed), "sizing-policy-drift:" + ":".join(current.values()))
    try:
        check_preflight_drift()
    except (OSError, ValueError, KeyError, TypeError) as exc:
        notify.digest("sizing-drift", "NRP preflight drift check unavailable: " + str(exc)[:180])
        failed = True
    notify.write_json(path, dict(old, **current, checked=state.now() - 6 * 86400 if failed else state.now()))


def on_refusal(namespace, message):
    """D9: count the refusal. If our ledger shows no offenders, NRP's rules may have changed under us: re-check the policy
    fingerprints now. Submits are already frozen by RED ALERT until NRP's server-side dry-run accepts again."""
    ledger = sizing.account_ledger(namespace, fresh=True)
    offenders = None if ledger is None else len(ledger["nrp"])
    event("refusal", offenders=offenders)
    if offenders == 0:
        notify.digest("sizing-drift", "NRP refused a submit while the account ledger shows 0 offenders: " + message[:160])
        try:
            current = policy_fingerprints()
        except (OSError, ValueError, KeyError, TypeError):
            return
        old = notify.read_json(state.STATE / "sizing-policy-drift.json", {})
        changed = [k for k, v in current.items() if k in old and old[k] != v]
        if changed:
            notify.push("NRP sizing policy changed: " + ", ".join(changed), "sizing-policy-drift:" + ":".join(current.values()))
        notify.write_json(state.STATE / "sizing-policy-drift.json", dict(current, checked=state.now()))


def observe_account(args, _):
    if args.dry_run or not state.USER_ANN:
        return
    ledger = sizing.account_ledger(state.NS)
    if ledger is not None:
        event("sample", nrp=len(ledger["nrp"]), lab=len(ledger["lab"]), measured=ledger["measured"],
              running=ledger["running"], missing=ledger["missing"])
    check_breaker()
    check_drift()


def weekly_summary():
    rows = recent(168)
    if not rows:
        return []
    counts = Counter(x["kind"] for x in rows)
    samples = [r for r in rows if r["kind"] == "sample"]
    nrp_minutes = under_minutes = measured_minutes = 0
    for before, after in zip(samples, samples[1:]):
        gap = (after["t"] - before["t"]) / 60
        if 0 < gap <= 10:
            nrp_minutes += gap * before["nrp"]
            under_minutes += gap * before["lab"]
            measured_minutes += gap * before["measured"]
    def ratio(num, den, scale=1):
        return f"{scale * num / den:.1f}" if den else "unknown"
    completed = sum(r["pods"] for r in rows if r["kind"] == "completed")
    oom = [r for r in rows if r["kind"] == "oom"]
    attempts = [r for r in rows if r["kind"] == "attempt-pod"]
    pod_count = len({r["uid"] for r in attempts})
    record = sum(r["pods"] for r in rows if r["kind"] == "fanout-record")
    fanout = sum(r["pods"] for r in rows if r["kind"] in ("fanout-record", "fanout-legacy"))
    lost_hours = sum(r.get("age_s", 0) for r in rows if r["kind"] == "stop") / 3600
    coverage = ratio(under_minutes, measured_minutes, 100)
    peak = max((row["nrp"] for row in samples), default=None)
    return ["", "## Sizing health over the past seven days",
            f"- NRP offender pod-minutes {nrp_minutes:.0f} sampled, peak simultaneous offenders {peak if peak is not None else 'unknown'}.",
            f"- Measured pod-hours under the lab floor {coverage}% (lab-only flags).",
            f"- OOMs per 100 observed pod attempts {ratio(len(oom), pod_count, 100)}, OOMs at a recently set limit {sum(bool(r.get('new_limit')) for r in oom)}.",
            f"- Restarts per completed pod {ratio(counts['restart'], completed)}, no-op restarts {sum(bool(r.get('noop')) for r in rows if r['kind'] == 'restart')}.",
            f"- Submitted fan-out pods with a sizing record {ratio(record, fanout, 100)}%, admission refusals {counts['refusal']}.",
            f"- Observed pod-hours up to safety stops {lost_hours:.1f}."]


def fleet_stale(samples, resources):
    import math
    import statistics
    for name, limits in resources.items():
        pairs = [(r.get("peak_anon_shmem_bytes"), r.get("lowest_10m_anon_shmem_bytes"))
                 for r in samples if r.get("container") == name and r.get("exit_code") == 0]
        pairs = [(p, m) for p, m in pairs if sizing.positive_number(p) and sizing.positive_number(m)]
        if pairs:
            peaks = sorted(p for p, _ in pairs)
            if (peaks[math.ceil(.95 * len(peaks)) - 1] > .9 * sizing.mem_bytes(limits["limits"]["memory"])
                    or statistics.median(m for _, m in pairs) < .5 * sizing.mem_bytes(limits["requests"]["memory"])):
                return True
    return False


def collect_fleet(task, stage, include_failed=False):
    """Save production pod observations before Kubernetes expires their logs."""
    from . import cluster
    applied = stage.get("sizing_applied") or {}
    if not applied or stage.get("sizing_stale") == applied["record"]:
        return
    pods = cluster.job_pods(task["namespace"], stage["job"])
    if not pods:
        return
    observations = dict(stage.get("sizing_fleet") or {})
    eligible = [p for p in pods if p["metadata"].get("uid") not in observations
                and p.get("status", {}).get("phase") in (("Succeeded", "Failed") if include_failed else ("Succeeded",))]
    if not eligible:
        return
    for pod in eligible[:10]:
        info = pod["metadata"]
        r = cluster.kubectl("-n", task["namespace"], "logs", info["name"], "--all-containers", "--tail=150", timeout=12)
        if r.returncode == 0:
            observations[info["uid"]] = sizing.parse_sizing_lines(r.stdout)
        event("attempt-pod", uid=info["uid"])
    stale = fleet_stale([row for rows in observations.values() for row in rows], applied["resources"])
    def save(cur):
        live = state.tstage(cur, stage["id"])
        if live.get("sizing_applied", {}).get("record") != applied["record"]:
            return
        live["sizing_fleet"] = observations
        if stale:
            live["sizing_stale"] = applied["record"]
    state.task_txn(task["name"], save)
    if stale:
        notify.digest("sizing-stale", f"{stage['id']}: production telemetry requires remeasurement before its next submit", task["name"])
