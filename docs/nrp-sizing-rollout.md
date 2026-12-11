# NRP pod sizing redesign (rollout spec, 2026-12-10)

Owner: Hunter. Coordinator: the Claude session that wrote this. Implementer: Codex Sol.
Evidence and design history: three log/digest/transcript analyses, three Fable design rounds, an NRP docs check
and a compliance check, all from 2026-12-10. The key numbers are below.

## Why
- Since 2026-11-18 (commits bdb03a4 auto util-stop/restart, 875bccd "stricter of working set and RSS"), the monitor
  judges memory on RSS and acts automatically, but sizing still uses `ceil(1.5 x whole-life working-set peak)`, which
  includes page cache. Of 138 monitor size proposals, 87 would leave RSS <20%, and 56 raised a pod already flagged as
  oversized.
- Churn (window 11-26 to 12-10): 292 util-restarts, 57% of them no-ops (no size, or the same size); 84 NRP safety
  stops; 21 shrink-then-OOM transitions; 16 OOMs at a just-set limit; examples cart4-misses (39 restarts at 30 GiB,
  0.6 GiB used), large-fold (10 sizes, 3 OOMs in 9 days), Hornauer (4 -> 2.5 -> 1.25 GB in 75 min).
- NRP judges memory on RSS (monitoring doc: "use the Memory Usage (RSS) column"; public Thanos `req.rules`
  `namespace_memory_utilization` = container_memory_rss / requests). NRP policy: "match your requests closely to
  the average ... limits slightly above your highest anticipated peak"; limit within 20% of request; limit == request
  above about 100 pods/Jobs; MUST NOT submit more than 400 Jobs at once; more than 4 out-of-band pods blocks the user.

