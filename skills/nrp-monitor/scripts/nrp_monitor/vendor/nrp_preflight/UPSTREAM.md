# Bundled copy of NRP's `nrp_preflight.py`

`nrp_preflight.py` here is an unmodified copy of NRP's manifest preflight. nrp-monitor runs it on every manifest at
`nrp-monitor task add` (lookup order and refusal rule: `task/registry.py`, `preflight_script()`).

| | |
|---|---|
| Repository | https://github.com/nrp-nautilus/sdsc-marketplace |
| Path | `plugins/nrp-nautilus/skills/nrp/scripts/nrp_preflight.py` |
| Pull request | https://github.com/nrp-nautilus/sdsc-marketplace/pull/1 (open when this copy was taken; the script is not on `main`) |
| Commit | `98bc6170d1b38b0d7f318b0d4a9cbe589a9d00a9` (PR #1 head, branch `nrp-nautilus-0.3.0`) |
| sha256 | `100e54dcc56955505745ab4d5f1ed4aea6148cca79e64f14ef397adf4cec5d97` |
| License | Apache-2.0, `LICENSE` in this directory is upstream's, unchanged. Author credit: ddiaz006 (UC San Diego / SDSC, NRP) |
| Taken | 2026-12-10 |

Why it is bundled: Braingeneers One's daily update only accepts `main` branches, so NRP's skill cannot be a catalog member until PR #1
is merged. nrp-monitor already is one, so shipping the script here puts it in every lab install.

Do not edit `nrp_preflight.py`. To update it, copy the new file from the PR head (or `main`) and change the commit and sha256 above.

## Drift check and removal plan

The weekly sizing drift check (`sizing_health.check_drift`) compares this file's sha256 with `nrp_preflight.py` on NRP's `main` and on the
head of PR #1, and sends a digest line or push:

- `main` now has the script: "PR merged: add NRP's skill as a catalog member and remove the bundled copy". Then add NRP's skill to
  Braingeneers One's catalog, delete `nrp_monitor/vendor/`, `bundled_preflight()` and this drift comparison, and keep the
  `~/.claude/skills/nrp` lookup in `preflight_script()`.
- either ref differs from this copy: "update the bundled copy" (see above).

A lookup that finds an official NRP skill install, `NRP_PREFLIGHT_PATH` or `preflight_path` uses that script first; this copy is the fallback.
