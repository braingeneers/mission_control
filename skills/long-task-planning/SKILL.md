---
name: long-task-planning
description: Plan, execute, and resume work across context windows with durable phase plans, handoffs, and one agent-managed runtime goal. Use when work needs compaction or later resumption, not for ordinary plans that fit in the current context or merely because an external job runs for hours.
---

# Long Task Planning

Manage a large task through one agent-managed runtime goal and verifiable phases
that can be resumed from files after compaction. Use **Prepare** for a new large
task or to split remaining work, then **Start or continue the goal** and proceed
to **Execute or resume**. For an existing saved sequence, recover its state and
check the runtime goal before continuing. Do not add this machinery to ordinary
short tasks.

## Decide whether staged execution is needed

A plan is not automatically a phased long task. Use ordinary planning and keep
working when investigation, implementation and verification can fit in the
current context. Extra steps, a bounded acceptance repair, or waiting for a long
external job do not alone require this skill, saved phase files, or a workload
approval checkpoint. An initial estimate being exceeded matters here only when
the remaining work now needs recovery across context windows.

Use this workflow when the work genuinely needs multiple context windows,
compaction or later resumption. For a saved task, reassess that need rather than
treating the presence of an agent-authored plan or checklist as proof. Retain
useful recovery state without manufacturing further stages. Actual changes to
the user's requested scope or authorization still need the appropriate decision
regardless of task length.

## Prepare

Read [the artifact templates](references/templates.md) only when creating or
substantially revising a sequence. Adapt them to the task; omit empty sections.

1. Establish an acceptance baseline: requested outcomes, explicit subsequent user
   decisions, required verification, scope boundaries, constraints, and relevant
   project/design authorities. Link each requirement to evidence that can prove it.
   Resolve decisions that could change the overall approach before treating the
   sequence as executable. Agent-authored plans refine implementation and checks;
   they do not independently expand product scope.
   Record the original approved sequence as the workload baseline, with a rough
   overall effort expectation, known runtime waits and any explicit authorization
   for broader expansion. Context-sized phases bound expected effort, not elapsed
   runtime; no precise token accounting is required.
2. Settle architecture, cross-phase interfaces, dependencies, and overall
   acceptance upfront. Divide implementation into ordered phases with clear
   prerequisites and observable acceptance criteria. Size each phase to include
   investigation, coding, debugging, tests, documentation, and handoff within one
   context window, leaving substantial headroom for surprises. Prefer a coherent,
   verified boundary over arbitrary file counts or an estimated token limit.
3. Specify the current phase in executable detail. Later phases must have clear
   outcomes, interfaces, constraints, dependencies, and verification; refresh
   their implementation details using earlier discoveries before starting them.
   Subject to workload review below, split a phase again if it no longer fits
   comfortably or a meaningful dependency needs its own boundary. Organize or
   reduce debt opportunistically within the affected area; do not manufacture
   cleanup obligations for every phase. Avoid universal file-count, line-count,
   or evidence-volume quotas.
4. Save a task directory containing `README.md`, ordered phase files such as
   `01-foundation.md`, and `handoff.md`. Follow project artifact conventions;
   otherwise use `docs/plans/<task-name>/`. Use task names rather than dates.
   Follow project rules for committing, privacy, retention, and cleanup. Keep
   bulky or private evidence in its appropriate external location and link it.
5. Make the overview the entry point: objective, constraints and decisions with
   reasons, governing documentation, ordered phase links, overall acceptance,
   and a reference to `$long-task-planning` and its installed `SKILL.md`. Keep
   task-specific plans understandable without the previous conversation; link
   stable shared decisions instead of copying them into every phase.
6. Initialize the handoff with actual progress, including “not started” where
   appropriate. Plans describe intended work; handoff describes current facts.
   Include final cross-phase acceptance and authorized delivery/cleanup in the
   sequence, so finishing the last implementation phase cannot omit delivery.
7. Check that a fresh agent can find the next action and its acceptance evidence
   from the saved files. Save an instantiated goal directive in the overview
   following the template, then start or continue the goal below. Report the
   saved location and actual startup state as a progress update.

## Start or continue the goal

Create or continue one runtime goal for the overall requested outcome once the
multi-phase plan is ready and saved to disk. Follow explicit user or
system/developer authorization consistent with runtime tool rules; user-level
standing guidance such as `AGENTS.md` can provide this instruction. Under that
authorization, a request to prepare the plan uses automatic startup; do not end
preparation by asking the user to start the goal or paste its directive. Stop
after planning when the user explicitly limits the task to planning or review,
or requires approval before execution. This skill does not supply missing
authorization.

