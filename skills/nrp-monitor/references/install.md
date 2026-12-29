# Install (ask the user first)

Installing copies programs into `~/.local/bin` and writes under `~/.local/state/nrp-monitor`.
Enabling the scheduler runs a pass every five minutes through launchd on macOS
or a systemd user timer on Linux. The router skill's rule applies: installing instructions authorizes none
of this. Explain it and get the user's OK.

## Requirements

Python 3.8+ (standard library only), `kubectl` with access to the `braingeneers` namespace, the AWS CLI configured for the
lab S3, and, for the background repair agents, at least one agent CLI: `claude` or `codex` (see below). Slack DMs need the lab notification-service token
(`~/.ssh/braingeneers_jwt_token.json`; never print it).

## Which assistants it works with

Two different things use an assistant. The **session** is the assistant you type to: it follows this skill, writes
`TASK.json` and runs `nrp-monitor task add`. That needs only a shell, so any assistant that loads skills can do it
(Codex, Claude Code, GitHub Copilot, Gemini CLI, Cursor). The **background agents** are started by the scheduler, not by
a chat, and today there are three runners: `claude`, `codex` and (read-only triage tier only) `agy` (agents.md). Neither depends on which assistant started
the task, so a Cursor or Gemini session can register work that Claude or Codex repairs overnight.

| Assistant | Loads the skill from | Registers tasks | Reminder hook |
|---|---|---|---|
| Codex | `~/.codex/skills` (`agents/openai.yaml` supplies its card) | yes, explicitly | none: follow Procedure step 6 |
| Claude Code | `~/.claude/skills` | yes; optional auto-arm hook reminds the session | optional SessionStart / auto-arm hooks |
| GitHub Copilot | `~/.copilot/skills` | yes, explicitly | none |
| Gemini CLI | `~/.gemini/skills` | yes, explicitly | none |
| Cursor | `~/.cursor/skills` | yes, explicitly | none |

Verified by the author: Claude Code and Codex (sessions and background runners). Copilot, Gemini CLI and Cursor sessions
are expected to work because registration is a plain command, but have not been run. A Copilot or Cursor
*background runner* does not exist yet; it would need the same allowlist and sandbox as the ones above, so it is not
included unverified. The Gemini CLI runner exists for the triage tier only (agents.md).

## Steps

1. `sh "<SKILL>/scripts/install.sh"` installs the programs and templates and writes the scheduler definition without
   loading it. On macOS, `NRP_MONITOR_LABEL=...` overrides the launchd label (default `edu.ucsc.<user>.nrp-monitor`).
   On Linux the files are `nrp-monitor.service` and `nrp-monitor.timer` under `~/.config/systemd/user`
   (or `$XDG_CONFIG_HOME/systemd/user`).
