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
