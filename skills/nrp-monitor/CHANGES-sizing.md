# Sizing follows measurement (branch `sizing-follows-measured`)

Paths are relative to `skills/nrp-monitor/`.

## 1. CPU request from the measured peak, failing closed
- `scripts/nrp_monitor/sizing.py:328` `cpu_sizing`: peak x 1.25 rounded up to a whole core, never below the whole-run mean
  (the largest mean of the inputs). Limit 1.2 x request under 100 pods, equal from 100.
- No peak: the manifest's CPU request and limit are kept as submitted.
- A request above max(1 core, mean / 0.20) is not lowered: the record is held (`sizing.py:1436`) and the existing refusal
  path wakes once. Exempt pods (1 CPU, 2 GB) are not held.
- `sizing.py:823,844`: the record gets `peak_cpu_cores` per row (from `thanos_peak_cpu` when the row has none) and a `cpu`
  block: peak, mean, cap, request, limit, reason, `needs_coordinator`. Event text: `stage_jobs.py:319`, `util.py:637`.
- `util.py:566,613`: the NRP-band restart path uses the same rule; above the cap it does not restart.
- Replay offline, from `scripts/`: `python3 -m nrp_monitor.sizing RECORD.json --peak 3.04` (`sizing.py:858,870`).
- `cpu_request` (mean-based) is removed; the `task/model.py:46` resize note states the new rule.

Weaker or later than before:
- A record without a peak no longer lowers an oversized manifest CPU request. It is held if above the cap.
- The cap uses the largest mean, so a lighter input can run under NRP's 20% with no hold.
- The peak is the largest 5-minute rate, so shorter bursts are not seen.
- Requests are larger than before, so fewer pods are NRP-exempt and fewer fit on a node.

Stricter than before:
- `nrp-util-check` exempts a pod only at 1 CPU **and** 2 GB, so a larger-memory 1-core pod under 0.2 core used can still be flagged at run time.
- A large or missing manifest CPU request without a peak holds the fan-out. A new resize does not clear a hold caused
  by a measured peak; it needs a redesign and a new measuring Job.

## 2. GPU safety stop judges only samples after warmup
- `scripts/nrp_monitor/util.py:165` `gpu_warm_judgement`: warmup ends at the first of 3 consecutive samples >= 80%
  (2 samples spanning 2 minutes). Measured from GPU container start.
- `util.py:211`: not warm by 15 minutes (or `gpu_ramp_up_minutes`, up to 20) is stopped. A warm pod needs 3 minutes of
  post-warm samples and a post-warm mean under the floor.
- With no sample history at all, the old rule applies: stopped on the window mean after `gpu_ramp_up_minutes` (10).
  A flag line with no DCGM reading still goes to review, as before.
- `util.py:242,256`: the message gives warmup seconds, post-warm mean and CPU throttling; the redesign advice is gone.

Weaker or later than before:
- A never-warm pod is stopped at 15 minutes, not 10.
- A pod that warms up and stays at or above the floor after warmup is not stopped, whatever its loading phase cost.
- The trigger is still nrp-util-check's window-mean flag, so a warm pod that goes idle is judged only once that mean is low.
- The 1 h warning and 90 min stop (`legacy.py`) are unchanged and still include warmup.

Earlier than before: a warm pod that goes idle can be stopped before 10 minutes (3 minutes after warmup at the soonest),
and `gpu_ramp_up_minutes` no longer delays that.

## 3. No lab 40% CPU floor on a rule-sized CPU request
- `sizing.py:1409`: no `lab-infeasible` verdict from CPU. It still applies to a coordinator's explicit resize.
- `util.py:303`: the CPU part of a `rule=lab` flag is dropped (no flag record, helper run or waiver). Memory is unchanged.
- `nrp-util-check` itself still prints the CPU line when a lab floor is configured.

Weaker: a CPU request between 20% and 40% used is no longer flagged or refused.

## Not changed
- `test_the_digest_says_how_many_tasks_are_still_grandfathered` fails because its 2026-12-17 date has passed
  (it also failed before these changes).
