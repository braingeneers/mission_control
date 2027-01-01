---
name: nrp-cluster
description: Braingeneers setup, lab-only rules, and troubleshooting for Kubernetes Jobs submitted directly to NRP Nautilus. Covers S3, pinned images, W&B, and lab LLM and Brave Search credentials. Use workflow-authoring for hosted Workflows runs.
---

NRP's `nrp-nautilus` plugin is required and auto-updates. It is the source of truth for NRP's rules and numbers;
load its `nrp`, `nrp-run` and `kubernetes` skills first. This skill adds only Braingeneers setup and lab rules.

## NRP's plugin (required)

If it is missing, ask before installing: `claude plugin marketplace add nrp-nautilus/sdsc-marketplace`, then
`claude plugin install nrp-nautilus@sdsc-marketplace` (Codex: the same with `codex plugin`, ending
`codex plugin add nrp-nautilus@sdsc-marketplace`).

Paths below are under the plugin's `skills/` directory.

| Need | Read |
|---|---|
| Bans and hard limits | `nrp/SKILL.md` -> Hard rules |
| Access, namespaces, kubeconfig | `nrp/references/access.md` |
| Utilization bands, pods allowed outside, small-pod exemption | `nrp/references/policies.md` -> Utilization thresholds |
| Requests, limits, ephemeral storage | `nrp/references/policies.md` -> Requests and limits |
| Job and pod counts, CronJobs | `nrp/references/policies.md` -> Many pods, many Jobs, CronJobs |
| Admission denials and warnings | `nrp/references/policies.md` -> What admission enforces |
| GPU choice, quotas, opportunistic | `nrp/references/gpus.md` -> Choosing a Model, Opportunistic Priority |
| S3, PVCs, moving files | `nrp/references/storage.md` -> Ceph S3, Getting Files In and Out |
| Preflight, approval, watch, cleanup | `nrp-run/SKILL.md` -> 7. Check, show, submit; 8. Watch; 9. Collect and clean up |
| Generic manifests, debugging | `kubernetes/SKILL.md`; `kubernetes/references/troubleshooting.md` |
| Managed LLMs | `nrp-llm/SKILL.md` |

Where a lab rule is stricter than the plugin, follow the lab rule and tell the Mission Control maintainer.

## Braingeneers setup

Use context `nautilus` and namespace `braingeneers` explicitly. Start Job names
with the submitting person’s NRP username, using `<user>-<purpose>` (for example,
`alex-sortbench`). Select an authorized S3 prefix for the workstream.

- [Lab setup](references/nrp_setup.md) gives S3 endpoints, W&B setup, and ConfigMap cleanup.
- [Template layout](references/readme.md) and [agent commands](references/agent-context.md) cover `run_job.sh` and `jobdefinition.yaml`.
- [Build and push](.agent/workflows/build-push.md) publishes a Linux/amd64 image pinned by tag and digest.
- [Deploy](.agent/workflows/deploy-job.md) covers manifest review and namespace-specific checks.
- [Monitor](.agent/workflows/monitor-job.md) covers status, logs, and lab troubleshooting.
- [Hosted LLMs](references/hosted-llms.md) and [Brave Search](references/brave-search.md) cover the lab's Secret contracts and request budgeting.

For hosted Workflows and Recipes, use `workflow-authoring` and its run waiter.
Nextflow owns the submission and retries of its workers. Subagents that touch
NRP load both layers, use Jobs for batch work, and audit their Jobs at handoff.

## Lab-only rules (not NRP's)

Jobs and data:
- One attempt: `backoffLimit: 0`, `restartPolicy: Never`, no per-index retries (retries hide the first failure and duplicate the monitor's recovery).
- Set ephemeral-storage requests and limits on every container, init containers included.
- Code comes from a pinned image, a pinned Git revision, or a versioned, checksum-verified S3 tarball in `braingeneerscache` (private repos too; provenance stays in git).
- Move bulk data through S3 from inside the cluster; the lab does not normally use PVCs.
- Credentials only via `secretKeyRef` to existing lab Secrets (not user-created ones); keep values out of `envsubst` and logs.
- Give per-Job ConfigMaps an owner reference or explicit cleanup and verify removal ([why](references/nrp_setup.md#configmaps-secrets-and-etcd)).
- Set an explicit Job TTL, persist required logs, and clean up only your own Jobs, pods, PVCs and settings.
- Run `nrp_preflight.py` on the rendered manifest and always server-side dry-run; leave `NRP_PREFLIGHT_ALLOW` unset ([coverage gaps](references/sizing.md#preflight-coverage)).

Sizing:
- CPU: the limit must reach the measured peak (warmup included) x 1.10; the request is the smallest whole number of cores whose limit does (NRP: limit "slightly above your highest anticipated peak"). Never the whole-run mean. Judge use on the warmed-up state: steady use must stay inside NRP's CPU band.
- Never request so much CPU that use falls below NRP's CPU band; the monitor never lowers CPU below the peak-based request.
- There is no 40% lab floor for CPU.
- Never pin one GPU type or region; allow every card the measured GPU memory fits.
- Never lower a GPU count.
- Memory sizes come only from a passing sizing record (anon + shmem), never by hand, working set or `memory.peak`.
- Memory under 40% of the request is lab-infeasible: redesign before fan-out, no waiver (exempt small pods excepted).
- Target at least 60% GPU; do not fan out a GPU Job whose smoke ran under 40%, and stop and redesign one that drops under NRP's GPU floor.
- GPU pods do only GPU work: stage, decode and write in a prior CPU stage or parallel prefetch; batch items per call.

Operating:
- If NRP refuses a submit, stop: no retry loop or workaround; [check the whole namespace](references/sizing.md#when-nrp-refuses-a-submit) and touch only your own pods.
- A utilization flag alone never fails or holds a healthy running stage.
- Before adding memory, check RSS and a real OOM kill (page cache inflates peaks); fix transient copies first.
- Low CPU during 30-60 min of S3 staging is expected: shorten or monitor it, do not resize for it.
- Pin CPU hardware, when needed, by node labels, never `kubernetes.io/hostname`.
- Never relax a reproducibility or parity check; a mismatch on several nodes is a code-path bug.

## Unattended Jobs

Use [nrp-monitor](../nrp-monitor/SKILL.md) for registration, the scheduler,
coordinator chat, and an escalation path. Verify that completion can resume
pending review and delivery before handing back. For registered Jobs shipping
code from S3, follow [Shipping code](../nrp-monitor/references/tasks.md#shipping-code).

Escalate out-of-repo access, quotas, persistent scheduling, and registry
permissions to the relevant operator or [NRP Support](https://nrp.ai/contact/).

## Sizing

One script measures (`references/memory_peak.py`), one record carries the result, and the monitor applies it.
[Sizing and monitor mechanics](references/sizing.md) covers the measuring Job, records, gates, waves, GPU stages
and memory-peak reporting. For smoke and profile stages see
[monitor registration](../nrp-monitor/references/tasks.md#smokeprofile-sizing); a reduced-process smoke sizes nothing.