Respect the active mode, tool rules, and existing scope and authorization. If
Plan Mode prohibits saving files, creating a goal, or executing work, describe
the pending artifacts and exact next action. Once the relevant restriction is
lifted, save any pending files and start without a separate start confirmation.
Resolve required design or scope decisions before execution; automatic startup
does not authorize broader work or bypass a required approval.

Before executing the first phase, and whenever resuming a saved sequence,
including after compaction, inspect the actual runtime goal state with
`get_goal` or the supported equivalent, then:

- Continue an existing goal covering this sequence when its returned state and
  user authorization permit it. Splitting remaining work, compaction, and phase
  boundaries do not require a new goal.
- If no unfinished goal exists and creation is authorized, call `create_goal`
  or the supported equivalent with the saved directive, then begin the first
  incomplete phase in the same turn. Set a token budget only when the user
  explicitly requests one.
- Do not replace an unrelated unfinished goal. Record the conflict and obtain
  the required user decision.
- If goal tools are unavailable, preserve the saved directive, report that
  limitation, and continue authorized work when permitted. If authorization is
  missing or a goal call fails, record and report the precise dependency or
  error and resolve it before phase execution.

Record the returned goal state and reference, when supplied, or the precise
startup dependency in `handoff.md`. A saved directive or a handoff saying
"active" does not establish an active runtime goal; confirm it through the
goal tools. Follow runtime rules for status changes, including pause and resume.

## Workload review

Use this review to assess workload growth during staged, multi-context work.
Continue ordinary plans, bounded debugging, diagnostic comparisons and
acceptance repairs within existing authorization.
Adding one such step or touching a related implementation area does not alone
establish very substantial expansion, even within a larger phased task. Assess
the forecast remaining engineering work and the cumulative baseline before
stopping; calendar time, external-job duration and agent-authored phase counts
are not substitutes for that assessment.

The original approved sequence bounds expected workload. Allow reasonable
discoveries and corrections, including an extra
context-sized phase. Compare cumulative added effort, both spent and forecast,
with the original baseline across the whole task. Include underestimated work,
nested plans, repeated repairs and new validation campaigns even when they serve
the same acceptance criteria. Harmless subdivision does not itself add effort.
Assess work rather than counting plan files or compactions alone, and separate
compute or capacity waits from added implementation effort.

Use roughly 50% additional effort as a review signal rather than a rigid quota;
the user is concerned with very substantial workload additions. Judge cumulative
engineering effort against the original approved workload, not a fixed number
of extra phases, plan files or compactions. Repeated splitting warrants assessing
the forecast, but does not itself require stopping. Account for explicit approved
expansions: a renewed review requires further very substantial growth, not merely
crossing a numeric threshold already substantially covered by approval. Include
necessary blocker repairs in the forecast.
Replanning, compaction and resumption do not reset the comparison. On adopting
this policy mid-task, recover the earliest approved sequence and explicit
subsequent decisions rather than treating the latest replan as a new baseline.

When the forecast shows very substantial growth beyond the workload already
approved, stop the whole goal at the nearest safe checkpoint. Preserve partial
work, pending checks and live resource state. Use a supported pause mechanism
when authorized and request the user's decision. Present why the work grew,
original outcomes closed and remaining, approximate added effort, and a concrete
revised sequence.
Await the user's decision before substantive continuation, including independent
original phases. Preserve required acceptance; do not waive checks or claim
completion to fit the estimate.

Broader expansion may be explicitly authorized in the original planning or by a
later user decision, for example a research or corrective campaign. Record the
extent of that authorization and any review boundary. General thoroughness,
autonomy, time availability or an unbounded goal is not that authorization. Keep
the original baseline and approved revisions visible in the existing overview
and handoff; no separate tracking system is needed.

## Execute or resume

Load this skill, the overview, `handoff.md`, and the current phase. Read completed
plans or detailed evidence only when the current work depends on them. Recheck
applicable project instructions and actual repository, worktree, branch, and
resource state; a handoff's recorded ownership is not proof that a lock or
service is still held.

Before running or resuming phase work, follow **Start or continue the goal**
above, including its runtime goal check and handling of startup dependencies.

- Reconcile saved state with reality before acting. Preserve existing work and
  inspect partial edits, commits, running jobs, and pending command results.
  After unexpected mid-phase compaction, recover the current phase rather than
  restarting it or assuming it finished. Resolve an ambiguous side effect
  before retrying it.
