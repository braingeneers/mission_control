# Operations and escalation

## One pass (every 5 minutes, no model unless a decision is needed)

- Submit stages whose `after` and `after_s3` conditions hold, while fewer than `max_concurrent_jobs` of the user's Jobs are
  unfinished (400 in the shared policy; a local override may lower it; utilization.md).
- Mark a stage done only when every `done_s3` object exists (exact `head-object`); an Indexed Job counts as succeeded
  only when all its completions are done. A Job that succeeded is called an `outputs` failure only after exact HEADs that
  bypass the pass cache answered 404 four times, 20 s apart; any other answer (403, 5xx, timeout) is an infra retry. The
  failure names the endpoint, bucket/key and HEAD result.
- Every pass writes one `pass-ok` line to monitor.log: total seconds, task count, the 3 slowest steps and the 3 slowest tasks.
- Save the last log lines and `kubectl describe` of each Job, then delete finished Jobs by name (only its own).
- Check utilization (see utilization.md).
- When a task finishes: record it, start the continuation (`on_done`, `followup`) if declared, otherwise list it in the
  digest as `no-continuation`. A task with no (or a thin) handoff is also listed, as `no-handoff` (see handoff.md).

## Account RED ALERT (NRP refusing new pods)

NRP's own verdict is the signal. About every 10 minutes the pass runs a server-side dry-run create of a tiny Job
(busybox `true`, cpu 100m / mem 64Mi, requests = limits; admission webhooks run, nothing is created). A denial with the
utilization/quota text, or any real submit refused that way, puts the account in RED ALERT (`red_alert.json` in the
state dir). While it lasts no task or chain submits anything (held submits show as `blocked`, `hold: red-alert`), and the
log says so every pass. Once per alert the monitor maps each pod outside NRP's bands to the task whose stage Job owns it,
wakes that task's coordinator chat (visible T3 turn where available), and sends the account owner "NRP RED ALERT" with every pod no
task owns (those are also listed in every woken chat). The wake demands action now: resize from a passing sizing record or delete low pods; a pod that is not yours goes to its real
owner through the owning coordinator chat. Only a passing dry-run clears the alert; held submits
then go out. The 10-minute-mean checks stay, to name suspects and warn early.

## Tier 0 rules (no model, before any agent)

Applied to a failed stage of an `auto` task before a fix agent is started. Each resubmit goes through the same checks as an agent's
(retry cap, class budget, GPU approval date, manifest rules); a rule that cannot decide, or whose resubmit is refused, leaves the
manifest untouched and hands the failure to the ladder below. Tier 0 resubmits are recorded with `by tier0` in the task's attempts and show "(Tier 0 rule)" in `task show`.

- **OOM**: the raise starts from the larger of the observed peak and the OOM limit (on a record-sized stage, the applied limit), times the bounded
  Tier 0 factor, rounded up. Without a true peak, a sample below half the OOM limit is unreliable: use twice that limit instead. With neither
  reading, leave sizing to the agents. The request keeps the limit within the shared `limit_to_request_tolerance` (20%). Once per stage; above
  `tier0_mem_cap_gi` (config.json, default 128) or a second OOM goes to the agents. A raise on a record-sized stage must keep the record's
  measured mean at or above 20% of the new request and needs ledger data; otherwise it is not applied and the failure escalates as spiky.
  A new OOM limit is recorded as `oom_sizing` and stays a minimum until a successful lower-size measurement supersedes it.
- **Known node fault** (pod status/conditions or the log tail of a single-pod Job show an Xid/uncorrectable ECC, no CUDA device,
  nvidia-container-cli, sandbox or volume-mount failure, NodeLost, ContainerStatusUnknown): the node is recorded in the account-wide
  quarantine (below) and the stage resubmitted with `kubernetes.io/hostname NotIn` node affinity. A vanished pod with empty/unavailable
  diagnostics uses historical Thanos `kube_pod_info` placement since submit; ambiguous multi-node results are left to the agents.
  The failed stage's own manifest copy gets the node excluded; quarantine entries go into each submitted copy only, so expiry frees the node for other stages. At most 3 nodes per
  stage; the same failure signature again goes to the agents. Naming the node is optional: a lost pod is resubmitted by the rule
  below whether or not a node is found.
