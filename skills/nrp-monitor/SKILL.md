---
name: nrp-monitor
description: Supervise approved Kubernetes batch jobs submitted directly to NRP Nautilus. Register jobs with exact S3 success markers for unattended execution, utilization checks, bounded retries, and coordinator wake-up. For hosted Workflows runs and Recipes, use workflow-authoring.
---

# NRP Monitor

Formerly `nrp-watchdog`: the quiet shim and old environment variables remain supported; installation migrates state and launchd to the new name.

The `nrp-cluster` skill covers how to build and submit NRP Jobs. This skill covers what happens **after the user
approves the work**: nobody polls. The session registers a **task**, returns, and a scheduled pass on the user's
machine does the waiting. Agents start only when a decision is needed, cheapest first, and the person hears about it
only after that has failed.

Installing this skill authorizes nothing by itself. It does not install the scheduler, change settings, submit Jobs or
send messages. Do those only as the user asks, following the procedures below.

## When to use it

For a Workflows portal run or Recipe on NRP, use `workflow-authoring` and its
bundled run waiter. Nextflow owns the worker Jobs and retries for that run.

- The user has approved direct NRP work (a Job or a staged pipeline) and it will run longer than a short wait.
- Several stages depend on each other, or a stage should start only when another task's output exists.
- Work must continue overnight, and a finished stage should lead to the next approved step or to analysis.
- The user wants resources and utilization held to the NRP Cluster skill's numbers without watching.

For a short wait inside one session, use one background wait and do not register anything. Never poll in the foreground
and never start an agent whose only job is to wait.

## Main chat

At session start, `nrp-monitor status --quiet` shows global notices (excluded nodes, tasks that need the owner,
runners out of usage) only in the one main chat. Every other chat sees only its own items, plus the scheduler
warning and "NO runner left" everywhere. Everything is also in `nrp-monitor digest`. Set it with
`nrp-monitor main-chat --here` (or `--link t3-thread://... [--title T]`), show it with no options, remove it with
`--clear`. It moves to the new chat when `task origin ... --replace` moves the main chat's work.

## Procedure

1. **Check the monitor exists and is alive.** Run `nrp-monitor status` without `--quiet`. Verify a fresh
   heartbeat on the intended scheduler host and confirm the coordinator wake route before registering work.
   With no registered tasks, status can exit 0 and print `ok: heartbeat none` or show a stale heartbeat.
   If the heartbeat is missing or stale, keep a single yielding read-only Kubernetes wait attached to the Job
   in the current session. The bundled scheduler installer uses macOS launchd. Read [install](references/install.md)
   and ask before installing a persistent scheduler.
