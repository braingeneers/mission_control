#!/usr/bin/env python3
"""Run a command, preserve its exit status, and report memory evidence at exit.

Usage: python memory_peak.py [--container NAME] [--done-json PATH] -- COMMAND ...
Only updates an existing success marker after a successful command. Upload it afterwards.
An OOM may kill this wrapper too; the watchdog must retain its sampled-peak backstop.
"""
import argparse
import json
import os
from pathlib import Path
import resource
import subprocess
import sys
import time
from collections import deque

MIN_SHORT_RUN_SECONDS = 60


def measure():
    # Resolve non-root cgroups too (containers without a private cgroup namespace).
    roots = [(Path('/sys/fs/cgroup'), 'memory.peak', 'cgroup_v2'),
             (Path('/sys/fs/cgroup/memory'), 'memory.max_usage_in_bytes', 'cgroup_v1')]
    try:
        for line in Path('/proc/self/cgroup').read_text().splitlines():
            _, controllers, relative = line.split(':', 2)
            if not controllers:
                roots.insert(0, (Path('/sys/fs/cgroup') / relative.lstrip('/'), 'memory.peak', 'cgroup_v2'))
            elif 'memory' in controllers.split(','):
                roots.insert(1, (Path('/sys/fs/cgroup/memory') / relative.lstrip('/'), 'memory.max_usage_in_bytes', 'cgroup_v1'))
    except (OSError, ValueError):
        pass
    for root, filename, source in roots:
        try:
            value = int((root / filename).read_text().strip())
            if value > 0:
                return {'bytes': value, 'source': source}
        except (OSError, ValueError):
            pass
    rss = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    return {'bytes': int(rss * (1 if sys.platform == 'darwin' else 1024)), 'source': 'ru_maxrss'}


def cgroup_v2():
    relative = next(line.split(":", 2)[2] for line in Path("/proc/self/cgroup").read_text().splitlines()
                    if line.startswith("0::"))
    base = Path("/sys/fs/cgroup")
    root = base / relative.lstrip("/")
    return root if (root / "memory.stat").is_file() else base


def stat_dict(path):
    return {key: int(value) for key, value in (line.split() for line in path.read_text().splitlines())}


def gpu_sample():
    try:
        result = subprocess.run(["nvidia-smi", "--query-gpu=utilization.gpu", "--format=csv,noheader,nounits"],
                                capture_output=True, text=True, timeout=1.5, check=True)
        return min(float(line) for line in result.stdout.splitlines())
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def time_to_band(series, peak, mean_cpu):
    """Seconds from start until memory and CPU are both inside NRP's lower band (20% of the request the formula will give).
    series = [(seconds, anon+shmem bytes, cpu usage_usec)]. None when no sample reached the band."""
    if not series or not peak:
        return None
    memory_band = .2 * max(1.15 * peak, peak + 300 * 2**20) / 1.2
    cpu_band = .2 * max(mean_cpu or 0, .1)
    memory_at = next((t for t, memory, _ in series if memory >= memory_band), None)
    cpu_at = None
    for i, (t0, _, c0) in enumerate(series):
        later = next(((t1, c1) for t1, _, c1 in series[i + 1:] if t1 - t0 >= 10), None)
        if later and (later[1] - c0) / (later[0] - t0) / 1e6 >= cpu_band:
            cpu_at = later[0]
            break
    return max(memory_at, cpu_at) if memory_at is not None and cpu_at is not None else None


def post_ramp_mean(series, ramp):
    """(seconds, mean anon+shmem bytes) over every covered second after `ramp`, from the sampled series, with the same accounting as
    the live loop (a sample covers the interval after it; a gap over 5 s is not covered). (0, None) when nothing follows the ramp."""
    seconds = total = 0.0
    for (t0, memory, _), (t1, _, _) in zip(series, series[1:]):
        left = max(ramp, t0)
        if t1 - t0 <= 5 and t1 > left:
            seconds += t1 - left
            total += (t1 - left) * memory
    return (seconds, total / seconds) if seconds else (0.0, None)