- **Node fault from the pod's events** (class `infra`, signature `node-fault:<node>`, added 2026-12-10, problem 16): when no container
  reported an exit and the logs hold no traceback, `classify` first reads the events of the stage's pods BY POD NAME
  (`kubectl get events --field-selector involvedObject.kind=Pod,involvedObject.name=POD`, all event types; events outlive a pod by
  about an hour). The pods read are the live ones, the recorded ones, and the pod names in the Job's own `SuccessfulCreate` events
  ("Created pod: NAME", only those created since this attempt's submit), so a pod that no pass ever listed is still found; at most 8
  pods per failure. Mapped to a node fault: `UnexpectedAdmissionError`, `TaintManagerEviction`, `NodeNotReady`, `NodeLost`,
  `NodeUnreachable`, `NodeShutdown`, `Evicted` with a taint message, and any event whose message shows GPU lost / Xid / nvlink /
  device plugin / no CUDA device / uncorrectable ECC / nvidia-container-cli. `FailedScheduling` ("had untolerated taint") is a
  scheduling answer and is not a node fault. The earliest fault event is the cause; the fault `kind` is `gpu` when any of them is a GPU
  one (a GPU-lost admission failure followed by a taint eviction is `gpu`), else `node`. The node is the pod's own when recorded, else
  the event's `source.host`, else the scheduler's "assigned NS/POD to NODE", so the detail never says "node ?" while the events name
  it; the pod's record is filled in too. The saved failure log's evidence section carries each pod's events and a
  `node-fault: kind=... reason=... node=...` line. A fault with no node anywhere is `node-fault:?` and always goes up (nothing to
  exclude). A real exit code or traceback still wins: this is only for pods whose container reported nothing.
  - **Recovery (mode `auto` only):** the Tier 0 rule excludes the node in the stage's manifest copy (`NotIn` affinity), `do_submit`
    deletes our own failed Job after its logs and evidence are saved (the existing own-Job deletion path), and resubmits. It counts as
    an infra retry against the stage and task budgets. At most 2 such node-fault retries per stage (`NODE_FAULT_RETRY_MAX`), at most 3
    excluded nodes per stage, and a repeat on a node already excluded goes up; the next failure then goes to the agents / coordinator.
    Each recovery is a task event ("node fault on NODE (...) -> node excluded, failed Job replaced") and a `retry` digest line.
  - **Watch-mode tasks do not recover by themselves.** They go to their owner as before, with the correct classification and the
    events in the saved log, and their node still joins the account quarantine, so their next resubmit stays off it.
  - **Account-wide quarantine:** every confirmed node fault, whatever the task's mode, adds the node to `bad-nodes.json` (24 hours
    after the last fault, refreshed by new faults; the same fault never refreshes twice). Each entry has a `kind`: `gpu` (GPU lost, Xid,
    device plugin) or `node` (NotReady, taint eviction, sandbox failures; an entry without a kind counts as `node`). Every submit or
    resubmit in any task adds a `NotIn` exclusion for the live entries to the monitor's copy only (running Jobs are untouched); a CPU-only
    stage skips `gpu` entries, a GPU stage applies both. A node-level fault widens a `gpu` entry to `node`; it is never narrowed. At most
    10 live entries (`BAD_NODES_MAX`): a new node past that drops the entry with the oldest fault, and says so in its digest line. Each
    new entry writes one `node-quarantine` digest line; `nrp-monitor status` and the digest list every entry with its expiry and kind.
- **Lost pod** (class `infra`, signature `lost-pod`): the Job failed, no init or main container reported an exit code and the logs hold no
  traceback, so our code did not fail. One general test instead of a list of Kubernetes reasons: node loss, NotReady/taint evictions,
  preemption, drains and deleted pods all land here. The stage is resubmitted unchanged (the shared bad-node list still applies) up to
  its per-stage infra budget (2); a repeat on the same stage is allowed within that budget. Added 2026-11-13 after HIPPIE shards 20 and 30
  lost their nodes, could not be placed on one node, were filed `unknown` and used up a task-wide budget.
  **Pod evidence (2026-12-10):** pods vanish with their exit codes, so every pass records, per pod of a watched stage, from the Job pod
  listing the pass already reads (no per-pod call): node, pod-level `reason`/`message` (where `Evicted` shows up), each container's
  `terminated` / `lastState.terminated` (reason, exit code, finishedAt) and, when a pod looks unhealthy, its events (all types, read by
  pod name, retried on later passes up to 3 times even when the listing did not change). Problem 10 missed the lost pods because it read
  only Warning events (TaintManagerEviction is Normal), only for a pod that was listed unhealthy, and stopped once the listing no longer
  changed; a pod gone before the next pass left no record at all. It lives in the stage's `pod_evidence` (at most 60 pods; earlier attempts are compacted to node + outcome) and
  is appended to the saved failure log as "recorded pod evidence" (format below). When the pod is gone, `classify` reads the record: recorded
  `OOMKilled` or `Evicted` are `resources`; no exit code and the pod vanished, or its node NotReady, is `lost-pod` with the detail
  "node lost: ..."; nothing recorded and the pod still listed is `lost-pod` with "unknown: ...". Same retry budget either way.
