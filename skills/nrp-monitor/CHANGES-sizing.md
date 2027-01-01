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

## 4. Review fixes (these replace the matching lines above)
- GPU stop: never before `gpu_ramp_up_minutes` (10). Warm is 3 consecutive samples >= 80% (no 2-sample shortcut). Idle is judged
  on the last 10 minutes of post-warm samples (at least 3 minutes of them), not the whole post-warm mean.
- A failed history query (`cluster.QueryFailed`) skips the stop for that pass. From 15 minutes it still stops a pod never seen
  warm (`gpu_warm_pods`, written only on flagged passes, so a warm pod not flagged before the outage counts as not seen).
- CPU hold: the cap now uses the lowest input's mean (20% floor, 1 core exempt). Never trimmed. This removes the
  "lighter input can run under NRP's 20%" weakness above, for records. The band restart path still sees only the pods' average.
- A resize equal to a running stage's resources is refused: no restart, `nrp_flag_since` kept. A restart with no values still restarts.
- Exempt-size canary restarts (both paths) do not lower CPU without a measured peak, or when peak x 1.25 rounded up exceeds the
  new request (covers throttled pods). The sizing-rule path already cannot lower a throttled pod.
- `thanos_peak_cpu` uses exact pod names when at least as many are known as the Job has pods, else `JOB-(INDEX-)?xxxxx`.
  `thanos_mean_cpu` and `thanos_peak_mem` still match `JOB-.*`.
- A restart through `utilization_restart` with `coordinator_sized` clears `cpu_rule`.

## 5. Follow-up (these replace the matching lines above)
- CPU: NRP asks for limits "slightly above your highest anticipated peak", in whole cores. Limit >= peak x 1.10; request =
  smallest whole number of cores whose limit (1.2 x, equal from 100 pods) reaches that, never below the mean rounded up to 0.1
  core. Peak 3.04, means to 0.938: 3000m / 3600m. Exempt-size restarts are blocked only when the new limit is under peak x 1.10.
  Weaker: less headroom, and a throttled pod's limit is only sure to rise when its measured peak is above limit / 1.10.
- GPU: 3 consecutive failed history queries (counted per pod over flagged passes, reset by a readable one, each logged as a
  task event) fall back to the flag-window stop, not before `gpu_ramp_up_minutes`. A never-seen-warm pod is still stopped on a
  failed query from 15 minutes.
- GPU never-warm stop needs a sample at or after the deadline. Later: a series that stops before it is never judged never-warm
  (the 90 min stop still applies).
- A restart whose CPU and memory requests and limits are each within 5% of current is refused like an equal one (all restart
  paths, including a coordinator's resize); `nrp_flag_since` is kept.

## 6. Second follow-up (these replace the matching lines above)
- CPU: the request is never below the stage manifest's (the sampled peak is noisy: 2.23 and 3.04 on two reads of one job, and
  the manifest carries the pilot's sizing). Request = max(rule, manifest); limit 1.2 x, equal from 100 pods. Above NRP's
  band cap it holds and wakes, never trimmed. The sizing line says "kept the manifest's request". A measured peak therefore
  never lowers a CPU request, so a manifest above 1 CPU is no longer sized into NRP's small-pod exemption.
- The 5% no-restart refusal compares with what was submitted (`submitted_resources`, written at submit; else
  `sizing_applied`, else the manifest). An unreadable quantity counts as different.
- GPU history failures: any readable query clears the stage's counts, a submit clears them, and failures more than 30 minutes
  apart are not consecutive.

## Not changed
- `test_the_digest_says_how_many_tasks_are_still_grandfathered` fails because its 2026-12-17 date has passed
  (it also failed before these changes).

## 7. Third follow-up (these replace the matching lines above)
- Low-CPU band flag, stage without a sizing record: if nothing needs to grow (memory request or limit, CPU request) and the CPU request is not below the
  submitted one (`stage_jobs.submitted_size`: submitted_resources, else sizing_applied, else manifest), no
  restart, `nrp_flag_since` kept, one coordinator wake with request, last-10-minute use, peak and cap. The grace stop is unchanged.
  Exceptions that still restart: a sizing canary's exempt-size restart, and a flag also low on memory whose memory request shrinks.
- GPU history failures: a readable query clears only that pod's count (replaces "any readable query clears the stage's counts").
- The resize note says the monitor never lowers CPU below the manifest's request.
- Review fixes: a printed memory percent at the band floor (rounded) counts as memory-low; an unreadable submitted quantity
  counts as growth (old restart path); an error on one pod's flag is logged and the other pods are still checked.