2. Create `~/.local/state/nrp-monitor/config.json`:
   `{"nrp_username": "yourname", "nrp_user_annotation": "http://cilogon.org/serverE/users/NNNN", "slack_user_id": "U...", "owner_label": "yourname", "owner_name": "Your Name"}`.
   Optional `code_bundle_prefix` and `code_branch_prefix` override the defaults documented under
   [Shipping code](tasks.md#shipping-code). Configure Git push credentials for the source repo outside the remote URL.
   `nrp_user_annotation` is the `nrp.ai/username` annotation on your pods (`kubectl -n braingeneers get pod POD -o
   jsonpath='{.metadata.annotations}'`); without it pod checks are off. Without `slack_user_id` the DM is skipped. Each key
   can instead be an environment variable: `NRP_MONITOR_USER_ANNOTATION`, `NRP_MONITOR_SLACK_USER`,
   `NRP_MONITOR_OWNER_LABEL`, `NRP_MONITOR_OWNER_NAME`. `owner_name` is how DMs and agent prompts refer to you (default: the
   label). `code_python` is optional: the interpreter that runs `nrp-task code-test` (it needs pytest) and `reship`; by default the one that runs the script, which under launchd may be a system Python without pytest.
   The NRP manifest preflight run by `nrp-monitor task add` ships inside nrp-monitor: a pinned, unmodified copy of NRP's `nrp_preflight.py`
   (`scripts/nrp_monitor/vendor/nrp_preflight/`, source commit, sha256 and removal plan in its `UPSTREAM.md`), so every install has it and you
   need no setting. Lookup order: `NRP_PREFLIGHT_PATH`, then `preflight_path` in config.json (both only to override it), then an official NRP skill
   install (`~/.claude/skills/nrp/scripts/nrp_preflight.py`, then a copy under `~/.claude/plugins`), then the bundled copy. If none is found
   (a damaged install) `task add` refuses ("preflight unavailable: set preflight_path"); it never skips silently. `task add --no-preflight`
   exists for tests only. The weekly drift check tells you when NRP's `main` or PR #1 differs from the bundled copy ("update the bundled copy"),
   or when PR #1 has merged ("add NRP's skill as a catalog member and remove the bundled copy").
3. `sh "<SKILL>/scripts/install.sh" --schedule` enables the scheduler. `--launchd` is an alias.
   On Linux without an available systemd user manager, add the printed line with `crontab -e`.
   Verify with `nrp-monitor status` (heartbeat within 10 minutes) and `nrp-monitor agents test`.
   On systemd, inspect scheduler output with `journalctl --user -u nrp-monitor.service`.
   Cron output goes to `cron.out` and `cron.err` in the state directory.
4. Optional: local rules. Copy `scripts/templates/utilization-policy.local.json.example` to
   `~/.local/state/nrp-monitor/utilization-policy.local.json` and edit it (utilization.md, "Optional: local rules"). Without it
   only the shared numbers apply (GPU floor 40%, 400 concurrent jobs). The 5% single-item skip limit in the fix agent's prompt is
   the optional `skip_limit_fraction` setting in `config.json` (or `NRP_MONITOR_SKIP_LIMIT_FRACTION`).
5. `agents.json` (agents.md): `install.sh` runs `nrp-monitor setup` when it is missing and a terminal is attached; it asks which subscriptions you have
   (Claude Code, Codex, Gemini CLI, T3) and which backend and model each of Tier 1 and Tier 2 uses (`NRP_MONITOR_SETUP=skip` never asks).
   Without a terminal it prints the command; run it later, or write the file by hand. Until then agents use Claude only with built-in models. Optional, Claude Code only: a SessionStart hook that runs
   `nrp-monitor status --quiet` so a session starts with a warning if the scheduler has stalled.

`launchd` cannot read `~/Desktop` or `~/Documents`, so the programs are copied, never symlinked, and code for follow-up
agents is cloned into `~/.cache/nrp-tasks`.

Tests (standard library, fake `kubectl`, `aws`, `claude` and `codex` programs, no cluster or network):
`python3 -m pytest "<SKILL>/scripts/tests"` (about two minutes). Run them from a copy if you do not want bytecode written
into the installed skill.

When the user has already specified per-tier backends/models, the agent applies them directly with
`nrp-monitor setup --non-interactive --triage ... --fixer ...`; do not ask the user to run setup.
Example configuration: Gemini 4 Hydrogen (Low) then Haiku for triage; Codex gpt-6.2-sol then Claude Sonnet for the fixer:
```sh
nrp-monitor setup --non-interactive --triage agy:gemini-4-hydrogen-low,claude:haiku --fixer codex:gpt-6.2-sol,claude:sonnet
```

Migration unloads the old scheduler, then waits up to 300 seconds for the pass lock (`NRP_MONITOR_MIGRATE_WAIT`).
With the lock held it moves a real old state directory only if the new path is absent, leaves a relative compatibility symlink,
rewrites absolute path string values in readable JSON (not embedded prose or keys), and renames the log.
The old plist is archived in the state directory. The new label loads if the old one was loaded or `--schedule` was given.
A timeout aborts without moving state; the old scheduler stays unloaded, so retry install after the pass finishes.
Reinstallation does not repeat migration; fresh installs create only the new state directory. Actions are printed.


Set `nrp_username` to your NRP username, which prefixes registered tasks and Jobs.
Set `nrp_user_annotation` to the exact NRP-set `nrp.ai/username` value when it differs
from the username. Without configuration the monitor tries `kubectl auth whoami`.
If the response cannot supply a DNS-compatible username, set `nrp_username` explicitly.
Set `kube_context` to override `nautilus`. Run `scripts/install.sh` from the updated
skill to refresh the binary. Pass `--schedule` to enable or reload the scheduler.

### Read-only migration preflight

Run from the skill's scripts directory on each host. The command inspects the
installed programs in ~/.local/bin even when invoked from a source checkout.
Use --bin-dir for another installation. NRP_MONITOR_STATE selects the state.
No pass, cluster request, wake, snapshot, service change or lock is performed.

```sh
python3 -B nrp-monitor migration-preflight --target-home /home/example
```

The report contains local task names and paths. Keep it private. Proposed paths
only substitute the home directory. Check actual project locations, revisions,
permissions and interpreters on the target. Closed continuations are counted
separately. Terminal tasks with queued events still need their original routes.

For comparison, supply the other host's --inventory JSON on standard input
to migration-preflight --peer. Inventory contains program and policy hashes,
version, runner names and configuration presence, without task records or
credential values. A null differences field means no comparison was made.
An empty list covers only these fields. Verify owner identity, runner settings,
authentication and environment-specific delivery separately.

Exit 1 flags inventory differences, missing required files or version, absent
username or pod annotation in config.json, queued events, missing routes or
paths, or stale heartbeat with routes or legacy watches. Environment overrides
are not checked. Exit 2 means incomplete inspection or invalid input. Exit 0
only covers these automated checks. Scheduler evidence is advisory and omits
cron and custom units. The report reads changing files without locking.
Before cutover, verify the target is idle, all writers are accounted for and
the source can be restored. Follow the rollback checks printed in the report.