- **Transient read errors** (class `infra`, signature `transient:...`): the last traceback chain is searched, not only its last line,
  because a child-process wrapper (`CalledProcessError`) hides the cause. S3/TLS read errors (`DECRYPTION_FAILED_OR_BAD_RECORD_MAC`,
  `UNEXPECTED_EOF_WHILE_READING`), connection resets, `IncompleteRead` and read timeouts are infra; certificate errors stay `code`, and
  an earlier handled transient does not hide a real error in the final chain.
- **Long Pending** (no container started 30 minutes after submit): the scheduler's PodScheduled message is recorded once in the
  task events and the digest (`pending`), again when it changes or after 6 hours, with the node restrictions of our own manifest
  (for example a GPU allow-list) when the message blames affinity/selector. Read-only: nothing is resubmitted or extended.
- **Finished Jobs** are deleted only after every `done_s3` marker is verified by an exact `head-object`; a succeeded Job whose marker is
  missing is kept (class `outputs`) for diagnosis.
- **S3 exact-HEAD recheck** (problem 18, 2026-12-10): a stage whose Job succeeded is never failed on the pass cache. A marker not already
  known to exist gets an exact `head-object` that bypasses the cache (a cached "missing" is trusted only 60 s, `S3_NEG_TTL_S`), then
  3 more 20 s apart (`S3_RECHECK_N`, `S3_RECHECK_GAP_S`). Only a definite 404 on every attempt is class `outputs`; 403, 5xx, timeout or
  network is an infra retry. The failure event and saved log name the endpoint, profile, bucket/key and the exact HEAD result.
- **Per-pass timing line**: each pass writes one `pass-ok <total>s tasks=<n>; slowest steps: <3 steps with seconds>; slowest tasks: <3 tasks
  with seconds>` line to monitor.log (the steps are the pass-loop stages: `s3_prepass`, `process_red_alert`, `process_tasks`, ...).
  Use it first when a pass outlasts the 300 s launchd interval. Prepass HEADs run in parallel threads and a fresh sizing-ledger read is
  reused for 30 s inside a pass.

## Escalation ladder

A failure is handled by the cheapest thing that can fix it; a person hears about it only after that has failed, with one
Slack DM. The triage judge reviews, the fixer changes work, a fresh deputy tries bounded recovery, and the chat that owns the work helps if the deputy cannot. Only that chat decides
the owner is needed.

### Tasks (v3)

0. **Tier 0, script rules, no model.** Task-scoped coordinator decisions are checked first, then classification, success markers, utilization, and the timeout rules below.
1. **Tier 1, triage judge** (agent tier `triage`, read-only `nrp-task show|logs|describe|util|s3`). Runs once per failure when a
   benign answer is possible: the Job is still running, pending or finished, or the class is `unknown`/`slow`. A plain terminal failure
   the rules already classified (OOM, traceback, image pull) skips straight to Tier 2. Running utilization flags instead use a separate observation event and always start with the judge; they never fail the stage. Menu: `CLOSE: why`, `ESCALATE: evidence` (anything else counts as
   ESCALATE). CLOSE closes the event: the failure is cleared, the stage goes back to running (or done when its
   outputs exist), the task's events and the digest (`triage-closed`) record it, no retry is used and nobody is notified. The script
   refuses to close it when the Job is dead and the outputs are missing; the event then goes on to Tier 2.
