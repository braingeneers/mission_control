# Execution artifact templates

Read when preparing or substantially revising a phased sequence. Replace
bracketed fields with task-specific facts; omit unused sections. Keep one source
for shared decisions and one concise current-state handoff.

Use these templates only when work needs durable recovery across context windows,
compaction or later resumption. An ordinary plan or a long external job does not
need this artifact set or the phased workload-review process.

```text
<task-directory>/
  README.md
  01-<phase-name>.md
  02-<phase-name>.md
  handoff.md
```

## Overview: README.md

```markdown
# [Task name]

## Objective and constraints

[Observable outcome, audience, scope boundaries, constraints, and acceptance
baseline: original requested outcomes plus explicit subsequent user decisions.
Link governing project/design documentation. Plans refine implementation and
verification without independently expanding product scope.]

| Required outcome | Acceptance evidence | Status / remaining blocker |
| --- | --- | --- |
| [User requirement] | [Meaningful check or artifact] | [Actual state] |

## Approach and decisions

[Architecture, interfaces between phases, important decisions and reasons.
Distinguish settled decisions from implementation details to refresh later.]

## Execution

Use `$long-task-planning`; load its installed `SKILL.md` before execution or
resume. Read this overview, [handoff.md](handoff.md), and the current phase first.
Before phase work, follow the skill's **Start or continue the goal** procedure
to check the actual runtime goal and continue or create it when authorized.

### Goal directive

[Instantiate the skill's goal directive template with this overview's real path
and actual workspace. Save it here for automatic startup and later recovery.
Saving this text does not create a runtime goal.]

### Phases

| Phase | Outcome | Depends on | Status |
| --- | --- | --- | --- |
| [01 — name](01-name.md) | [Observable result] | [Prerequisites] | Not started |
| [02 — name](02-name.md) | [Observable result] | 01 | Not started |

## Workload baseline and expansion

[Original approved sequence/revision and rough overall effort, with each phase
sized for one context window including verification and handoff. Record known
compute/capacity waits separately. State any explicit authorization for broader
expansion and its extent; otherwise apply the skill's workload review.]

[Keep a concise comparison of cumulative added effort, spent and forecast,
against that original baseline, with reasons and subsequent user decisions.
Nested plans and necessary repairs count; subdivision alone does not. Preserve
the original comparison when the user approves a revised sequence.]

## Final acceptance and delivery

[Cross-phase checks and evidence required for the objective. Include authorized
integration/publication and cleanup, keeping any deployment limits explicit.]

Review the change and affected contracts; fix acceptance blockers, introduced
regressions, and necessary underlying causes within the workload boundary.
Use the planning skill's workload review to decide when to pause the whole goal.
Preserve the agreed acceptance criteria.
Record other discoveries below.
Completion does not require repeated exploration until no improvements remain.

## Deferred discoveries

[Nonblocking issue, impact, evidence, and suggested follow-up. Discovery alone
does not authorize repair or require a user deferral before scoped completion.]

## Artifacts

[Project-specific evidence location, privacy, commitment, and retention rules.]
```

Use a real installed skill path or link alongside the skill name when preparing
the overview. Link authoritative evidence instead of copying logs. Do not invent
workspace paths, accepted results, or deployment authorization during planning.

## Phase: NN-name.md

```markdown
# [Number and phase name]

## Outcome and prerequisites

[Observable result; required prior phases, interfaces, and starting conditions.
Reference shared constraints in README.md.]

## Implementation

[Concrete approach and affected subsystems, public interfaces, dependencies,
important failure cases, and relevant organizing work. Specify enough for the
current phase to proceed without reopening settled product decisions.]

## Verification and completion

[Meaningful checks and acceptance criteria, including evidence to retain.
State the coherent end condition needed by the next phase. Use focused checks
during iteration and required impact-based checks at acceptance; identify valid
reuse by unchanged relevant inputs and the original evidence. After two failed
correction cycles on one problem, reassess diagnosis/evidence/approach.]

## Boundary handoff

[Phase-specific information the next phase needs. Before starting that phase,
reconcile the overview and handoff with verified results and actual workspace
and resource state. Name the same current phase in both and give the exact next
action in the handoff.]
```

Future phases can defer details that genuinely depend on earlier discoveries;
refresh those details before starting that phase. If a phase becomes too large,
assess cumulative workload growth before replacing its remaining work with
smaller phases and updating links/dependencies. Splitting does not grant more
effort; apply the skill's expansion checkpoint when required.

## Current state: handoff.md