def sample_workload(command, args):
    """Sample cumulative CPU and memory in the workload's cgroup every 2.5 s."""
    start = time.monotonic()
    ramp = args.ramp_seconds
    peak = file_peak = lowest = previous = first_cpu = last_cpu = None
    memory_limit = refault = None
    memory_events = {}
    windows = deque()
    series = []
    covered = byte_seconds = 0.0
    post_seconds = post_bytes = 0.0                 # every covered second after warm-up, for a run too short for a full window
    gpu_total = gpu_count = 0
    try:
        root = cgroup_v2()
        limit = (root / "memory.max").read_text().strip()
        memory_limit = int(limit) if limit != "max" else None
    except (OSError, ValueError, StopIteration):
        root = None
    child = subprocess.Popen(command)
    next_sample = start
    while True:
        now = time.monotonic()
        if root is not None:
            try:
                stat = stat_dict(root / "memory.stat")
                # tmpfs emptyDir is accounted in shmem. Adding it again would double count.
                memory = stat["anon"] + stat["shmem"]
                peak = max(peak or 0, memory)
                file_peak = max(file_peak or 0, stat["file"] - stat["shmem"])
                refault = stat["workingset_refault_file"]
                memory_events = stat_dict(root / "memory.events")
                last_cpu = stat_dict(root / "cpu.stat")["usage_usec"]
                if first_cpu is None:
                    first_cpu = last_cpu
                series.append((now - start, memory, last_cpu))
                if previous is not None and now - previous[0] <= 5:
                    left = max(start + ramp, previous[0])
                    if now > left:
                        duration = now - left
                        windows.append((duration, previous[1]))
                        covered += duration
                        byte_seconds += duration * previous[1]
                        post_seconds += duration
                        post_bytes += duration * previous[1]
                        while windows and covered > 600:
                            dt, value = windows.popleft()
                            trim = min(dt, covered - 600)
                            covered -= trim
                            byte_seconds -= trim * value
                            if dt > trim:
                                windows.appendleft((dt - trim, value))
                        if covered >= 599.999:
                            mean = byte_seconds / covered
                            lowest = mean if lowest is None else min(lowest, mean)
                else:
                    windows.clear()
                    covered = byte_seconds = 0
                previous = (now, memory)
            except (OSError, ValueError, KeyError):
                windows.clear()
                covered = byte_seconds = 0
                previous = None
        if args.gpu:
            gpu = gpu_sample()
            if gpu is not None:
                gpu_total += gpu
                gpu_count += 1
        result = child.poll()
        if result is not None:
            break
        next_sample += 2.5
        try:
            child.wait(timeout=max(0, next_sample - time.monotonic()))
        except subprocess.TimeoutExpired:
            pass
    runtime = max(time.monotonic() - start, 1e-9)
    try:
        progress = json.loads(args.progress_json.read_text()) if args.progress_json else {}
    except (OSError, ValueError):
        progress = {}
    if not isinstance(progress, dict):
        progress = {}
    items = progress.get("items")
    short_run = False
    ramp_source = "fixed"
    effective_ramp = ramp
    mean_cpu = (last_cpu - first_cpu) / runtime / 1e6 if first_cpu is not None else None
    band_at = time_to_band(series, peak, mean_cpu)
    if lowest is None and post_seconds >= MIN_SHORT_RUN_SECONDS:
        # The batch ended before warm-up plus a full ten-minute window: the whole-run mean after warm-up stands in for the
        # lowest ten-minute mean. The gate only accepts this when production pods run the same batch size.
        lowest = post_bytes / post_seconds
        short_run = True
    elif lowest is None and band_at is not None and band_at < ramp:
        # The run ended inside the fixed ramp (or left under MIN_SHORT_RUN_SECONDS after it), so the fixed warm-up cannot be
        # honoured. The measured time to NRP's band is the warm-up that run actually had: the post-ramp window starts there.
        # A run that never reached the band (band_at None) stays unmeasured and is refused by the gate.
        seconds, mean = post_ramp_mean(series, band_at)
        if seconds >= MIN_SHORT_RUN_SECONDS:
            lowest, short_run, ramp_source, effective_ramp, post_seconds = mean, True, "time_to_band", band_at, seconds
    row = {
        "version": 1, "container": args.container, "input": args.input, "input_role": args.input_role,
        "exit_code": result, "peak_anon_shmem_bytes": peak, "lowest_10m_anon_shmem_bytes": lowest,
        "file_cache_peak_bytes": file_peak, "memory_limit_bytes": memory_limit,
        "memory_peak_bytes": measure()["bytes"], "workingset_refault_file": refault,
        "memory_events": {k: memory_events.get(k) for k in ("max", "oom", "oom_kill")},
        "mean_cpu_cores": (last_cpu - first_cpu) / runtime / 1e6 if first_cpu is not None else None,
        "gpu_percent": gpu_total / gpu_count if gpu_count else None,
        "short_run": short_run, "items": items if type(items) in (int, float) and items > 0 else None,
        "runtime_seconds": runtime, "ramp_seconds": effective_ramp, "ramp_source": ramp_source,
        "configured_ramp_seconds": ramp, "post_ramp_seconds": post_seconds, "time_to_band_seconds": band_at,
        "items_per_min": 60 * items / runtime if type(items) in (int, float) else None,
        "phases_seconds": progress.get("phases_seconds"),
    }
    return result, row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--container')
    parser.add_argument('--done-json', type=Path)
    parser.add_argument('--sizing', action='store_true')
    parser.add_argument('--input')
    parser.add_argument('--input-role', choices=('heavy', 'typical', 'production'))
    parser.add_argument('--ramp-seconds', type=int, default=600)
    parser.add_argument('--progress-json', type=Path)
    parser.add_argument('--gpu', action='store_true')
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ['--'] else args.command
    if not command:
        parser.error('a command is required')
    sizing = None
    if args.sizing:
        if not args.container or not args.input or not args.input_role or not 0 <= args.ramp_seconds <= 900:
            parser.error('--sizing requires --container, --input, --input-role and ramp seconds in 0..900')
        result, sizing = sample_workload(command, args)
        print('NRP_SIZING ' + json.dumps(sizing, sort_keys=True, allow_nan=False), flush=True)
    else:
        result = subprocess.run(command).returncode
    row = measure()
    if args.container:
        row['container'] = args.container
    print('NRP_MEMORY_PEAK ' + json.dumps(row, sort_keys=True), flush=True)
    if result == 0 and args.done_json:
        try:
            marker = json.loads(args.done_json.read_text())
            marker['memory_peak'] = row
            if sizing is not None:
                # One row per container: a multi-container pod appends to the same marker.
                rows = marker.get('nrp_sizing')
                marker['nrp_sizing'] = (rows if isinstance(rows, list) else [rows] if isinstance(rows, dict) else []) + [sizing]
            temporary = args.done_json.with_name(args.done_json.name + '.tmp')
            temporary.write_text(json.dumps(marker) + '\n')
            os.replace(temporary, args.done_json)
        except (OSError, ValueError, TypeError) as exc:
            print('memory peak marker update failed: ' + str(exc), file=sys.stderr)
            return 1
    return result if result >= 0 else 128 - result


if __name__ == '__main__':
    sys.exit(main())