2. **Tier 2, fixer** (agent tier `task`, `templates/task_agent.md`; it sees Tier 1's text). Fixes and resubmits within the retry
   budget. It reports STOPPED when it is not confident, needs a scientific or design choice, or its waiver is refused. A failure that
   repeats after a fix of its own, or a used-up retry budget, skips triage/fixer and goes to the deputy before Tier 3.
- **Deputy, before Tier 3** (agent tier `deputy`, Claude Sonnet by default). One fresh run per task/failure fingerprint and retry generation. It sees goal, approval, the copied plan section when present, handoff, decisions, attempts and saved log paths. It may record/apply task decisions, edit unfinished manifests using measured resources or routine environment repairs, make only the code fixes allowed to the fixer, and resubmit within existing class budgets. `nrp-task retry-cap N` may raise the task cap only up to `max(4, ceil(stages/4))`. It cannot change scientific thresholds, checks, selection or method, act on another task, cancel the task or contact the owner. `RESOLVED` is accepted only when task state proves recovery (or a decision passes script checks); `ESCALATE` supplies a coordinator brief of at most 120 words. Errors, timeouts and unavailable runners escalate. Set `"deputy_enabled": false` in owner `config.json` to restore the earlier path.
3. **Tier 3, the task's coordinator chat.** The task becomes `WITH_COORDINATOR` (not `NEEDS_OWNER`) and the monitor sends an
   `escalation` event through the task's wake route (session resume, T3 CLI or configured webhook, also used for completion wakes) whose
   `summary` leads with the deputy brief when present, then names the fingerprint, task, event and pointers (`task show`, saved logs, the handoff's Fix log). The chat then runs one of:
   `nrp-monitor task resume NAME --note TEXT` (hand back: the failed stage is resubmitted, budgets restart), `task cancel NAME` (also deletes the task's live Jobs), or,
   only when the owner is truly needed, `task needs-owner NAME --reason TEXT` (sets `NEEDS_OWNER` and sends the one DM).
   Nothing is lost silently: with no wake target configured for the task, a wake that fails delivery 6 passes in a row (about 30 minutes),
   or a delivered wake nobody answers for 24 hours, falls back to `NEEDS_OWNER` with that reason. Watch-only failures go to the coordinator first, without automatic fixes. GPU approval
   expiry and a 6-hour utilization block still go straight to the owner.

Tier backends are the `tiers` entries `triage` (Tier 1), `task` (Tier 2), and `deputy` of `agents.json`. Setup chooses the first two and optionally accepts `--deputy`; deputy defaults to Claude Sonnet and uses the same backend/model/limits schema (agents.md). Tier 3 uses no model: it wakes the chat that already
has the context.

### Waking the coordinator chat (any harness)

The task's `origin` says how to reach its chat: `harness` t3 (thread link, or configured webhook relay), `claude` (a Claude Code session id) or
`codex` (a Codex session id), plus the session's `cwd`. Register with `--origin-harness claude|codex [--origin-session ID] [--origin-cwd DIR]`
(without `--origin-session` the id is read from `CLAUDE_CODE_SESSION_ID` / `CODEX_THREAD_ID` of the shell that runs the command, only when the
harness is named; a delegated child session gets a warning) or `nrp-monitor origin task NAME --harness ... --session ... --evidence ...`.
When the origin has both a T3 thread link and a claude/codex session (a chat run inside T3), the wake goes to the T3 thread with
`t3 thread send THREAD -`: a visible turn in that chat, with the chat's normal tools, so it can finish the fix (Hunter 2026-11-16: headless
resumes never show in T3, so a NEEDS YOU sat unseen). If T3 is not running, it falls back to the headless resume below, and a headless reply
that starts with "NEEDS YOU:" is pushed to the owner at once (it is invisible in T3).
For a closed session, for `claude` the monitor runs `claude -p --resume ID` in the chat's directory, for `codex` `codex exec resume
ID -` (prompt on stdin), so the wake lands in that chat's history. The Claude wake may run `nrp-monitor task show|resume|cancel|needs-owner`,
`decide`, `wake-review`, `inbox`, `digest` and `status`, plus what it needs to fix what it finds: `nrp-task` with NRP_TASK set to the woken task,
Read in the state dir, Edit/Write in its `tasks/` and `plans/` and in the chat's own repo, a few git commands (commit, push origin main),
Grep/Glob and PushNotification. No arbitrary shell, kubectl or aws. A wake that still cannot finish puts "NEEDS YOU:" at the top of its
reply; the monitor DMs the owner that line. Before Claude resume, the monitor checks for a running process naming the session or
transcript activity within five minutes. An open/recent session is deferred, never reported
as delivered, because headless resume can fork an unseen sibling. Uncertain process inspection
also defers. These deferrals count toward `WAKE_MAX_TRIES` exactly like a failed webhook (an escalation falls back to
`NEEDS_OWNER`; a done/failure wake is dropped with a digest `fault` line).

T3 origins can use `origin.link: "t3-thread://v2/ENV/THREAD"` (angle brackets around the link are accepted).
A configured `<state>/webhooks/<task>` remains the preferred T3 route. Otherwise the monitor sends the wake text
on stdin to `t3 thread send THREAD -`. It selects `NRP_MONITOR_T3_BIN`, then `~/.t3/bin/t3`, then `t3` on PATH.
Missing binaries, nonzero exits, timeouts and an unavailable server count as unavailable delivery: retry up to
`WAKE_MAX_TRIES` (six passes), then fall back to NEEDS_OWNER for an escalation. No new thread is created.
Claude and Codex origins still resume their recorded sessions. Plan-step completion keeps one aggregate wake per step.

#### T3 inbox

`t3 thread send` can only queue a new turn behind the running one. A chat that stayed busy for 6.6 hours collected 19 messages, most of them
out of date when read. Inbox mode replaces them with one pending pointer message, the **bell**. Settings in `<state>/config.json`:

| Key | Default | Meaning |
|---|---|---|
| `t3_delivery` | `"direct"` | `"inbox"` turns it on; any other value means direct |
| `t3_inbox_threads` | all T3 threads | a list of thread ids limits inbox mode to them |
| `inbox_owner_dm` | off | `{"enabled": true}` sends the owner one DM per urgent alert still unread after 10 min (`gpu_warning`, `red_alert`), 15 (`util_nrp`, `gpu_stop`) or 60 (`escalation`); a number under the same key changes one delay |

- **Storage:** `<state>/inbox/<hash of the thread id>.json`, one lock per thread. An alert leaves the task's outbox only after the inbox holds
  it. A damaged file is reported in `monitor.log` and never overwritten; new alerts then wait in the task. Closed alerts move to
  `*.closed.jsonl` after 30 days. Open alerts follow a task whose origin moves to another chat.
- **States:** `unread`, `read`, `closed`. `coordinator_result` in `costs.jsonl` is written at the first read, not when T3 accepts the bell.
- **Bell:** none is sent while an earlier one still waits in T3's queue. A bell that was cancelled or ignored is repeated only once the
  thread is idle, after 10 minutes, then 20, 40, up to 6 hours. If T3 cannot say whether the thread is idle, it is repeated after 6 hours.
  A send that timed out counts as sent.
- **T3 down:** the bell is retried every pass and alerts stay unread. The existing owner routes still apply: a GPU alarm at once, an
  escalation as `NEEDS_OWNER` after six failed passes. A chat with a recorded Claude or Codex session gets the bell by headless resume.
- **What closes an alert at read time:** its pod is gone or replaced; its task was cancelled or finished; the escalation was resolved or
  replaced by a newer one; NRP accepts pods again; its plan was closed. A completion stays open until `ack`. A failed check closes nothing.
- **Urgent during a running turn:** the `nrp-inbox-hook` agent hook ([install](install.md#inbox-hook)) names unread urgent alerts after a tool
  call, every 10 minutes until read; routine ones at most hourly. It cannot interrupt one long tool call. Only the owner DM covers that.
- **Rollback:** set `t3_delivery` back to `"direct"`. New alerts are sent one by one again, and bells continue until unread alerts are read.

**What wakes the chat:** (1) once when a plan step finishes (several tasks of one step send one wake, from the last task to finish, naming
all of them); (2) as a last resort, once per escalation, when Tier 0/1/2 could not fix a failure (`escalation`); (3) a watch-only task's final
failure. A failure that is still going up the ladder no longer sends its own `failure` wake (v2 woke the chat at the failure and again at
escalation). Per-Job callback Secrets do not exist: the monitor sends every wake. Escalations are per task (a step's sibling tasks that fail
separately each escalate). If the last waiting sibling of a step is cancelled, the finished ones never send the step wake (known-issues.md).
The registering agent's handoff must say all this (SKILL.md step 7); `task add` prints the text to write and warns about a handoff that never
mentions it.

### Deadline timeouts (Tier 0, tasks)

`activeDeadlineSeconds` counts from the Job's start, Pending time included. Each pass, for a running stage's Job:
- **Credit queue time.** Once the pod has started after waiting Pending 10 minutes or more, the Job's deadline is patched in place to
  the original plus the wait (once).
- **Pending near the deadline** (under max(20% of the deadline, 15 min), at most 1 hour): kept alive in place to elapsed + original,
  up to 8 times, unless the pod is stuck on an image or config error.
- **Progressing near the deadline:** when the Job's log tail changed between two passes, the deadline is extended in place by the
  original, at most 2 times. A Job whose log did not advance is left to expire (an event says so).
- **Already dead (`slow`) and the stage resumes by skipping finished items** (`resumable: true` on the stage, or `--skip-existing` /
  `--resume` in its manifest command; nothing else is assumed): resubmitted once with 2x the deadline, silently.
- Anything else enters the ladder at Tier 1. A timeout never pages the owner directly; a second timeout of the same stage is a repeat
  after a fix, so it goes to Tier 3.

### Legacy jobs (`add`) and the person step

1. **No model.** The script classifies the failure (resources, util, code, queue, infra, outputs, slow) and handles
   routine events.
2. **Cheap triage.** For a registered Job with a resume file, one read-only agent looks first and returns a result or
   `ESCALATE` with evidence.
3. **Repair.** Up to two repair attempts for a legacy job follow-up (the ladder is configurable: agents.md). A task's Tier 2 agent has a
   task-wide retry cap (`max_retries`, default `max(4, ceil(stages/4))`; explicit values win) and class budgets, all per stage (resources 3, code 3, util 3, infra 2, queue 2, outputs 1, unknown 1). The task-wide guard is the cap plus the systemic rule: the same code/unknown/outputs signature on max(3, 10% of stages) distinct stages goes up the ladder as one bug. Environment classes (infra, resources, queue) never count toward it. Code fixes are committed on `monitor/<task>`. The agent's prompt
   carries the task's handoff, and its `HANDOFF_ENTRY:` block is appended to the handoff's Fix log (handoff.md).
   A single bad item is skipped and logged; a pattern (more than 5% of items, by default; the `skip_limit_fraction`
   setting, install.md) goes to a person.
   A util fix agent that finds the Job healthy may answer `UTIL_OK: evidence` instead of a stop (a **util waiver**,
   utilization.md): the script accepts it only for a flag from the lab floor alone, on a Job that still runs, at most 3
   times per task; otherwise it is the stop below.
4. **A person.** The task becomes `NEEDS_OWNER` (tasks stored under the earlier name `NEEDS_HUNTER` are read as this) and the owner gets
   one DM. For a task that is: when its coordinator chat runs `task needs-owner`, when Tier 3 cannot reach the chat (above), for a
   GPU approval expiry, or a 6-hour utilization block. For a legacy job: when the follow-up ladder is used up.
   `nrp-monitor task resume NAME` continues after they decide.

An accepted util waiver sends no DM, uses no retry and adds a `util-waived` line to the digest. Retries are silent. When no agent can
run (every runner is out of usage), the work waits without using a retry and the owner gets one DM saying so.

## Saved failure-log archive (format 2)

Every failed stage's Job is saved before it is deleted, as `<task dir>/logs/<job>-a<attempt>.txt`. Line 1 is always
`nrp-monitor-archive-format: 2`. Format 1 is every archive saved before that line existed (three sections, no version line); format 2
added the evidence section (problem 10) and the version line (problem 17, 2026-12-10). After the version line come two `#` comment lines
(task, stage, Job, attempt, saved time, reason), then the sections, in this order:

1. `## logs (last 300 lines)`: `kubectl logs job/JOB --all-containers --tail=300`, or `(kubectl failed rc=N: ...)` when the pod is gone.
2. `## describe job`
3. `## describe pods`
4. `## recorded pod evidence (captured by the monitor while the pods existed)`: present only when something was recorded. One line per
   pod (`node=`, `phase=`, `attempt=`, pod `reason`/`message`, per-container `terminated` details), then indented `node-fault:` and
   `event:` lines. Events and node faults (problem 16) live here; they are not a section of their own.

**Consumers must ignore sections they do not know** and must not assume exactly three. Anything that changes the section list or order
bumps the number (a new section is format 3). The whole file is cut to its last 120000 characters, but never the version line. An older
archive that gains the evidence section after the fact is rewritten with the version line added.

## The digest

Everything routine is silent. `nrp-monitor digest --hours N` lists events, what needs a person, plans waiting, tasks with
no continuation, and a warning when the notification token is near expiry. `nrp-monitor status` shows scheduler heartbeat
age (exit 3 when stale while work is active), tasks that need the owner, tasks waiting on their coordinator chat, and runners out of usage.
The digest has a "With the coordinator chat, owner not notified" section next to "Needs the owner".

## Completion continuation (`on_done`)

When a task with `on_done` finishes, one continue agent reads the outputs and the plan, checks the step's "done when",
and registers the next approved step as a new task (which carries its own `on_done`). It cannot pass the plan's approved
range, a named stop, or the files the plan lets it touch. Night code goes on a branch for review, never to main.

Terminal Job replacement is separate from normal successful-stage cleanup: an explicitly
resumed/retried stage saves diagnostics, deletes its old Failed/Complete Job and submits again.
Running/pending Jobs are never deleted by the submit path; unknown status fails closed.

## Cost and wake evidence

Each new agent run, rule/decision resolution, coordinator wake queue event and owner notification appends a JSON line to `<state>/costs.jsonl`. Rows include task/stage, kind, tier, runner/model, outcome, fingerprint when relevant, USD cost and runner usage (null when unreported). Claude structured usage is retained; Gemini stats and Codex's reported token total are retained when available. No prices or token counts are invented. Reported Claude coordinator-session consumption is appended as a linked `coordinator_result` delivery event; coordinator routes that do not return usage have null cost. A wake is counted when queued, once per event id, rather than on every delivery retry; delivery success/failure remains in task events.

After handling a wake, run `nrp-monitor wake-review TASK --event EVENT_ID --by rule|agent|coordinator --why TEXT` (`inbox ack` records the same). This records who should have handled that wake. Without `--event` it applies to the task's only unreviewed wake, and is refused when there are several. Later reviews of the same wake supersede earlier reviews in the report while preserving the ledger history. `nrp-monitor costs --days 7 [--task NAME]` prints wakes per task/kind, recorded resolution percentages by tier, reported agent costs per tier/model and wake-review counts per intended handler/reason. Unreviewed wakes cannot be called avoidable from this evidence alone. Resolution percentages describe recorded recovery events, not eventual scientific correctness.

Completion wakes retain their existing behavior in this batch. Their volume is measured, not grouped or suppressed. Historical logs do not contain enough usage to reconstruct total coordinator-chat cost.

Baseline snapshot, 2026-11-12 at 22:34 UTC (read-only, UTC date in existing logs): 35 delivered wakes across four origin chats, comprising 19 escalations and 16 completions. Per anonymized origin: A 16 escalation + 2 done; B 0 + 2; C 3 + 2; D 0 + 10. `digest.log` records 20 escalation queues (A 17, C 3), versus 19 deliveries in `monitor.log`; one queued escalation had no delivery recorded at the snapshot. Task event rings keep only 80 entries, so aggregate counts use the append-only logs, mapped to current task origin metadata. Counts reflect the snapshot, not an immutable full-day total; no historical costs or avoidable-wake judgments are inferred. No historical events were imported into the new ledger.

### Utilization patch P (2026-11-18)

Before submit, required nodeSelector and nodeAffinity terms (including GPU product) must match
at least one schedulable node. Zero matches records `unschedulable` and routes directly to the
coordinator with no retry. Node reads are cached once per pass; read errors preserve normal submit.
Watch-only failures now wake the coordinator first; the owner hears only on `task needs-owner`
or unavailable coordinator delivery. NRP band safety stops are the explicit exception.

Use `task resize NAME [--stage S] [--cpu X] [--mem Y]` or `task restart NAME [--stage S]`
for replacement without a failure, retry budget or owner notice (also in scoped `nrp-task`).
These save logs, cancel old queued wakes and submit on the next pass. NRP band violations
resize/restart resumable work; otherwise they wake its coordinator with measured sizing and
stop the registered Job after `nrp_violation_grace_minutes` (config.json; default 30), or at
three namespace violators with the default four-pod account threshold. Logs/S3 outputs survive.
See utilization.md for measurement fallback and spiky-job handling. This supersedes the older
“observations never hold a task” guidance for NRP bands.
