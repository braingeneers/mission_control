# NRP sizing replay, 2026-12-10

Read-only inputs: monitor.log, resize.log and 1,182 task.json files under
`~/.local/state/nrp-monitor`. Window: 2026-11-26 00:00 UTC through
2026-12-10 11:11 UTC. The persisted slice contains 71 resize-log
`OVERSIZED:` rows, 84 monitor `digest util-stop` rows with the NRP band
safety-stop reason, 37 `stage … FAILED` lines containing `OOMKilled`,
and 36 stored repair attempts with `sig=oom@…` and timestamps in the
window. Repairs overlap failures. The rollout's 138 proposals and 129
OOMs were not reproducible as comparable structured records in this slice.

The flag lines give ten-minute RSS **means** and working-set **peaks**.
Task state likewise caches working-set peaks (510 stages with values,
including earlier history) and records some OOM limits. Neither source
provides a paired anon+shmem or RSS peak for the failed attempt and its
canary. An OOM limit does not establish that program memory reached it.
Actual in-band share, lab-floor passes and predicted OOMs under the new
formula are therefore unknown. The historical log is also selected for
flagged pods and cannot estimate fleet shares.

## Sensitivity analysis on the flagged subset

Of 155 distinct pods with a parseable RSS mean and working-set maximum,
101 had a full ten-minute window. For each pod, use the lowest logged
full-window RSS mean to score the NRP memory band (20–150% of the new
request) and lab memory floor (40% of the new request). Replay with the
highest logged working-set maximum as a cache-inclusive proxy for the
missing peak. Round the limit upward to MiB, then the request upward to
MiB after division by 1.2, or use the limit directly in the ≥100 case.

| Margin | Request regime | In NRP memory band | Pass lab memory floor |
|---|---|---:|---:|
| 1.15× / +300 MiB | Below 100 | 96/101 (95.0%) | 68/101 (67.3%) |
| 1.15× / +300 MiB | At least 100 | 95/101 (94.1%) | 56/101 (55.4%) |
| 1.25× / +500 MiB | Below 100 | 96/101 (95.0%) | 61/101 (60.4%) |
| 1.25× / +500 MiB | At least 100 | 91/101 (90.1%) | 40/101 (39.6%) |

Using RSS mean as a low proxy for the peak yields 101/101 passes on both
thresholds under both margins and request regimes. However, 89/101
working-set maxima exceed limits set using that proxy at 1.15× / +300 MiB,
and 83/101 at 1.25× / +500 MiB. These are cache-inclusive sensitivity
counts. They are not predicted OOMs. Using the working-set maximum as the
input necessarily yields zero crossings against that same observation.

Keep **1.15× / +300 MiB** as the candidate margin. The archive cannot
establish whether it increases OOMs. Measuring Jobs must supply paired
program-memory observations before using the margin on production
fan-outs. This replay does not certify a safe live cutover.

## Rollout note (implementation, 2026-12-10)

History has no anon/RSS peaks, so the predicted OOMs under the new formula are **unknown**, not zero. The margin stays at
**1.15x / +300 MiB** (`SIZING_MARGIN_PERCENT` and `SIZING_MARGIN_MIB` in `sizing.py`; the 1.25x / +500 MiB fallback is one edit away).
The safeguard is the measuring Job: every record carries a real anon+shmem peak for the heaviest inputs, and production pods
re-emit `NRP_SIZING`, so a record goes stale (fleet p95 peak above 0.9 x limit) before a fan-out repeats. The weekly digest reports
OOMs per 100 pods and OOMs at a just-set limit; if the latter is non-zero for two weeks, raise the margin and say so. The margin
never exceeds 1.5x without the coordinator.
