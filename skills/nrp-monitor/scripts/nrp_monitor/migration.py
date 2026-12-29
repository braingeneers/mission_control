"""Read-only migration evidence. Never take the pass lock or run clients."""
import getpass
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

from . import state, wake


def read(path):
    obj = json.loads(path.read_text())
    if not isinstance(obj, dict):
        raise ValueError("expected object")
    return obj


def inventory(root, binaries):
    programs = ["nrp-monitor", "nrp-task", "nrp-util-check", "nrp-s3-read"]
    paths = {name: binaries / name for name in programs}
    paths.update({str(p.relative_to(binaries)): p for p in (binaries / "nrp_monitor").rglob("*.py")})
    paths["policy"] = root / "utilization-policy.json"
    if (root / "utilization-policy.local.json").exists():
        paths["local_policy"] = root / "utilization-policy.local.json"
    hashes = {name: hashlib.sha256(p.read_bytes()).hexdigest() for name, p in paths.items() if p.is_file()}
    entry = paths["nrp-monitor"]
    version = re.search(r'^VERSION = "([0-9.]+)"', entry.read_text(), re.M) if entry.is_file() else None
    cfg = read(root / "config.json") if (root / "config.json").exists() else {}
    agents = read(root / "agents.json") if (root / "agents.json").exists() else {}
    keys = ("nrp_username", "nrp_user_annotation", "owner_label", "slack_user_id", "code_python")
    runners = {entry["runner"] for tier in (agents.get("tiers") or {}).values()
               for entry in tier if isinstance(entry, dict) and entry.get("runner") in state.SUBSCRIPTIONS}
    return dict(runners=sorted(runners), version=version[1] if version else None, hashes=hashes,
                missing=sorted(set(programs + ["policy", "nrp_monitor/cli.py"]) - hashes.keys()),
                configured=[k for k in keys if cfg.get(k)], agents=bool(agents),
                tiers=sorted((agents.get("tiers") or {}).keys()),
                deputy=cfg.get("deputy_enabled", True) is True,
                on_done=(root / "on_done.enabled").exists(),
                local_policy=(root / "utilization-policy.local.json").exists())


def differences(local, peer):
    if not isinstance(peer, dict) or set(peer) != set(local) or not isinstance(peer["hashes"], dict):
        raise ValueError("invalid inventory")
    a, b = local["hashes"], peer["hashes"]
    return sorted([k for k in local if k != "hashes" and local[k] != peer[k]] +
                  [k for k in a.keys() | b.keys() if a.get(k) != b.get(k)])


def route(task):
    origin = task.get("origin") or {}
    match = re.fullmatch(r"t3-thread://v2/([^/\s]+)/[^/\s]+", str(origin.get("link", "")).strip("<> "))
    target = wake.wake_target(task) or {}
    return dict(via=target.get("harness", "missing"), environment=match[1] if match else None)


def dependencies(task):
    code = task.get("code") or {}
    yield "clone", code.get("clone")
    yield "repo", code.get("repo")
    yield "cwd", (task.get("origin") or {}).get("cwd")
    for stage in task.get("stages", []):
        yield "manifest", stage.get("manifest")
    for arg in (task.get("postcheck") or {}).get("cmd", []):
        if isinstance(arg, str) and arg.startswith("/"):
            yield "postcheck", arg