2. **Follow `nrp-cluster` first** (manifest rules, sizing, GPU approval, deadlines). The monitor refuses a manifest
   that breaks the Job rules but does not replace judging the resources. Code reaches the Job through the image or an S3
   Git-backed tarball made by `nrp-task ship`. The Job uses `NRP_CODE_URI` and `NRP_CODE_SHA256` to fetch and verify
   the disposable cache object (see [Shipping code](references/tasks.md#shipping-code)). ConfigMaps live in NRP's shared
   etcd and code ConfigMaps got pod creation blocked in `braingeneers` on 2026-11-24.
3. **Write `TASK.json`** from [tasks](references/tasks.md): the user's approval in their own words with the date, one
   stage per Job, and for each stage the exact S3 object that exists only when the stage succeeded (`done_s3`).
   Put what a fresh agent needs in `notes` (4 KB).
4. **Declare what happens when it finishes.** By default the monitor wakes this chat when the task is done. One of:
   - `on_done` (a plan step): wakes this chat to check the step's "done when" and continue. It never passes the approved
     range or a named stop, so use it even when a stop for the owner comes next.
   - `followup`: a one-shot read-only report.
   - `digest_only`: **turns off the completion wake**, so the result goes only to the daily digest. Use it only when nobody
     needs to look at the result. If checks, a report to the owner, or a named stop come next, it is not digest-only.
   Before handing back, verify the saved continuation and that its executor is available, including quota and authentication.
   An origin link identifies the chat. Verify the configured completion route can resume it for pending review or delivery.
5. **Record the origin** (required: `task add` refuses a task without it): the chat or ticket the work came from (`origin.title`,
   `origin.link`, or `--origin-title/--origin-link`) and where it runs, so the monitor wakes that same chat and never a new thread:
   `--origin-harness claude|codex` (the session id is read from `CLAUDE_CODE_SESSION_ID` / `CODEX_THREAD_ID`, or pass `--origin-session`),
   or `t3` with its `t3-thread://v2/ENV/THREAD` link (a configured webhook takes priority) (operations.md, "Waking the coordinator chat").
6. **Register and verify**: `nrp-monitor task add TASK.json`, then `nrp-monitor task show NAME` and
   `nrp-monitor status`. Report what is registered and what will and will not resume on its own.
7. **Write the handoff before you return.** Once the monitor is started, copy `scripts/templates/handoff.md` and fill
   its `## Registrar` section for the agents that will take over later: what is being done and why, what each stage
   produces, what to check when it finishes and when it fails, decisions already made, what NOT to do, where the code
   and outputs are (worked example in [handoff](references/handoff.md)). **Also write who handles failures:** the monitor's
   subagents (Tier 1 triage, Tier 2 fixer) handle failures and fixes; the main chat is woken only as a last resort, after them; the owner only
   after the chat decides the owner is needed (`nrp-monitor task needs-owner`). `task add` prints this reminder and warns about a handoff that does not say it. Attach it with
   `nrp-monitor task handoff NAME FILE` (or name it in the task's `handoff` field before `task add`), then confirm
   `nrp-monitor task show NAME` prints `handoff: accepted`. A task without one only gets a warning, and its fix and
   continue agents start with nothing but the task fields.
8. **Return.** Do not wait. Later: `nrp-monitor digest --hours 6` shows what happened and what needs a person.
   - **Never keep the turn open for a registered Job:** no foreground command that watches a task file, a log or `kubectl`, and no
     listener left in the background. T3 starts a queued message only when the running turn ends.
   - **When only NRP work is left, pause any active goal (`/goal`) and end the turn.** A goal restarts the chat inside the same turn, so
     monitor messages can wait for hours even with no listener open. Resume the goal when an alert gives it work. If you cannot pause it,
     say so in one line and ask the owner to.
   - While other work continues, read `nrp-monitor inbox` at each natural break.

If a Job already belongs to a chain, feeder or earlier registration, inspect that first and do not register a second
submitter.

## What the monitor does on its own

- Submits stages whose conditions hold (`after`, `after_s3`), checks success with an exact S3 `head-object` per key
  (never a prefix listing), saves logs, deletes only its own finished Jobs after the markers are verified.
- Before any resubmit, a same-name Job that is Failed or Complete and provably the stage's own (monitor owner label, or recorded as submitted by the monitor)
  is deleted by the monitor after its logs and pod evidence are saved; the deletion is a task event. A Job that is running, pending, state-unknown or not provably
  ours is never deleted: the stage stays `pending` with the reason `waiting: Job NAME still exists (STATE)` in `task show` (`pending because: ...`) and `status`.
  A wait that passes 2 hours wakes the coordinator chat once (the normal Tier 3 wake; the wait itself has no other limit).
  `nrp-monitor task cancel NAME` deletes the task's live Jobs itself (logs saved first; exit 1 and the reason when one is refused; `--keep-jobs` keeps them). Never `kubectl delete` a Job by hand.
  Do not delete Jobs by hand to unstick a resume; read `task show` first. A held task (WITH_COORDINATOR / NEEDS_OWNER) or an open failure submits nothing, and `task show` says so.
- Applies fixed Tier 0 rules before any agent: OOM resubmit using cgroup true peak when available, otherwise sampled peak, with a 2x OOM-limit backstop for unreliable low samples, exclusion of a node with a known fault (including a node fault read from the pod's events by name: UnexpectedAdmissionError, TaintManagerEviction, NodeNotReady, GPU lost; `auto` tasks only, at most 2 per stage, and every confirmed node joins the account-wide 24 h quarantine, cap 10, GPU-lost entries skipped by CPU stages), an unchanged resubmit of a lost pod (no exit code and no traceback from our container: the environment failed, not our code), and the
  scheduler's reason for a long Pending; see [operations](references/operations.md).
  An OOM raise can move a pod above the small-pod exemption, after which band checks judge (and may stop) its
  low-CPU start-up; when that repeats, have the coordinator fix the memory spike and return to the exempt size.
  Several I/O-heavy pods in start-up at once can trip the account-wide violating-pod stop; stagger their submits.
- Budgets every failure class per stage within the task-wide cap; the same code/unknown/outputs signature on 3 stages (or 10% of a fan-out) is treated as one systemic bug and goes up the ladder. After a successful resource change,
  raises compatible siblings' manifest resources when explicitly grouped; see [tasks](references/tasks.md).
- Checks utilization with `nrp-util-check`. The shared numbers (GPU floor, job cap) are the `nrp-cluster` skill's own, in its
  `references/utilization-policy.json`; a person may add stricter local rules in an optional override; see
  [utilization](references/utilization.md).
- **GPU floor.** A measured GPU flag at or after GPU container ramp-up (10 minutes by default, configurable up to 20) makes the
  monitor save logs and descriptions, delete the owned Job even in watch mode, fail the stage as util/gpu, and wake the
  coordinator once to redesign it. During ramp-up the monitor records one event per pod. Flags without a measured DCGM
  reading stay in utilization review and cannot authorize deletion. The stop bypasses the judge, fixer and waiver, and
  submission refuses the same manifest and shipped code. The 1 h warning and 90 min auto-delete remain backstops for Jobs
  that alternate CPU and GPU phases.
- When NRP refuses a submit for utilization ("resources utilization is too low"), the task goes `blocked`; the first time, the script checks every
  Running pod in the namespace (not only ours) with `nrp-util-check`, records the pods outside the bands with their owners and usage on the task,
  and wakes the coordinator chat once (fix our own, ask the owner before touching others'). It does not retry in a loop: it re-checks every ~10 minutes
  and re-applies only when the offender set changes or empties; a block the check cannot explain is re-applied each pass and goes to the owner after 6 hours.
- Handles a failure at the cheapest level that can fix it (script rules, a triage judge, a fixer, a bounded fresh deputy, then the task's own coordinator
  chat, woken in whatever harness it runs; the person hears only if that chat says so): see
  [operations](references/operations.md). Which agent runs each tier (Claude Code, Codex or Gemini CLI), in what order, and what happens when one is unavailable is
  chosen by `nrp-monitor setup` and stored in `agents.json`: see [agents](references/agents.md). A healthy Job that only the lab floor flags can be waived
  (`UTIL_OK`, limited per task, decided by the script): see [utilization](references/utilization.md).
- When a task finishes with `on_done`, runs one continue agent that checks the plan step's "done when" and registers the
  next approved step. It never goes past the approved range or a named stop.
- Gives fix and continue agents the task's handoff and appends what each one tried or checked to the handoff's own
  log sections, from the `HANDOFF_ENTRY:` block that ends its answer. The agents never edit the file and cannot change
  the Registrar: see [handoff](references/handoff.md).

## Boundaries

- Only the user's own Jobs and pods. Never another owner's work, the namespace, or admission settings.
- Approval is recorded, not assumed: `task add` refuses a plan step that is past the approved range or marked as a stop.
- Agents the monitor starts have the same permissions as the user's own agents, run unattended, and are limited by
  allowlisted commands plus a time limit (Claude agents also have turn and dollar limits). Codex agents can read any file
  the user can.
- The one notification is a Slack DM to the configured owner through the lab notification service. Never print the
  service token. Never message a channel or another person on the monitor's behalf.
- Local session work in a plan (anything marked as not for NRP) never runs automatically.

## References

- [Registering a task](references/tasks.md): fields, example, commands.
- [The handoff](references/handoff.md): format, who owns which section, what a good Registrar contains.
- [Operations and escalation](references/operations.md): what one pass does, the ladder, the digest.
- [Agents and fallback](references/agents.md): `agents.json`, runners, usage limits.
- [Utilization](references/utilization.md): the checker, shared numbers, optional local rules, strikes.
- [Install](references/install.md): installing, the owner settings, the scheduler.
- [Known issues](references/known-issues.md): what is broken or unproven.

## Sizing, measuring Jobs and the fan-out gate

The monitor never sizes from the working set. A fan-out needs a passing sizing record. Preferred: one **combined task**, a measuring Job stage
(`sizing_canary: true`, at most `smoke_max_jobs` pods: two heaviest inputs and one typical, each pod a production-sized batch, wrapped with
[nrp-cluster memory_peak.py](../nrp-cluster/references/memory_peak.py) `--sizing`) and the production stage with
`sizing: {canary, record, input_tier, process_count}` and the canary in `after`. When the measuring Job is done the monitor writes and
judges the record itself (digest row on a pass; the owner is woken only on a refusal or when the record cannot be built), then the
gate and waves take over: the first wave is at most 10 pods, with at most 3 non-exempt ramping, and the monitor holds (`SIZING HOLD`)
when the record is missing, stale or infeasible (a stage whose right-sized request falls inside NRP's exemption, 1 CPU and 2,000,000,000 bytes, is sized there, not refused), or when the account ledger says no. `nrp-monitor task sizing-record NAME STAGE` is the
manual re-run; preview draft production stages before registering them with `nrp-monitor task sizing-identity NAME --stage-json FILE...` and
`sizing-gate NAME --stage-json FILE...` (several files, or a whole TASK.json, in one call; NAME may be a task that does not exist yet; a stage that
declares `sizing.record` or `sizing.canary` is judged as part of a fan-out, exactly as the registered gate would). A multi-pod Indexed canary is submitted with `backoffLimitPerIndex: 0`, `maxFailedIndexes` = its pods
and no Job-wide `backoffLimit` (your file keeps `backoffLimit: 0`; only the submitted copy changes), so one failed index no longer deletes the
pods still measuring. The Job still ends (every index runs once; `activeDeadlineSeconds` is unchanged). A canary that ends with a failed index
is a failed stage: the survivors' measurements are kept in the stage (`partial_canary`, `task show`), fan-out stays blocked (a partial record
never gates: a missing heaviest input leaves the peak unknown, a missing typical input leaves the 40% floor unchecked), and the ladder re-runs
the whole canary. A canary registered alone is used as `sizing.canary: "TASK/STAGE"` after `nrp-monitor task
sizing-declare TASK STAGE --input-tier T --process-count N`; several one-pod stages may share one `sizing.record` and count as one
fan-out; a GPU stage of 30 GPU-minutes or less is `small_gpu_stage: true` + `gpu_minutes` (one pod, no record). Mark profile/smoke stages
`purpose: "smoke"` or `"profile"` as before (`smoke_max_jobs` still caps them). All of it is in the nrp-cluster "Sizing" section; shadow-mode
rules: [Utilization](references/utilization.md). A canary whose items are short needs more items per pod or a ramp below the item runtime (a run that ends inside
the fixed ramp uses its measured time to band instead, `ramp_source: time_to_band`), and production must use the same `items_per_pod` as the canary. Pods packed by bytes declare `sizing.work_unit: "bytes"` plus `input_bytes`/`input_gb` on production and canary stages instead (tasks.md). Previews and
`task add` warn when a stage's ramp is shorter than the record's time to band; code under excluded paths (`results/`, `.npz`, ...) is refused at `task add`
(the rules are listed under "Shipping code" in [tasks](references/tasks.md)). 

When the user has already specified per-tier backends/models, the agent applies them directly with
`nrp-monitor setup --non-interactive --triage ... --fixer ...`; do not ask the user to run setup.
Example configuration: Gemini 4 Hydrogen (Low) then Haiku for triage; Codex gpt-6.2-sol then Claude Sonnet for the fixer:
```sh
nrp-monitor setup --non-interactive --triage agy:gemini-4-hydrogen-low,claude:haiku --fixer codex:gpt-6.2-sol,claude:sonnet
```

## Coordinator commands

A coordinator chat selects its task explicitly: `NRP_TASK=<name> nrp-task reship JOB` (only for a task with a code clone, to ship changed
code or after a failed reship at `task add`, which otherwise fills the pins itself; a task that reuses another task's bundle has literal pins and `reship` says it is not needed),
`NRP_TASK=<name> nrp-task show`. Find names with `nrp-monitor task list`.
`nrp-task --help` and `nrp-task reship --help` work without `NRP_TASK`.
After completion, `nrp-monitor task code-cleanup NAME --dry-run` shows tags for submitted commits and remote branch cleanup.
To persist a stage-specific exclusion: `nrp-monitor task stage NAME STAGE --exclude-node NODE`
(repeatable). To change a stage's success marker: `nrp-monitor task stage NAME STAGE --done-s3 s3://bucket/key`. Declare bytes on a registered task with `task stage NAME STAGE --input-bytes N|N1,N2,...` (or `--input-gb`), `--work-unit items|bytes`, or `task stage NAME --from-task TASK.json` for many stages (tasks.md, bytes section); a `--stage-json` draft with a registered stage's id overlays only its sizing fields on that stage.
Automatic node exclusions are shared and expire 24 hours after the last fault.
The optional Antigravity `agy` runner is triage-only; select it through setup, e.g.
`--triage agy:gemini-4-hydrogen-low,claude:haiku`. Changing source does not change live config.

## Utilization review and wake routes

The triage judge returns CLOSE or ESCALATE for utilization observations. The monitor applies measured GPU stops and NRP band rules directly. Memory LOW uses ramp-up, whole-life per-pod RSS peaks (program memory, never the working set) and recorded OOM limits, sized by the one rule `limit = max(1.15 x P, P + 300 MiB)`, `request = limit / 1.2`. NRP-band flags (`rule=nrp`) wait through ramp-up (25% of measured runtime, at most 15 min; 10 min without history), count only our account toward the safety stop, and never auto-restart a stage the coordinator resized or resumed. See [utilization](references/utilization.md) for the exact rule and worked example.

T3 origins can use `origin.link: "t3-thread://v2/ENV/THREAD"` (angle brackets around the link are accepted).
A configured `<state>/webhooks/<task>` remains the preferred T3 route. Otherwise the monitor sends the wake text
on stdin to `t3 thread send THREAD -`. It selects `NRP_MONITOR_T3_BIN`, then `~/.t3/bin/t3`, then `t3` on PATH.
Missing binaries, nonzero exits, timeouts and an unavailable server count as unavailable delivery: retry up to
`WAKE_MAX_TRIES` (six passes), then fall back to NEEDS_OWNER for an escalation. No new thread is created.
Claude and Codex origins still resume their recorded sessions. Plan-step completion keeps one aggregate wake per step.

### T3 inbox

With `"t3_delivery": "inbox"` in `config.json` (default `"direct"`: one T3 message per alert), a T3 chat gets at most one pending message, which
says to run `nrp-monitor inbox`. The alerts wait in that chat's inbox and are checked when read:
- `nrp-monitor inbox` lists open alerts, urgent first, each with what is true now. One proven out of date is closed with its reason and shown
  once. One that cannot be checked says `NOT VERIFIED` and stays open.
- Reading does not close an alert. Close each one you handled: `nrp-monitor inbox ack EVENT --why TEXT`.
- Pass `--thread ID` (the message prints it) when the shell does not know its T3 thread, or in a delegated child.
Urgent alerts during a running turn, the optional owner DM and rollback: [operations](references/operations.md#t3-inbox).

Held tasks still check completion each pass. A Complete Job with every exact S3 marker clears its hold and continues the plan. Missing or unreadable markers keep the hold with an updated reason.

Change a task's owning chat with `nrp-monitor task origin NAME --replace --chat REF --evidence TEXT [--by ID]`.
Use a T3 `t3-thread://v2/ENV/THREAD` link, or a session id with `--harness claude|codex`.
With no flags it shows the origin. A new chat clears old chat details, keeps the collaborator, and saves the previous origin in `task show`.

Pending reports repeat only when the scheduler reason changes or after an hour. The digest shows the current wait once.
GPU stages have a default six-hour unschedulable queue ceiling; CPU stages have none. Set a stage's `queue_wait_ceiling`
to a duration such as `6h` to override it. At the ceiling the monitor asks the coordinator and leaves the Job queued.
`task resume NAME` keeps waiting and doubles the ceiling. Scheduling clears the queue hold automatically.
An optional stage `cpu_fallback` declares a manifest path or resources override for the coordinator to consider; the monitor never switches automatically.

Never-submitted pending stages reuse existing `done_s3` success markers after their gates pass; dependents and completion
actions proceed normally. Retries are unchanged. Use fresh output keys for new computations (see [tasks](references/tasks.md)).

## Decisions and cost review

Use `nrp-monitor decide TASK FINGERPRINT --action ACTION [--scope task] --why TEXT` for reusable, task-local failure handling; `task show` displays fingerprints and decisions. `task resume --note TEXT --decide ACTION` records the decision and the existing Fix log note together. Retry caps still apply; a new task without an explicit cap defaults to `max(4, ceil(stages/4))`.

Before a failure wakes the coordinator, one fresh Sonnet deputy may resolve it within the same approval and retry/class budgets. Configure `tiers.deputy` / `limits.deputy` in `agents.json`, or disable it with owner `config.json` `"deputy_enabled": false`. The deputy cannot change scientific checks or contact the owner.

After handling a wake, record `nrp-monitor wake-review TASK --event EVENT_ID --by rule|agent|coordinator --why TEXT` (the wake text names the id;
without `--event` it is refused when several wakes wait for a review). Use `nrp-monitor costs [--days N] [--task NAME]` to inspect `<state>/costs.jsonl`: wakes by task/kind, tier resolution shares, reported costs and avoidable-wake reviews. Completion wake behavior is unchanged. Details: [operations](references/operations.md) and [tasks](references/tasks.md).

### Plan completion groups

Plans may declare `groups: collect=1,2; analyze=3`, `wake: group|task|digest`, per-group `wake_collect: digest`, and
`retries: collect=40; analyze=8`. With groups the default is one coordinator completion wake per group; without them
legacy task/step behavior remains. `on_done` handles any followup in the same continue agent. Every group step needs a
registered task and all members must succeed and finish their result checks. Cancelled/failed/held tasks keep it open;
register fan-out members together for one aggregate wake. Tasks added after a step was checked get their own check
and completion wake; a group announces again once its newly registered members finish their checks. Stops and
unresolved checks still wake with a reason; the failure ladder is unchanged. `plan show` shows membership
and policy; `costs` shows avoided completion events; the ledger records `group_wake`.

Idle running/waiting plans get one backup coordinator check-in after three hours with all tasks terminal and no new
activity. Set run-header `fallback_hours: 3` to change the delay or `fallback: off` to disable it. Registration,
`plan sync`, `wake-review`, and delivered coordinator wakes restart the idle clock and allow one new check-in.
The backup itself does not reset the clock or repeat. Delivered planned stops for Hunter remain in the digest
and do not trigger this fallback. The ledger and digest record `plan-fallback`.

Optional task `postcheck: {"cmd": ["python", "/path/checker.py"], "expect": "PASS"}` declares a trusted read-only local
checker, executed with exact argv and a 120 s timeout before success; failure wakes the coordinator (or the owner if the
coordinator cannot be woken). This is a declared contract, not an OS sandbox. Continue/followup agents can rerun it with `nrp-task postcheck`, read their task state folder,
and inspect S3 objects with `nrp-task s3 ls` or `nrp-task s3 cat`. Success logs capture container stdout before deletion and store `logs/<stage>/outputs.json`; task show
and continue prompts include the extracted KEY=VALUE lines. Group summaries include checks, outputs and resolution tiers.

skip_reuse fixes a failed stage whose success markers exist, never a failing postcheck; a broken postcheck/acceptance script is the coordinator's problem.
Repeated decisions escalate after 3 applications without a newly completed stage. Closing agents receive resume/skip notes, which supersede original artifact locations.

Edit manifests structurally (load YAML, change, dump), never by text substitution; every edit is validated. Invalid agent edits are rejected and the previous manifest restored. Existing corrupt manifests go directly to the coordinator; other task-level exceptions escalate after three consecutive matching failures.

Close a finished plan with `nrp-monitor plan close ID --why "Results reviewed and delivered"`.
Closed plans show as `[closed]` in `plan list`, receive no idle fallback wakes or new on_done
continuations, and leave the digest’s waiting list. The reason and time remain in plan events.
Closing refuses live bound tasks or running continuations; `--force` lists them and leaves them
running. `plan sync PATH#ID` preserves closure; use `plan sync PATH#ID --reopen` to resume.

When a plan waits on a decision only the owner can make, the coordinator runs
`nrp-monitor plan needs-owner PLAN --reason TEXT` (optional `--by WHO`). This sends
one owner DM and pauses idle coordinator check-ins. The owner continues with
`nrp-monitor plan resume PLAN [--note TEXT]` or `nrp-monitor plan sync PATH#PLAN`
after updating approval. For a finished task linked to a plan, `task needs-owner`
hands the plan to the owner without changing the task.