```markdown
# [Task name] handoff

## Current position

- State: [Not started / phase in progress / awaiting expansion review / blocked / acceptance / delivered]
- Goal: [Last tool-returned goal state/reference, or precise startup dependency; recheck on resume]
- Current phase: [Link and exact position]
- Workspace and branch: [Actual paths/names, or not created]
- Relevant source/commit: [Actual revision and any uncommitted work]

## Completed work and decisions

[Verified progress; important decisions and reasons, linking the overview when
already recorded there. Preserve task-specific user clarifications.]

## Verification

[Commands and actual outcomes, source scope, evidence links, material limits.
Distinguish failures, subsequent fixes/rechecks, and checks still pending.]

## Required blockers and resources

[Remaining defects or decisions; task-owned jobs, services, locks and artifacts
with their last observed state. Recheck ownership and pending results on resume.]

## Deferred discoveries and drift

[Link nonblocking discoveries in the overview. State added work and the baseline
requirement justifying it, original requirements closed and concrete remaining
steps. Include cumulative spent/forecast growth against the overview's original
workload baseline and any explicit user-approved revisions. If expansion review
is pending, link the concrete revised sequence, added effort/reasons and decision
needed; record the actual pause/request status and resource state. Refresh at major
boundaries and daily during active long work.]

## Next action

[One concrete next action, followed by remaining steps needed to finish the
current phase. Include precise blockers when applicable.]
```

Refresh this file rather than accumulating a running diary. Keep necessary
historical evidence at its owning location and link it. For a mid-phase
checkpoint, identify partial edits and ambiguous/pending operations explicitly.

## Goal directive

Instantiate this directive in the saved overview and use it to create the goal
automatically under the skill's startup guidance and the user's execution
authorization. Continue an existing matching goal instead of creating another.
An explicit planning-only or review-only request, or an active mode restriction,
keeps startup pending; ordinary plan preparation under standing authorization
does not need a separate start prompt. Point to the saved overview and real
workspace, and use only supported goal or compaction mechanisms.

```text
Use $long-task-planning, loading its installed SKILL.md, to achieve [objective]
through the saved sequence at [overview path] in [actual workspace]. Read the
overview, handoff.md, and current phase; verify the actual workspace/branch and
resource state before acting. At startup and whenever resuming, follow the
skill's Start or continue the goal procedure: inspect the actual runtime goal
with get_goal or its equivalent, continue the matching goal or create one when
authorized, and record the returned state or precise startup dependency in
handoff.md. A saved directive does not establish an active goal.
Work through the phases in dependency order within the recorded scope and
authorization. Refresh later implementation details from earlier discoveries
and split oversized remaining phases within the workload boundary. Close against
requested outcomes and explicit subsequent user decisions. Fix acceptance blockers,
introduced regressions and necessary causes; backlog other discoveries with
impact, evidence and suggested follow-up. Plans do not expand product scope.

Treat the original approved sequence as the workload baseline. Allow reasonable
discoveries, but apply the skill's workload review to cumulative added effort,
including nested plans, underestimated work and necessary repairs. Replanning
does not reset the baseline. Account for any later approved expansions.
When the skill's workload review calls for a pause, checkpoint safely and stop
work on the whole goal. Use a supported pause mechanism when authorized.
Present the reasons, completed/remaining original work,
approximate added effort and concrete revised sequence for the user's decision.
Await that decision before substantive continuation, including other original
phases; do not weaken acceptance or treat the goal as complete.

Verify each phase's acceptance, preserve actual evidence and unresolved checks,
and update phase status and handoff.md at every boundary and before deliberate
compaction. Compact when useful and supported; otherwise preserve the checkpoint
for automatic compaction or resume. Do not require proof machinery for each
small review leaf. After compaction, reload the overview, handoff, and current
phase, reconcile the runtime goal, and continue without a new prompt unless
expansion review is pending.
Recover partial phases from actual state.
Retain the same live waiter/job across observation timeouts. Report scope drift
and remaining steps at major boundaries and daily during active long work using
the existing overview/handoff. After two failed correction cycles on one problem,
reassess diagnosis, evidence and approach rather than weakening acceptance.

Finish only when overall acceptance and the authorized delivery/cleanup are
complete. Keep project-required evidence, record remaining limits honestly,
mark the runtime goal complete through update_goal or its equivalent, and report
the delivered result and returned final goal state or goal-tool limitation.
Further exploratory review is not a completion gate unless agreed acceptance or
an actual blocker requires it. If another required user decision blocks work,
record the exact dependency and continue independent
authorized work where possible; whole-goal expansion review remains a stop.
```