def inspect(root, home, target):
    cfg = read(root / "config.json") if (root / "config.json").exists() else {}
    paths, routes = [], []

    def add_path(name, kind, value):
        if not value:
            return
        p = Path(value)
        dest = target / p.relative_to(home) if target and p.is_relative_to(home) else None
        paths.append(dict(task=name, kind=kind, source=str(p), exists=p.exists() if p.is_absolute() else None,
                          proposed=str(dest) if dest else None))

    add_path("config", "code_python", cfg.get("code_python"))
    if cfg.get("main_chat"):
        routes.append(dict(name="main_chat", **route(dict(name="main_chat", origin=cfg["main_chat"]))))
    counts, plans, continuations = Counter(), Counter(), Counter()
    pending = 0
    tasks = root / "tasks"
    for folder in sorted(tasks.iterdir()) if tasks.exists() else []:
        if not folder.is_dir():
            continue
        t = read(folder / "task.json")
        if t["name"] != folder.name:
            raise ValueError("task name mismatch")
        counts[t["status"]] += 1
        queued = len(t.get("webhook_outbox") or [])
        pending += queued
        continuation = (t.get("continuation") or {}).get("state")
        if continuation:
            continuations[continuation] += 1
        if t["status"] in ("done", "cancelled") and not queued and continuation in (None, "closed"):
            continue
        routes.append(dict(name=t["name"], status=t["status"], queued=queued, **route(t)))
        for kind, value in dependencies(t):
            add_path(t["name"], kind, value)
    for p in (root / "plans").glob("*/state.json"):
        plans[read(p)["status"]] += 1
    jobs = read(root / "jobs.json").get("jobs", {}) if (root / "jobs.json").exists() else {}
    legacy = [n for n, j in jobs.items() if j.get("status") == "watching"]
    beat = root / "heartbeat"
    age = int(time.time() - beat.stat().st_mtime) if beat.exists() else None
    return dict(tasks=counts, plans=plans, continuations=continuations, queued=pending, legacy=legacy,
                heartbeat_seconds=age, fresh=age is not None and 0 <= age <= state.HEART_WARN_S,
                routes=routes, paths=paths)


def scheduler():
    """Read only scheduler metadata. Never print launchd's environment."""
    try:
        if sys.platform == "darwin":
            label = os.getenv("NRP_MONITOR_LABEL", "edu.ucsc.%s.nrp-monitor" % getpass.getuser())
            result = subprocess.run(["/bin/launchctl", "print", "gui/%d/%s" % (os.getuid(), label)],
                                    capture_output=True, text=True, timeout=5)
            if not result.returncode:
                return {"launchd": "loaded", "pass_running": bool(re.search(r"(?m)^\s*pid = ", result.stdout))}
        elif sys.platform.startswith("linux"):
            units = {}
            for unit in ("nrp-monitor.timer", "nrp-monitor.service"):
                result = subprocess.run(["/usr/bin/systemctl", "--user", "show", unit,
                                         "-p", "ActiveState", "-p", "UnitFileState"],
                                        capture_output=True, text=True, timeout=5, check=True)
                units[unit] = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
            return units
    except (OSError, subprocess.SubprocessError):
        pass
    return {"scheduler": "unknown"}


def command(args):
    root = state.STATE
    home = Path.home()
    try:
        if not root.is_dir():
            raise ValueError("missing state")
        local = inventory(root, Path(args.bin_dir) if args.bin_dir else home / ".local/bin")
        if args.inventory:
            print(json.dumps(local, sort_keys=True))
            return 0
        report = inspect(root, home, Path(args.target_home) if args.target_home else None)
        delta = differences(local, json.load(sys.stdin)) if args.peer else None
        local["hashed_files"] = len(local.pop("hashes"))
        report.update(inventory=local, differences=delta, scheduler=scheduler(),
                      snapshot="unverified", rollback_checks=[
            "Confirm only source scheduled and healthy. Test each wake environment and repair runner.",
            "After source stops and pass exits, verify a recoverable local snapshot including outboxes.",
            "Before restarting source, stop target, reconcile deliveries and changes, then verify heartbeat."])
        print(json.dumps(report, indent=2))
        required = {"nrp_username", "nrp_user_annotation"}
        active = report["routes"] or report["legacy"]
        return int(any((
            not required.issubset(local["configured"]),
            delta, local["missing"], not local["version"], report["queued"],
            any(not p["exists"] for p in report["paths"]),
            any(r["via"] == "missing" for r in report["routes"]),
            active and not report["fresh"],
        )))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print("Incomplete migration evidence (%s). Check state and inventory formats." % type(exc).__name__,
              file=sys.stderr)
        return 2