- Execute the current phase and verify its acceptance criteria. Record commands,
  outcomes, relevant source revisions, evidence locations, and material limits.
  Preserve failures and unresolved checks; a plan or attempted test is not
  evidence of completion. Update the overview's phase status and mark a phase
  complete only when its acceptance criteria are satisfied.
- Revise remaining plans when discoveries change the approach, recording the
  reason in the overview. Keep user intent and constraints intact; seek a user
  decision when a change requires new scope or authorization, and use the
  [workload review](#workload-review) to assess forecast growth. Do not continue
  an obsolete plan just to preserve its original checklist.
- Classify discoveries against the acceptance baseline. Automatically fix acceptance
  blockers, introduced regressions, and their necessary underlying causes within
  the workload boundary above. Backlog nonblocking pre-existing issues and
  improvements with impact, evidence, and a suggested follow-up; they need no
  user deferral to permit scoped completion.
  Broad exploration may reveal more findings without authorizing their repair.
  Explicit user-approved requirements remain binding. Reconcile old task-derived
  expansion clauses when adopting this policy; never silently discard a real gate.
- Review the change and affected contracts, fix blocking findings, and verify the
  repairs. Further exploratory campaigns are required only by the agreed acceptance
  or a demonstrated remaining blocker, not merely because another related concern
  could be found. After two unsuccessful correction cycles on the same problem,
  reassess the diagnosis, evidence, and approach before another attempt; do not
  relax tests, abandon required work, or claim completion from that checkpoint.
- Use focused checks while iterating, then complete the validation required by
  actual impact. Reuse evidence only when relevant source, tests, configuration,
  dependencies, and assets are unchanged; record the comparison and original scope.
  A documentation or evidence-reader repair alone does not invalidate unchanged
  scientific/browser execution. Correct a stale oracle against the agreed contract
  with evidence, rather than preserving a wrong expectation or weakening coverage.
- At each phase boundary, reconcile the overview and `handoff.md` with verified
  results and actual workspace and resource state before moving on. Make sure
  they identify the same current phase and that the handoff gives the exact next
  action. Refresh the handoff before deliberate compaction and at safe points
  during a phase when significant decisions or partial work could be lost.
  Keep it concise and usable after an interruption. Record the workspace, branch,
  relevant revisions, completed work, decisions and reasons, passed, failed and
  pending checks with evidence, unresolved issues, and the status of owned jobs
  and other resources.
- After saving a recovery checkpoint, compact when context use or the next coherent
  phase makes it useful and the runtime supports it. Do not force compaction after
  every small review leaf or make independently proving it a recurring deliverable.
  Use only available mechanisms and never claim compaction without evidence. If
  explicit compaction is unavailable, keep the checkpoint and continue within the
  available context, ready for automatic compaction or later resume. No compaction
  is needed after final delivery.
- After compaction, reload the small resume set above, reconcile the runtime goal,
  and continue authorized work automatically unless expansion review is pending.
  A normal phase boundary is not a request for the user to restart the task. If a
  required external decision blocks progress, record the precise dependency and
  continue independent authorized work where possible, except during whole-goal
  expansion review.
- Wait for a concrete dependency with a persistent yielding resource/job wait when
  available. Retain the same live waiter and job across observation timeouts; inspect
  actual terminal state before retrying an ambiguous operation. Avoid unchanged
  history rereads or status-only model loops; use the project's polling cadence
  when no event-driven wait exists. Waiting creates no extra work obligation.
- At major phase boundaries and at least daily during active long work, report
  baseline requirements closed, remaining blockers, newly added work and its required
  outcome, cumulative workload growth, deferred discoveries, and concrete remaining
  steps. Use the current overview/handoff rather than a separate reporting system
  or scheduled automation.

## Finish

Verify overall acceptance as well as phase completion. Complete the authorized
integration, publication, documentation, and cleanup, following project policy.
Close against the acceptance baseline, not a requirement to find no further
improvements. Each remaining item must be a required blocker or an explicitly
recorded nonblocking discovery. Never waive required validation or call unresolved
failures passing. Preserve material limits and actual failed attempts.
Transfer lasting design decisions into their owning documentation. Retain or
retire execution artifacts according to project rules after preserving required
evidence; do not automatically delete plans or create duplicate permanent docs.
Update the overview and handoff with the actual final state and any remaining
limits. Use `update_goal` with status `complete`, or the supported equivalent,
only after the objective and authorized delivery and cleanup are achieved.
Record the returned final goal state or any goal-tool limitation. Report
delivered results and evidence; do not equate “all phase files processed” with
the objective achieved.