## Hunter's decisions (verbatim intent, 2026-12-10)
1. Size memory from program memory (RSS/anon), not working set. ("sure")
2. No "run anyway" for jobs that cannot meet the lab 40% floor: redesign before fan-out ("what if I have 5 projects
   running at the same time ... that would get us banned"). Pods must not stay under 40% for long.
3. Less over-deletion, but "really good safeguards"; no problems with the admins.
4. GPU pods: no let-it-finish exception; agents must account for downloads: download or prestage first on CPU, or make
   downloading efficient, so GPU time isn't wasted.
5. Remove "lab exception" wording; comply with NRP outright.
6. Job cap = NRP's 400; the local `max_concurrent_jobs: 40` (60a779b, 11-09) was arbitrary.
7. Balance: compliant, but sizing shouldn't need to be perfect.

## Changes

### A. Quick fixes
- A1. Triage judge: `gemini-3.8-flash-low` rejects `--effort low` (256 failed util reviews since 12-03). Fix the
  model/effort in the agents config the monitor reads (the repo default and the installed state
  `~/.local/state/nrp-monitor/agents.json`, via the supported `nrp-monitor setup`/config path if one exists).
- A2. `max_concurrent_jobs` 40 -> 400 (the NRP limit). Submits stay staggered (NRP warns that 1000 at once blocks
  other users).

### B. Sizing (one script; agents never compute sizes by hand)
- B1. Measured signal: cgroup v2 `memory.stat` anon + shmem (plus tmpfs emptyDir) sampled every 2-3 s by an extended
  `memory_peak.py`/sampler. Also record `memory.peak`, file cache, `workingset_refault_file`, `memory.events`
  (max, oom), CPU mean cores, GPU %, throughput (items/min) and per-phase durations (download, compute, upload).
  It emits one machine-readable `NRP_SIZING {...}` line.
- B2. Formula: `limit = max(1.15 x P, P + 300 MiB)`, where P = peak anon+shmem for the largest input in the tier;
  `request = limit / 1.2`, rounded so limit/request <= 1.2 after unit rounding. At >= 100 pods/Jobs,
  request = limit. CPU: request = measured mean cores (min 0.1), limit <= 1.2 x request. Ephemeral-storage requests and
  limits on every container, init containers included. Recorded OOM limits stay a minimum unless a successful
  measurement at a lower size, on the same stage, supersedes them (new commit or image).
- B3. Feasibility verdict from the record, using the lowest 10-min mean after ramp-up (monitor's definition):
  peak/mean > ~4.5 -> NRP-infeasible; > ~2.6 (about 2.2 at >= 100 pods) -> lab-infeasible. Both mean redesign
  before fan-out (fix the transient, stream, several items per pod, tier inputs). The script states the verdict;
  agents cannot waive it.
- B4. Replay before switching: run the formula over the last two weeks (the 138 monitor proposals, 84 stops and 129
  OOMs in monitor.log, resize.log and tasks/*/task.json). Report the in-band share, predicted OOMs (records whose
  observed anon or RSS peak exceeds the new limit), and lab-floor passes. If predicted OOMs are worse than today, raise
  the margin (1.25x / +500 MiB) and report. Do not exceed 1.5x without telling the coordinator.

### C. Measuring canary and fan-out gate
- C1. A measuring Job (not a bare pod) per new stage, or after a commit, image, input-tier or process-count change: the 2-3
  heaviest inputs plus one typical, at most 3 pods (`smoke_max_jobs`), run past startup and cache warm-up. It
  produces a sizing record in S3 or git (never ConfigMaps or annotations), keyed on stage, commit, image digest,
  input tier and process count.
- C2. The fan-out gate in the monitor's submit path: refuse a fan-out without a valid record whose verdict passes.
  Sizes come from the record.
- C3. GPU stages: the record must show download/upload phases shorter than a few minutes (target <= 5 min or
  <= 10% of runtime). Otherwise the gate refuses, and the remedy is a CPU prestage Job (exempt-sized) writing to S3 or
  scratch first, or faster parallel/streamed downloads. The same applies to long low-memory phases on CPU stages.
- C4. Waves: a first wave of at most 10 pods, staggered so that at most 3 non-exempt pods across the account are in
  ramp-up at once; check utilization and the account offender count; then the rest in staggered sub-waves within
  400 Jobs.
- C5. Production pods emit the same `NRP_SIZING` line. The record goes stale if fleet p95 peak > 0.9 x limit or median
  mean < 0.5 x request, and the next submit is re-measured.
- C6. Batch-size rule (production must not run larger units of work than were measured). When a canary pod ends before warm-up plus a
  ten-minute window (`short_run`), its whole-run mean stands in for the window, and the gate then requires the measured unit of work to cover
  production's. Default unit is items: production's declared `sizing.items_per_pod` must not exceed the fewest items any short canary pod
  processed. Where pods are packed by bytes (about 50 GB of raw input each, 5-20 recordings, runtime and memory following bytes), the stage
  declares `sizing.work_unit: "bytes"` and the unit becomes bytes: every production stage of the record declares `input_bytes` (or `input_gb`),
  the canary stage declares the bytes its measuring pods read (one number, or a list with one entry per pod index; else the record's rows may
  carry `input_bytes`), and the gate passes when the most bytes any measuring pod covered is at least 95% (tolerance `BYTES_TOLERANCE`, 5%)
  of the heaviest production pod's bytes in the record's group. Bytes declared on one side only hold with a message naming the missing side.
  Items remains the default and behaves exactly as before. *Coordinator choice, made 2026-12-10* (problem 20: hschweig-nup-p3-waveforms held
  all 57 standard stages at 5 items measured against 20 per pod, though every pod, canary and production, read about 50 GB).

- C7. OOMs on a record-sized stage and the shared record. *Coordinator choice, made 2026-12-10* (problem 23: one OOM on one heavy recording of
  hschweig-nup-p3-waveforms). The killed limit is the one the pod was submitted with (the pod, its recorded evidence, the stage's applied record;
  the manifest file only for a stage that was not sized), so the wake, the Tier 0 x1.3 raise, the OOM floor and the evidence agree.
  **One OOM** affects only that stage, which gets the normal OOM handling (Tier 0 raise, one raised retry, then the record is stale for that stage);
  the record is noted once in the digest as "needs re-measure", the S3 record is never edited, and the task's other stages keep running and
  submitting (the open failure does not stop their submits). **A second OOM** among the stages sharing the record (the same stage again after its
  raised retry counts), or OOMs on more than 10% of those stages, whichever comes first, **holds the record's not-yet-started stages** and wakes the
  coordinator once, with the evidence: which stages and inputs OOMed, peak against limit. Running stages are untouched. The hold ends with a
  re-measured record (a new digest) or `task resume NAME --release-record-hold`; later OOMs count from there. (A single OOM never trips the hold, so
  in practice the second-OOM clause is the one that fires first.)

### D. Monitor behaviour and safeguards
- D1. No no-op restarts: a util-restart needs a size at least 20% different that comes from a record. Otherwise the
  stage stops and the coordinator is woken once, with the feasibility verdict.
- D2. Sizes are locked by default (`coordinator_sized`) when set from a record. Tier-0 OOM raises are bounded and
  must pass the band check; if a raise would put RSS under 20%, escalate as spiky instead.
- D3. Account ledger: one place (the submit path, with slot reservation) counts out-of-band pods across all projects
  by `nrp.ai/username`, including unannotated Workflows/nf-* pods. NRP-band offender cap = 2: at the cap, all new
  submits are blocked and the newest offender is stopped.
  Lab-only cap = max(10% of running pods, 5): above it, new fan-outs are blocked (nothing is deleted).
- D4. NRP band stops: stop after a second consecutive 10-min out-of-band window, or immediately when the account is at the
  cap. Existing NRP safety stops, the GPU floor and RED ALERT are never paused, shadowed or circuit-broken.
- D5. Lab 40% floor (CPU/memory only): under 40% for more than 30 min after ramp-up -> one automatic restart at the
  record size per stage per commit, if resumable; let it finish if under 30 min remain; otherwise stop it and block the
  stage for redesign. A second flag invalidates the record. GPU: no let-it-finish exception (unchanged rule).
- D6. Exempt pods (<= 1 CPU and <= 2,000,000,000 bytes; re-test after every resize) count toward the lab cap but are
  never stopped for CPU/memory bands. The GPU rules still apply.
- D7. Missing data: never a new deletion on missing data; an already-scheduled NRP stop keeps its deadline; block
  fan-outs.
- D8. Circuit breaker: if more than 30% of restarts are re-flagged, or deletions exceed N per hour, resize/restart actions go
  observe-only and Hunter gets one Slack DM. Safety stops stay active.
- D9. Weekly NRP drift check: hash the public policy page text and the Thanos `req.rules` memory expressions; alert on
  change. An admission refusal while our ledger shows 0 offenders freezes all submits until a server-side dry-run
  passes.
- D10. Weekly health numbers in the digest: NRP offender pod-minutes and peak simultaneous offenders; share of pod-hours
  under 40%; OOMs per 100 pods and OOMs at a just-set limit; restarts per completed pod and no-op restarts; share of
  fan-out pods with a valid record; pod-hours lost to stops; admission refusals.
- D11. Shadow: new rules that delete or restart (D1, D4 second-window, D5) log their decision next to the live
  decision for the PULSE test period. Prevention (B, C, D2, D3 submit block, D6, D7, D9, D10) goes live.

### E. Skill and house-rule text
- E1. `skills/nrp-cluster/SKILL.md`: one "Sizing" section replacing the contradictory lines (about 102-104, 131,
  138-140, 168-178). It points to the script and the record, and states the RSS basis, the formula, the gate, waves,
  the GPU download rule and the redesign verdict. Remove the "lab exception" wording around the S3 code bundle. The
  code-delivery migration (pinned image / git init container) is a separate plan: state the NRP rule and note
  the pending migration, without claiming an exception.
- E2. `skills/nrp-monitor/references/utilization.md`, `operations.md`, `tasks.md`, `SKILL.md`: update to match D.
  Resolve the internal conflict (UT:99-100 vs house rule 11) per D5.
- E3. House rules: `braindance_proj/docs/agents/NRP_HOUSE_RULES.md` and `bd-condense/docs/agents/NRP_HOUSE_RULES.md`
  disagree (1.3x vs 1.5x; "just submit" at the 200-pod quota). Make one canonical text consistent with E1/D. The other
  points to it, or is an identical copy.

## Not in this rollout
- Moving code delivery off S3 tarballs (separate plan).
- The NRP Support question (memory metric for the violation counter; 2 GB vs 2 GiB; code bundles): the coordinator
  drafts it, and Hunter sends it.

## Done when
- Unit tests for the formula, rounding, feasibility verdict, gate, ledger caps, no-op refusal, OOM floor and
  second-window stop pass. Existing tests pass.
- The replay report is written to `skills/nrp-monitor/rewrite/sizing-replay-2026-12.md`, with the numbers above.
- The installer is run, `nrp-monitor status` is healthy, and a dry run of the gate on an existing task is shown.
- Skills and house rules are updated; `grep -ri "lab exception"` finds nothing in the NRP skills.
- The live jobs supervised by the monitor are not disrupted by the install (check before and after).
