# Handoff: NRP sizing redesign coordination  (2026-12-10 ~13:10, coordinator session T3 31069311)
**Plan and active steps:** plan = `docs/nrp-sizing-rollout.md` (spec A–E). Hunter approved doing all the changes and testing them
through project threads (2026-12-10). Decisions are in that spec plus memory `nrp-sizing-decisions` (RSS sizing; redesign
if <40%; no "lab exception"; 400 Job cap; GPU download-first; Claude agents, not Codex, for now). The next stop for Hunter is the merge/push decision.
**Where we are (verified):** branch `nrp-sizing-redesign` (mission_control) = spec + safety-review fixes + merge 6e2fa6b of the
unmerged `hschweig/nrp-skills-thin-layer` (the live install was from that branch). Installed 12:49; heartbeat OK; skill docs
installed (backup in the old session's scratchpad, skills-backup-124922). Tests: 909 pass, 1 pre-existing pty failure. The new delete/restart
rules (D1, D4 second-window, D5) are shadow-only. Old live stop: immediate at 3 offenders. Submits are blocked at 2. Grandfathering ends 2026-12-17.
House-rule commits: braindance_proj `nrp-sizing-redesign` 23f2d604c; bd-condense `nrp-sizing-redesign-bd-condense` cdfa56bc6.
Nothing is pushed.
**Update 13:20:** follow-ups 1–8 are done and installed (862525e, db438d8; 962 tests pass, 1 pre-existing pty failure). The tester was told
"follow-ups installed" and needs to run `sizing-declare` on the hschweig-s21-canary stages. Follow-up 9 is queued with the implementer: a `preflight_path`
config pointing at ~/Desktop/braingeneers/sdsc-marketplace/.../nrp_preflight.py, `task add` refusing when preflight is missing (it silently
skipped before, probably since the thin-layer code), and `task handoff --replace`.
**Update 13:40:** follow-up 9 is done and installed (2670d57; 978 tests pass, 1 pre-existing pty failure). Preflight had never run since
2026-11-25 (433 task adds skipped). Now `preflight_path` points to the sdsc-marketplace clone (branch nrp-nautilus-0.3.0 @98bc617, not
main, which lacks the script), and `task add` refuses without it. `task handoff --replace` exists. The implementer's work is complete.
Decision 1 is settled (Hunter, 2026-12-10, "Bundle a pinned copy"): the bundled pinned copy of NRP's `nrp_preflight.py` ships inside nrp-monitor
(`skills/nrp-monitor/scripts/nrp_monitor/vendor/nrp_preflight/`, commit 98bc617 of NRP's open PR #1, Apache-2.0, `UPSTREAM.md` records the
sha256 and the removal plan) until PR #1 merges. Lookup order: `NRP_PREFLIGHT_PATH`, config `preflight_path`, an official NRP skill install,
the bundled copy. The weekly drift check compares the copy with NRP's `main` and the PR head and says "PR merged: add NRP's skill as a catalog
member and remove the bundled copy" or "update the bundled copy".
**Update, problem 10 (hschweig-s21-canary: lost canary evidence, one failed index killed the canary):** done in one commit, installed. (a) `pod_evidence.py`
records per pod of watched stages, from the pass's existing per-Job pod listing, node, pod `reason`/`message`, container `terminated`/`lastState.terminated`
and (only for unhealthy pods, one read per namespace per pass) Warning events, in the stage's `pod_evidence` (bounded; old attempts compacted); `classify` and
the saved failure log use it when the pod is gone (OOMKilled and Evicted are `resources`; vanished pod or NotReady node is `lost-pod` "node lost"; else "unknown").
(b) Canary Jobs (`sizing_canary`, Indexed, 2+ completions) are submitted with `backoffLimitPerIndex: 0`, `maxFailedIndexes` = completions and no Job-wide
`backoffLimit`; server dry run accepted on the cluster (v1.34.11). A canary that ends with a failed index keeps the survivors' measurements in `partial_canary`,
blocks fan-out (a partial record never gates) and is re-run whole by the ladder. (c) S3/SSL read errors (DECRYPTION_FAILED_OR_BAD_RECORD_MAC, connection reset, read
timeout) found anywhere in the last traceback chain are `infra` transient, not `code`.
**Update, problem 11 (hschweig-s21-canary: `task resume --decide resubmit` left stages `pending` at attempt 2 for 45-60 min with no log line):**
done in one commit, installed. Root cause, from the task state and monitor.log (13:17-14:26): there was no submit refusal to log. After a resume the stage is
`pending` with its attempt already raised, and the pass only reaches the submit loop when the task is not held and has no open failure. Each of the three resumes
was followed within one pass (about 11 min) by another stage's failure (canary-trained 13:24, canary-rates 14:02), which put the whole task back in
WITH_COORDINATOR, so the resumed stages were never visited; the "Failed 0/3" Jobs of the earlier attempt were only the visible leftover (a stage with a
Failed Job was already deleted and resubmitted by `do_submit`, reproduced in tests). Nothing said so: `task show` printed only `pending`. Real silent spots
fixed: (a) a same-name Job that was running/pending/unknown made `do_submit` fail the stage (`submit failed: Job X is still ...`), and one that could not be
deleted did the same; both are now a recorded wait, `waiting: Job NAME still exists (STATE)` (stage `job_wait`, one task event and one log line per change,
shown by `task show`, `task list` label "waiting for Job" and `status`), the task is not failed; (b) a terminal Job is deleted only when provably the stage's own
(carries the `nrp-monitor/owner` label, or the stage was submitted by the monitor and the Job was created no later than that submit; `delete_owned_job` still
checks the NRP username annotation and UID), otherwise it waits and is never deleted; (c) the logs and pod evidence are saved under the Job's real attempt
(`job_attempt`: a resumed pending stage's Job is attempt-1, not 2) before deletion, evidence is appended to an older saved log that lacks it, and nothing is
deleted if the saved file is missing; the deletion is a task event and a log line; (d) `job_state` now treats a Failed condition with no counted failed pod as
FAILED instead of "pending"; (e) `task show` prints `pending because: ...` for every pending stage (after-stages, S3 keys, reship, sizing hold, task held,
open failure, blocked, or "queued"). Other paths checked: Tier 0 (OOM, lost pod, node), deadline resubmit, coordinator decisions, `nrp-task submit` and the
blocked re-apply all go through `do_submit`, so they get the same behavior; the restart path (`utilization_restart`) deletes through the same helper and keeps
the same attempt. Remaining by design: a held task (WITH_COORDINATOR / NEEDS_OWNER) or an open failure still submits nothing, now stated in `task show`.
**Update, problem 12 (hschweig-s21-production: false PASS in the preview, new-task preview, reship message, cross-task docs), one commit, installed; monitor suite 989 passed (was 982), repo tests 43 passed + the known paste-during-startup failure:**
(1) `sizing-gate` on one draft one-pod stage printed "PASS: no fan-out record required" because the preview saw one stage, not the nine sharing its
record. A stage that declares `sizing.record` or `sizing.canary` is now a fan-out (`is_fanout`, so the registered and preview paths share one rule; this
also means a lone registered one-pod stage that declares a record now needs one, which the old `test_stages_sharing_a_record_are_one_fanout...` had
asserted the opposite of; changed on purpose). `--stage-json` now takes several files, each a stage object, a list of stages or a whole TASK.json
(`sizing-gate` prints `STAGE: verdict` per stage and a summary, exit 1 if any is held; `sizing-identity` prints a JSON object keyed by stage id). Test:
preview and registered verdicts agree for N one-pod stages sharing a record (separate files, a TASK.json, and each draft alone).
(2) The preview no longer needs NAME to exist: with `--stage-json` an unknown NAME is previewed as a new task (account ledger and gates, no task state; the
namespace comes from a TASK.json or the default). Without `--stage-json` it is still "Unknown task".
(3) `NRP_TASK=<t> nrp-task reship <job>` in a task without a code clone and with literal `NRP_CODE_*` pins now prints "reship is not needed ... from bundle
X" and exits 0; with empty pins it still refuses, now saying what to do. Docs (nrp-monitor SKILL.md, references/tasks.md) no longer say to always reship.
(4) New "Cross-task production stages" section in references/tasks.md; nrp-cluster Sizing section updated for the preview.
(5) A stage that waits on a same-name Job (`waiting: Job NAME still exists (STATE)`) wakes the coordinator once after 2 hours (`job_wait_since`,
`job_wait_woken`; the normal Tier 3 wake; the wait itself still has no cap; the fields clear when the stage submits).
(6) Findings, not changed: `~/.claude/skills/nrp-monitor/scripts` is a stale full copy (older `nrp_monitor/`, tests). Nothing on PATH, in launchd or in the monitor
state references it (launchd runs `~/.local/bin/nrp-monitor`, `SKILL_VERSION_PATH` points at the repo), but the skill docs say `sh "<SKILL>/scripts/install.sh"`
and `<SKILL>/scripts/tests`, so an agent following them from the installed skill would copy the stale `nrp_monitor/` over the live one. Left in place for Hunter.
**In flight (history):** implementer = T3 delegate thread "NRP sizing redesign (Claude, continue)" (Sonnet), follow-ups:
1 `--stage-json` preview plus clearer canary messages; 2 automatic sizing record on canary completion (wake only on refusal);
3 `small_gpu_stage` (≤30 GPU-min: one pod, no canary); 4 combined task flow, cross-task `sizing.canary` TASK/STAGE, shared
record across N one-pod Jobs; 6 optional phase keys plus `short_run` canaries (same batch size as production);
7 `task add`/`task code` refuse files in code.dirs; 8 test that empty NRP_CODE pins never submit ("waiting for reship"),
plus a handoff-warning hint.
Testers: pulse-code-reviews (T3 6396469a) has reported Problems 1–6 and is holding production until "follow-ups installed"
(step 21 = hschweig-s21-canary + 27 one-pod Jobs; the 101-recording GPU embed becomes one pod). PULSE-long-forecast (T3 01428ec1)
has nothing to test until Hunter approves its GPU retrain.
**Next:**
1. When report 2 arrives: check that tests pass and the reinstall before/after is clean, then send pulse-code-reviews "follow-ups installed" with the
   usage for combined/cross-task canaries, shared records, small_gpu_stage, `--stage-json` and short_run.
2. Triage further tester problems the same way: queue them to the implementer, ack the tester.
3. After the first clean gated fan-out: bring Hunter the merge/push decision (thin-layer merges to main along with it), and making D3 "stop the
   newest offender at 2" live after a clean shadow week.
4. Small fix: the digest's "grandfathered" count includes non-fan-out tasks.
**Gotchas:** the installer doesn't install skill docs (copy them separately). Never switch shared checkouts (braindance_proj,
bd-condense) to a branch; use a worktree. Installed skills track whatever branch was last installed, not main.
**Open for Hunter (with recommendations):** merge/push (after clean tests; recommend yes); NRP Support question
(metric, 2GB vs 2GiB, S3 code bundles; recommend sending; coordinator drafts it); moving code delivery off S3 (separate plan);
30 GPU-min small-stage cutoff (coordinator's choice).
**Read first:** this file; `docs/nrp-sizing-rollout.md`; `skills/nrp-cluster/SKILL.md` Sizing section.

- 2026-12-10 ~15:30: ~/.claude/skills/nrp-monitor had stale scripts (the docs' `<SKILL>/scripts/install.sh` would have reinstalled an old monitor). Resynced the whole skill directory from `git archive HEAD skills/nrp-monitor`; a backup is in the coordinator scratchpad. After each install, resync the same way, not just the docs.
- 2026-12-10 ~17:00 (follow-up on the 16:26 review log and the two refused canaries). **One sizing rule, and the verdict honors NRP's exemption.**
  (1) The retired rule (request = ceil(1.5 x Thanos working-set peak)) survived in agent-facing text and in the legacy resize path. It is now
  `sizing.memory_sizing` everywhere (P = peak RSS/anon+shmem; limit = max(1.15 P, P + 300 MiB); request = limit/1.2; equal at 100 pods; limit at least 1.3 x an
  OOM'd limit) and `sizing.cpu_millicores`/`cpu_request` (request = measured mean cores, at least 0.1; limit within 1.2x). Fixed: `sizing.memory_low_evidence`
  (`right_gi` was `ceil(need*1.5)`; now the rule's request, plus `right_limit_gi`; peaks are Thanos `container_memory_rss`, not the working set; `memory.peak`
  is reported but no longer a fallback; the stage key is now `memory_rss_peaks_gi`), `sizing.thanos_peak_mem` (RSS), `sizing.cpu_request` (was 1.5 x peak CPU with a
  1-core floor; `thanos_mean_cpu` added), `util.utilization_band_action` (legacy resize: request and limit from the rule, per container; `utilization_restart`
  accepts `memory_limit`/`cpu_limit`), `util.util_nrp_review` wake text, `state.NRP_UTIL_RULE` and `state.MEMORY_RULE` (the prompts that quoted the 16:26:19
  "right=ceil(2.1x1.5)=4Gi"), `task/model.resize_advice` (1.5x memory and CPU rounding), `templates/task_agent.md`, `task_triage.md`, `pod_check.md`,
  `SKILL.md` ("50% headroom"), `references/utilization.md`, and nrp-cluster `SKILL.md` (told agents to size from the working set). A source scan test
  (`test_no_prompt_template_or_doc_still_teaches_the_retired_rule`) keeps it out. Left alone on purpose: the band upper limit 1.5 in `memory_band`, and Tier 0's
  OOM x1.3 / double rule (a bounded recovery rule, not the sizing rule).
  (2) Verdict. The two refusals were wrong. Without the exemption `apply_sizing_record` judged every pod against the lab 40% floor, but D6 says exempt pods
  (at most 1 CPU, 2,000,000,000 bytes, init containers included, never GPU) are never stopped for CPU/memory bands, C3 names an "exempt-sized" CPU prestage Job as
  the remedy, and a pod can never reach 40% of CPU when its request has a 0.1-core minimum. Numbers from the canary markers: hschweig-s21-canary/canary-rates peak
  638.6 MiB -> limit 939 Mi, request 783 Mi, CPU 459m; lowest memory mean 283 MB = 34.5% of the request (lab-infeasible), pod exempt. lqe-prep-canary v1: peak
  383 MiB -> limit 684 Mi, request 570 Mi, CPU request 100m; mean CPU 0.029 = 29% of 0.1 core (lab-infeasible), memory at 60%, pod exempt. lqe v2: peak 357 MiB ->
  658 Mi / 549 Mi, CPU 220m, but runs of 26-47 s have no ten-minute mean (null), which would have held it for a different reason. Now: the pod is judged after
  sizing; inside the exemption it gets the size (`verdict: exempt`, no mean needed); above it the refusal stands (tests cover memory over 2e9 bytes, CPU over 1, an
  init container over the limits, GPU). The lab cap in the ledger still counts such pods (spec D6) and nothing is stopped. Dry run on the real records:
  s21-rates -> 459m/783Mi, lqe prep (v1 and v2 canaries) -> 100m/570Mi and 220m/549Mi, all `exempt`. The tasks' states were NOT changed: lqe-prep's
  `sizing_auto` is still `refused` and its `sizing.canary` still names the v1 canary; a coordinator re-runs `nrp-monitor task sizing-record hschweig-s23-23f-lqe-prep prep`
  (after pointing `sizing.canary` at the v2 canary if it wants the v2 sizes) and `hschweig-s21-production`'s `sizing-record` for the rates stages.
  Not changed (owner call): `phase_verdict`'s `low_memory` phase limit still applies to exempt pods. Tier 0 OOM raises on an exempt record-sized pod with no mean still escalate
  (they need a mean to check the 20% band).
- 2026-12-10 ~17:25, **problem 13 (empty NRP_CODE_* pins after `task add`: hschweig-s23-23f-lqe-parity-v2, lqe-treated, the earlier lqe-parity)**, one commit, installed.
  Findings (task event history under ~/.local/state/nrp-monitor/tasks/, monitor.log, db438d8's commit time 13:15:45, the 13:20 handoff update, `INSTALLED`):
  (1) **There is no automatic reship.** Nothing in the monitor reships at `task add` or in a pass; every `reshipped code for ...` event in these tasks is a person or
  agent running `nrp-task reship` by hand (prep-1pod 10 s after add, parity-v2 49 s, treated 2 s, the first lqe-parity 22 s, later ones 30-45 min). "Slow reship" was
  only a slow registrar; the monitor's manifest copy keeps the template's empty pins until then. (2) **The problem 7 hold covers the stage that is waiting**
  (`WAITING FOR RESHIP`; it first fired in production at 17:10:49 for hschweig-r21-gridv2-canary, the only row so far; parity-v2 and treated were reshipped by hand
  before a pass ran, so they never needed it). (3) **The earlier lqe-parity empty-pin attempt predates the problem 7 fix and never reached kubectl.** Task added
  13:15:46, hand reship landed 13:16:08, the pass's submit failed at 13:16:38 with `code bundle refused: NRP_CODE_SHA256 must be a literal SHA-256` (infra failure, wake)
  from `ensure_bundle`, i.e. it read the manifest before the reship wrote it and then spent about 30 s on the ledger read. The hold (db438d8, committed 13:15:45, installed by
  the 13:20 update) would have returned "waiting" at the first check instead of failing the stage; the failure message proves the pins were empty at that read, so the hold was
  not running. No Job was created (no `submitted ... attempt 1` event; attempt 2 on 14:09 followed the resume). The coordinator's "went out with empty pins" was the failed submit, not a created Job.
  Fix: (a) `code_shipping.pin_hold` / `unshipped_pins`: a pin is unfilled when empty, a placeholder (TBD, `<sha>`, `${SHA}`, REPLACE_ME, all zeros) or, for the hash pins, not a hash;
  URI/SHA256/COMMIT always, and every other declared NRP_CODE_* pin (REMOTE/BRANCH only for a pushed commit). `do_submit` checks it before the ladder and again on the exact document it
  applies, before any old Job is deleted; `utilization_restart` checks before deleting the running Job; `cluster.apply_manifest` checks the file it is about to create. All submit
  paths go through `do_submit` (first submit, retry, resubmit, Tier 0 OOM/lost/deadline, coordinator decision, `nrp-task submit`, blocked re-apply, restart), so none can send an unfilled pin.
  With a clone the refusal is `WAITING FOR RESHIP: code pins not yet filled (reship pending): ...` and the stage stays pending (`task show`: "pending because: code pins not yet filled
  (reship pending): ..."); a task with no clone and unfilled pins keeps the old refusal ("code bundle refused ... no code clone"). (b) `task add` for a task with a code clone now runs the
  reship synchronously (`code_shipping.reship_new_task`, `reship_manifest` split out of `reship_code`) after the task is written, prints `reshipped JOB at task add: ...`, and on failure prints
  `reship FAILED for JOB at task add: ...`, records a task event and leaves the hold in force; `task add` still exits 0 (the task is registered). A task that reuses another task's
  bundle (literal pins, no clone) is untouched. Tests: `test_code_pins_and_dirs.py` (placeholders, every retry class and caller, restart deletes nothing, `apply_manifest` backstop, `task show` text)
  and `test_tasks.py` (add fills the pins and the pass submits them, failed reship held with reason then released by a manual reship, no path submits, literal pins untouched, no clone refused).
  No registered task's state was changed; nrp-cluster docs needed no change. Docs: nrp-monitor SKILL.md and references/tasks.md.
- 2026-12-10 ~18:30, **problems 14 and 15 (second tester hschweig-nup-p3-waveforms; hschweig-s21-canary-v2/canary-trained)**, one commit on `nrp-sizing-redesign`, not pushed.
  Problem 14. (1) Preview paths: `task add` resolved a stage's relative `manifest` against the cwd (only the handoff path was relative to the task file), and so did
  `sizing-gate --stage-json`. Both now use `registry.resolve_manifest_path`: beside the task/JSON file first, then the cwd (old task files keep working). A missing manifest
  prints `ERROR: manifest not found: PATH` and exits 3 (`sizing.MANIFEST_NOT_FOUND_EXIT`; 1 stays HELD), never `HELD: [Errno 2]`. (2) `sizing.ramp_warnings`: a warning in the
  preview (after the verdict, `WARNING:` lines) and in `task add` when a stage's `--ramp-seconds` (in a container command/args) or `ramp_seconds` field is below the record's
  max `time_to_band_seconds`, or there is no record, the ramp is under 600 s and the declared input (`input_bytes` / `input_gb`, 5 GB or more per pod) is large. Never a refusal;
  `ramp_window` (5-15 min clamp) is untouched. (3) `code_shipping.excluded_references`: `task add` refuses a manifest command/args word that names an existing file (or a folder with
  tracked files) inside `code.repo` that the shipping rules exclude (`results`, `.pt`, `.npz`, ...); message names the path and rule. Rules listed in references/tasks.md "Shipping code".
  (4) A handoff given in TASK.json without the failure-handling wording is refused by `task add` (session) before anything is cloned or registered; a continuation is only warned.
  Missing/thin handoffs are unchanged (warning; attach later). Also, the coordinator's extra item: the reship hold names every stage with unfilled pins and the command
  `NRP_TASK=<task> nrp-task reship --all` (new; reships each unfilled stage, continues past failures, exit 1 if any failed); `task add`'s reship was confirmed to fill every stage (test with 4 stages).
  Problem 15. `memory_peak.py`: a run that ends inside the fixed ramp (or leaves under 60 s after it) uses `time_to_band` as the effective ramp; with at least 60 s after it, it is a
  short run (`ramp_source: time_to_band`, `ramp_seconds` = the band time, `configured_ramp_seconds`, `post_ramp_seconds` added to the row); no band stays unmeasured. The refusal now names the cause
  with numbers (`sizing.no_window_reason`, `sample_problem`). Docs: nrp-monitor SKILL.md and tasks.md, nrp-cluster SKILL.md (short-item guidance, same items_per_pod). Tests: tests/test_problem14.py
  and five new tests in test_tasks.py. No registered task's state was changed; the s21-canary-v2 canary-trained record was not rebuilt (re-run `nrp-monitor task sizing-record` only
  after a re-measure with the new memory_peak.py: the existing row has no `configured_ramp_seconds` and still has a null mean).
- 2026-12-10 ~19:30, **problems 16 and 17 (node faults filed as "unknown" / "node ?": hschweig-s23-23f-lqe-parity-v2 and -min-match-test; archive format version)**, one commit on `nrp-sizing-redesign`, not pushed.
  Why problem 10's capture missed these pods (task states and saved log, read-only): lqe-parity-v2's stage has **no** `pod_evidence` at all; min-match-test has one record, the pod seen once as `Pending`
  with node `""` at 17:20:33 and never again. The pods were admitted, failed `UnexpectedAdmissionError` ("GPU is lost") and were deleted by `TaintManagerEviction` within one pass, so no listing ever
  showed them failed. Three gaps stacked: (a) the event read ran only for a pod that was listed unhealthy, and was a namespace-wide `type=Warning` read, so `TaintManagerEviction` (a Normal event)
  was never in it; (b) `observe()` returns early when the pod listing is unchanged, so an empty event read was never retried; (c) nothing read events by pod name, or the pod names from the Job's
  `SuccessfulCreate` event, after the pod was gone (events outlive a pod by about an hour). The classifier then saw an empty listing and the rule "no exit code, no traceback -> lost pod" gave
  "node lost ... recorded on node ?" or "unknown".
  Built: `pod_evidence.events_by_name` (all event types, `involvedObject.kind/name`), `job_pod_names` (Job `SuccessfulCreate`, only since this attempt's submit), `capture` (called from `classify` and
  `save_task_logs`: stores events, fault and node in the stage's record, creating a record for a pod no pass saw; at most 8 pods), `fault_of` (UnexpectedAdmissionError, TaintManagerEviction, NodeNotReady,
  NodeLost, Evicted-with-taint, GPU lost / Xid / nvlink / device plugin messages; earliest event is the cause; kind `gpu` if any is a GPU one else `node`; node from the pod, the event's `source.host`, or
  "assigned ... to NODE"; `FailedScheduling` is not a fault) and `observe` now retries the by-name read up to 3 passes even when the listing did not change. `task/pass_.classify` returns
  `infra` / `node-fault:<node>` (`node-fault:?` when no node is named anywhere) before the `lost-pod` branch. Tier 0: new `_tier0_node_fault` (auto mode only): `NotIn` exclusion in the stage's manifest copy,
  `do_submit` deletes our own failed Job after saving logs and resubmits; at most `NODE_FAULT_RETRY_MAX=2` such retries per stage (within `NODE_EXCLUDE_MAX=3` nodes; a repeat on the same node goes up);
  it counts as an infra retry and writes a task event and a `retry` digest line. **Decided (Hunter): watch-mode tasks do not auto-recover**; they go to their owner with the right classification, the
  events in the saved log, and the quarantine. Account quarantine = the existing `bad-nodes.json` (24 h) with a `kind` (`gpu` / `node`; none = `node`): `ladder.observe_task` adds every `node-fault`
  node (any mode, before the task is failed) via `tier0.quarantine_fault`; `do_submit` applies `bad_nodes(gpu=<stage wants a GPU>)` so CPU stages skip `gpu` entries; capped at `BAD_NODES_MAX=10`
  (a new node drops the oldest fault and says so); one `node-quarantine` digest line per new entry; `status` and the digest list the entries with kind and expiry.
  Problem 17: line 1 of every saved archive is `nrp-monitor-archive-format: 2` (never cut by the 120000-character bound; a format 1 archive that gains the evidence section is rewritten with it). The
  sections and their order, and "consumers must ignore sections they do not know", are in `references/operations.md` ("Saved failure-log archive"). The events are in the evidence section (no new
  section, so still format 2). One output change: the evidence lines for events now read `event:` (all types) instead of `warning:`.
  Tests: `tests/test_problem16.py` (events by name, a pod no pass saw, each reason, node fill, retries, observe retry, quarantine kinds / cap / digest / CPU exemption, end-to-end auto recovery, 2-retry cap,
  same-node repeat, watch mode, every task submits off a quarantined node, archive header, docs); `test_tasks.py`'s fake kubectl serves `get events`; `test_canary_evidence.py` updated for by-name reads.
  No registered task's state was changed (lqe-parity-v2 and min-match-test were already resumed by their coordinator).
- 2026-12-10 ~19:45, **problem 18 (false "[outputs] Job succeeded but _SUCCESS does not exist": hschweig-s23-23e-analysis-v3, stage analysis-s43; plus pass duration 731 s)**, one commit on `nrp-sizing-redesign`, not pushed.
  Cause: the marker existed (`head_object` 3721 B, written 6.5 min before the check) but the pass-wide S3 cache (`S3_PASS`, filled by `s3_prepass` at the start of a pass that ran for minutes) held a "missing" answer from before the
  marker was written, and `s3_exists` served it for the whole pass; the stage check then called an outputs failure on that stale 404. Not an endpoint/profile/credential mismatch (s42 and s44 passed through the same helper).
  Fix: a cached "missing" is trusted for `S3_NEG_TTL_S` = 60 s only (`S3_PASS_AT`); gates that only wait (`after_s3`) accept it (`wait_only=True`). Before an outputs failure, `ladder.observe_task` takes every marker not already known to exist
  through `s3.s3_exists`, then `s3_outputs_check`: an exact `s3_head` that bypasses the cache, then `S3_RECHECK_N` = 3 more HEADs `S3_RECHECK_GAP_S` = 20 s apart. Only a definite 404 on all is class `outputs`; any other answer
  (403, 5xx, timeout, odd output) is an infra retry. The event and saved log name endpoint, profile, bucket/key and the HEAD result.
  Pass duration: `cli.py` logs one `pass-ok` line per pass (total, task count, 3 slowest steps, 3 slowest tasks; `PASS_TASK_S`). Clear wins without behavior change: `s3_prepass` HEADs run in a thread pool, and a fresh sizing-ledger read
  is reused for 30 s within a pass until a create/delete/apply in that namespace drops it. Shadow pass (`profile_pass.py`): 123-133 s before (219 s cold), 75 s after.
  Full-suite failures on the WIP commit c150547 (2 of 1106), both from the new fresh-HEAD path running `aws` directly instead of going through the `s3_exists` seam: `test_shadow.py::test_successful_observation_records_done_before_delete`
  (raw subprocess blocked: `shadow forbids write outside isolated state`) and `test_sizing_robustness.py::test_verified_completion_triggers_propagation` (the test's `s3_exists` fake was bypassed, stage stayed `running`). The old
  `s3_cached_present` shortcut was removed: `observe_task` now asks `s3_exists` first (a cached or fresh True ends it; real completions are still seen in the same pass) and goes to the exact-HEAD recheck only for a marker that is not True. Shadow isolation is unchanged.
  Tests: `tests/test_problem18.py` (stale cache, TTL, retry, non-404 transient, event text, timing line, parallel prepass, ledger reuse). No registered task's state was changed; nothing written to S3.
- 2026-12-10 ~21:00, **problem 18 (false "[outputs] Job succeeded but s43/_SUCCESS does not exist", hschweig-s23-23e-analysis-v3, 17:58:31)** and pass duration, one commit on `nrp-sizing-redesign`, not pushed.
  Root cause: a stale negative in the per-pass S3 cache. `s3_prepass` HEADs markers and gates once at pass start; the `collect` stage's gate names s43/_SUCCESS, which was 404 then (written 17:51:53), and the 404 stayed in `S3_PASS` for the
  whole 12-minute pass. A submit mid-pass dropped the Job snapshot, s43 then read as succeeded, and `s3_exists` returned the cached 404. s42/s44 passed because their markers existed at pass start. No endpoint/profile/path difference, no head errors in monitor.log.
  Fix: a cached missing is trusted 60 s (`S3_NEG_TTL_S`, timestamps in `S3_PASS_AT`); gates (`wait_only`) still accept it. `s3.s3_outputs_check`: exact HEADs bypassing the cache, 3 retries 20 s apart (`S3_RECHECK_GAP_S`, env `NRP_MONITOR_S3_RECHECK_GAP_S`); only 404 on all = `outputs` failure, anything else = infra retry (`s3_errors`, infra failure after 5 passes);
  the failure detail names endpoint, profile, bucket, key and HEAD result. Pass duration: `monitor.log` gets a `pass-ok` line per pass (total, tasks, 3 slowest steps, 3 slowest tasks); prepass HEADs run 8 in parallel; the fresh account-ledger read is reused for 30 s inside a pass until a create/delete/apply in that namespace.
  Timings (`nrp-monitor run --shadow` on a state copy, submits skipped): before 123-133 s (prepass 35-50 s, process_tasks 61-65 s), after 75 s (prepass 13 s, process_tasks 36 s). Real submits (~25 s each, two kubectl creates) are untouched. Tests: `tests/test_problem18.py` (18).
  Full suite: 1a22b83 = 1088 passed (clean export); first run with the fix 1104 passed, 2 failed (tests patching `s3_exists`), fixed; affected files re-run green.
- 2026-12-10 ~21:30, **problem 19 (util-restart shrank sizing canaries from download-phase numbers, then OOM: hschweig-nup-p3-waveforms, canary-tail / -standard / -large)**, one commit on `nrp-sizing-redesign`, not pushed.
  Why: the restart did not use means. `util.utilization_band_action` sized from `sizing.memory_low_evidence`: the Thanos RSS **peak** since submit, through `memory_sizing` (9dafb95). In the task's state the per-pod peaks were 0.24 GiB (tail: P + 300 MiB = 547Mi limit),
  0.84-1.06 GiB (standard 1287Mi, large 1387Mi): true peaks, but of the download phase at age 18 min (13-90 GB NWB files; page cache is not RSS), before extraction (0.8-1.5 GB RSS). The evidence itself said `ramp_up: True` (age < 30 min) and the restart ignored it; a pod with missing
  peaks (tail had one pod's peak of three) did not stop it either. Nothing floored the size, and a measuring Job was resized like any other. The "10m mean 2.0/4.0Gi" line in the report is the flag text, not the sizing input. The event said `cpu=None memory=None` because the log used the `cpu`/`mem` arguments, which the band path leaves empty (it passes `container_resources`).
  Built: (1) `sizing.memory_floor` = the memory rule on P = max(live RSS peak, every stored per-pod RSS peak, saved `memory.peak`, OOM floor), also the recorded size of an applied sizing record; `raise_to_floor` lifts a proposal, never lowers. memory.peak is a floor only (spec B2 still bans it as a sizing input).
  Applied in the band action (every container) and again as a guard in `utilization_restart` (`below_peak_floor`: refuses with the numbers; a coordinator `resize` / `coordinator_sized` is not checked). (2) Sizing canaries: `sizing.canary_exempt_plan` - single container, rule request <= 2,000,000,000 B and limit <= 2,400,000,000 B, `pod_exempt` on the result -> restart at 1 CPU / 2e9 B / limit 1 CPU / 2.4e9 B
  (review branch and, instead of the stop, at the stop branch); no fit, no peak evidence, several containers, or unreadable evidence -> no restart; the review branch wakes the coordinator with the numbers and "stage the download first (prestage Job) or stream inputs; see spec C3", the stop branch stops as before with the same text in the stop reason and a `stop note` event
  (a LOW stop of a non-exempt pod stays a stop; `canary_stop_plan` never raises, so evidence trouble cannot hold a stop back). (3) A stop of a stage declaring `input_bytes` >= 5 GB gets the hint (`util.large_input_hint`: likely the download phase, raise --ramp-seconds, prestage Job or stream inputs, spec C3). (4) `utilization restart stage S cpu=1156m/1387m memory=1156Mi/1387Mi (was cpu=1 memory=4Gi)` in the task event and the digest (`stage_jobs.resource_text`).
  Not done (proposals): refuse any memory *shrink* while `evidence.ramp_up` is true or peaks are missing for some pods (the incident's other half; it changes legacy behavior for every stage, so it is a decision); a stage-level `declared_peak_bytes` (none exists, "declared" is covered by the applied record only). Tests: `tests/test_problem19.py`; docs: references/utilization.md. No registered task's state was changed.
- 2026-12-10 ~22:00, **problem 20 (batch-size gate assumes work scales with item count: hschweig-nup-p3-waveforms, all 57 standard prod stages held "canary batch shorter than production (5 items per pod measured, 20 per production pod)")**, one commit on `nrp-sizing-redesign`, not pushed.
  Why: P3 pods are packed by bytes (about 50 GB raw NWB each, at most 20 recordings), so a pod has 5-20 items but the same bytes; the canary pods held about 50 GB each. The record shows runtime following bytes (s037 8 items 1869 s, s000 5 items 2056 s) and flat peak anon 0.93-1.09 GB (items run one at a time). The rule's intent (production never runs a larger unit of work than was measured) was met; the unit was wrong. Spec C6 now defines the rule and the option (coordinator choice, 2026-12-10).
  Built: `sizing.work_unit: "bytes"` (default `"items"`, behavior unchanged; other values refused at `task add` and held by the gate). With bytes, `sizing.check_batch_bytes` replaces the item comparison (still only for `short_run` records): production = largest `input_bytes`/`input_gb` among the stages sharing the record; canary = max of the canary stage's declaration (one number, or a list with one entry per index, length checked against the canary's pod count) or, if it declares none, the record rows' `input_bytes` (memory_peak.py does not record it today, so the stage declaration is the source); pass when canary >= production x 0.95 (`BYTES_TOLERANCE`). `items_per_pod` and item counts are not needed. Holds: production side missing ("production stage(s) X declare no input_bytes / input_gb"), canary side missing ("canary stage C declares no input_bytes / input_gb and the sizing record carries no input_bytes"), canary smaller ("canary batch smaller than production in bytes (20.0 GB at most per measuring pod, 50.0 GB per production pod, tolerance 5%)"). A record group must share one `work_unit`.
  Registry: `input_bytes`/`input_gb` may be a list (per index) on a stage; `declared_input_bytes` (ramp warning, download hint) uses the heaviest and also reads `input_gb` on drafts. `sizing-gate --stage-json` runs the same `prepare_submission`. Docs: spec C6, references/tasks.md, SKILL.md. Tests: `tests/test_problem20.py` (bytes pass and fail, 5% edge, heaviest production stage, record fallback, one-sided declarations, items default unchanged, per-index length, group work_unit, preview) and `test_tasks.py`. No registered task's state was changed; the tester adds the field to its own stages (production `sizing.work_unit` + `input_gb`; canary `input_gb`).
- 2026-12-10 ~23:00, **problem 21 (bytes mode had no way in for a registered task, and the preview dropped the canary's record: hschweig-nup-p3-waveforms, 57 prod-s* stages + canary-standard)**, one commit on `nrp-sizing-redesign`, not pushed.
  Why: (a) `task stage` took only --resumable/--done-s3/--exclude-node and `sizing-declare` only tier and process count, so `input_bytes`/`input_gb`/`sizing.work_unit` could only be added by hand-editing task.json (the tester refused, correctly). (b) In `sizing-gate --stage-json`, a draft with the id of the registered completed canary replaced it, so its state and record were gone and every production stage held "a completed measuring Job with a sizing record is required".
  Built: new `stage_sizing.py`, reached from `task stage` (the flags fit there: `sizing-declare` is about a canary's identity; work_unit lives in a production stage's `sizing` block). `task stage NAME STAGE --input-bytes N|N1,N2,..` / `--input-gb X|LIST` (positive numbers, list length = pod count for a measuring Job, stored as `input_bytes`), `--work-unit items|bytes` (production stages only), and `task stage NAME --from-task TASK.json` (copies only `input_bytes`/`input_gb` and `sizing.work_unit` for matching ids; unknown ids, bad values or a running/done stage with a different value refuse the whole file and apply nothing; unchanged values are skipped). process_count is not copied: `sizing-declare` changes only the canary's measured identity, never a production stage's, so there was nothing to loosen. Each change is one task_txn and one event (a bulk copy logs one). A running or done stage refuses; a done canary may take its bytes (not work_unit). A changed pending stage drops its `sizing_hold` text; the pass re-runs the gate on every pending stage anyway. Identity (tier, process count, code, images, canary, record) is untouched.
  Preview: `sizing.overlay_drafts`: a draft whose id matches a registered stage keeps the registered state, record and every other field; only `input_bytes`/`input_gb` and `sizing.work_unit`/`sizing.items_per_pod` come from the draft (the draft's manifest is still the one judged); a differing sizing.canary/record/input_tier/process_count is refused with "use another id". Docs: references/tasks.md (bytes section), SKILL.md. Tests: `tests/test_problem21.py` (commands, validation, bulk, refusals, overlay, and the tester's shape: 3-pod canary [49970060223, 49999919164, 49975754068] against bytes-mode prods, heaviest 49999844160, passes at >= 95% and holds below it). No registered task's state was changed.
  Tester runs, per task `hschweig-nup-p3-waveforms`: `nrp-monitor task stage hschweig-nup-p3-waveforms --from-task TASK.json` where TASK.json carries `input_bytes`/`input_gb` on every stage and `sizing.work_unit: "bytes"` on the production stages (or one stage at a time with the flags); then `nrp-monitor task sizing-gate hschweig-nup-p3-waveforms --stage-json TASK.json` to preview.
- 2026-12-10 ~23:30, **problem 22 (three small issues of 8c863c5: hschweig-nup-p3-waveforms, 58-65 stages)**, one commit on `nrp-sizing-redesign`, not pushed.
  (1) Stale note: `task stage --from-task` built its "N other stage(s) sharing this record still declare another work_unit" note inside the apply loop, so it named stages the same command had just changed. `stage_sizing.group_notes` now runs after every change is applied, from the final state: one note per record whose stages still disagree, naming only the stages that differ from the unit just set; none when the record agrees.
  (2) Draft manifests: in `sizing-gate` / `sizing-identity --stage-json`, a draft whose id matches a registered stage keeps the registered (pinned) manifest unless its own manifest parses to the same content (`sizing.overlay_draft`); one stderr line (stdout of `sizing-identity` is JSON) says how many stages kept theirs. Identity-field differences are still refused. A draft with a new id keeps its own manifest and is still held for pins.
  (3) Slow preview: profiled a synthetic 65-stage task (test fakes, no cluster, `cmd_sizing_gate`, own manifest file per stage): 5.54 s with an instant S3 fake, 4355 manifest parses (O(n^2): `prepare_submission` re-parses every pending sibling for every stage) and 65 reads of the sizing record. Each real S3 read is an `aws s3 cp` subprocess (about 1-2 s), which is where the 120 s went. After: 0.12 s, 66 parses, 1 record read, 1 ledger read. Mechanism: `sizing.preview_cache` (used by `cmd_sizing_gate` and `cmd_sizing_identity` only) caches parsed manifests by path and S3 JSON by uri for the length of one command; `registry_doc` hands out a private copy because `prepare_submission` edits it. The monitor's own passes are not cached (they always read the current file). Not changed: the ledger was already read once per command, and `group_stages` is still O(n^2) in cheap dict work (about 4000 lookups for 65 stages).
  Tests: `tests/test_problem22.py` (final-state note, partial note, single-stage note, unpinned draft keeps the pinned manifest, new id still held, same-content draft, identity refusal, 65-stage preview does one record read and one parse per manifest, no caching outside a preview). No registered task's state was changed.
- 2026-12-10 ~21:20, **problem 23 (OOM wake named the unsized limit, and no rule for the shared record after an OOM: hschweig-nup-p3-waveforms, prod-s007, record-sized pod req 1119Mi / lim 1342Mi)**, one commit on `nrp-sizing-redesign` (1e3969c), not pushed.
  (a) Why "4Gi": `task/pass_.classify` took the limit from `registry.manifest_mem` (the source manifest file; a record-sized stage is resized in the submitted copy only), and built the signature `oom@4Gi` and the wake text from it. The signature fed the OOM floor (4Gi x 1.3 = 5.2Gi), `same_signature`, the evidence (`memory_low_evidence`, live pods only) and the `task_fail` match against applied limits (never matched, so `oom_sizing` / `sizing_oom_pending` stayed unset). `tier0_oom` read the doc or `sizing_applied`, never the pod.
  Fix: `pod_evidence.snapshot` keeps each container's memory limit and request (`limits`, sticky, kept by `compact` for an OOM, shown in `report`); `synthetic_pods` rebuilds `spec.containers` from it; `submitted_limit` = pod (live spec or record) > `sizing_applied` > manifest file. Used by `classify` (OOM and exit 137), `tier0_oom` (killed container's limit wins; the reason prints the exact limit) and `memory_low_evidence` (recorded pods too). The floor and `oom_sizing` follow because they read the signature.
  (b) Before: nothing touched the S3 record or other stages. Per stage only: `task_fail` set `sizing_oom_pending` (when the limit matched), the next submit made it `sizing_stale`, and that stage's following submit held "record is stale". While the OOM failure was open `advance_task` returned early, so no pending stage of the task submitted. No record-level state, no digest line.
  After (spec C7, coordinator choice 2026-12-10): one OOM is stage-local (normal handling; stage events `sizing_oom_events`; one digest `sizing-remeasure` "needs re-measure"; siblings keep submitting while the failure is open, `sizing.stage_local_oom`). A second OOM among the record's stages (same stage again counts), or OOMs on more than 10% of them, holds the record's not-yet-started stages (`task["sizing_oom_holds"][digest]`, raised in `apply_sizing_record`; started stages untouched) and wakes the coordinator once via `ladder.check_record_oom` (stage, job, input bytes, peak vs limit). Ends with a re-measured record (new digest) or `task resume NAME --release-record-hold` (a plain resume keeps it; later OOMs count from the release, `sizing_oom_released`). Note: one OOM never trips it, so the 10% clause never fires before the second OOM; kept as stated (constants `OOM_HOLD_EVENTS`, `OOM_HOLD_FRACTION`). Open choice for Hunter: leave, or make it "3 OOMs or more than 10%".
  (c) `task resize` on a failed stage: "stage S is failed: resume the stage first (`task resume NAME`), then resize"; semantics unchanged.
  Tests: `tests/test_problem23.py` (19). Full suite 1172 passed (was 1153). Installed (commit 1e3969c), `nrp-monitor status` ok. No registered task's state was changed; the registered task's earlier `oom@4Gi` attempts/failure keep raising the floor to 5.2Gi for that stage until it is resumed or re-measured.

## Coordinator status, 2026-12-10 ~21:30
- **Installed:** 1e3969c (problems 1–23); full suite 1172 passed. Nothing pushed.
- **Gated fan-outs:**
  - hschweig-s21-production-v3 ran clean: 28/28 on the first attempt, 0 OOM, 0 restarts; peaks within 0.02% of the record.
  - hschweig-nup-p3-waveforms: standard and large are through the gate (bytes mode, exempt-sized). There was one OOM, on prod-s007 from a heavy recording; the tester resized it to 2e9 B. The tail canary was still running.
- **Open decisions for Hunter**, both recommended yes:
  1. Merge and push the redesign branch, plus the house-rule commits in braindance_proj and bd-condense.
  2. Refuse automatic memory shrinks while ramp_up is true or pods have no peak yet: the stop happens, then the coordinator is woken.
- **Waiting on:** David Parks' reply to the Slack DM (channel D0BSHPJBYA1); the tail-tier verdict; the nup-p3 fan-out summary.
- **Pending on David's answer:** the label and drift-alert wording for the bundled preflight (PR #1 is by an unknown author; treat it as unreviewed).
- **Testers:** pulse-code-reviews (6396469a…) and PULSE-long-forecast (01428ec1…). Testers must never delete Jobs by hand; they were reminded twice. If it happens again, propose a hook that blocks `kubectl delete job`.
