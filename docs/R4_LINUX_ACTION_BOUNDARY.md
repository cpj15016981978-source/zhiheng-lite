# R4 Linux first-party actions and release boundary

Status: opt-in on the standalone R4 branch, not a release sign-off. The Linux
test process is not a production Worker or a Windows acceptance result.

| Action | Managed Linux status | Why |
|---|---|---|
| Payload-free `noop` | Included | The shipped child takes no user command or paths, has no external effects and emits one known completion frame. |
| `read_text`, `list_dir` | Included for an explicit private export only | Requires a trusted directory descriptor and exact Job/action/path/snapshot digest grant. No arbitrary host paths or legacy fallback. |
| `agent_step`, `summarize_file` | Not included | They can call model services; `agent_step` can write proposals. Exit codes do not establish external outcomes or whether retry is safe. |
| Other / unknown | Denied | No generic shell or fallback from the built-in action route. |

## Verify as one batch

1. Prepare an isolated Linux fixture with an enrolled, approved Job and
   explicitly configured Worker authorizers, process-launch schema, settlement
   schema and (when enabled) Plan aggregation. Do not point tests at an
   existing application database.
2. Run `test_r4_builtin_actions.py` and `test_r4_readonly_actions.py`, then the full `test_r4_*.py` and
   `test_job_*.py` suites using a temporary `PAI_DATA_DIR`.
3. Check: known frame plus exit and current settlement binding succeed;
   unsupported actions, stale lifecycle and lost handle do not. The separate
   Worker process integration checks cancellation before START and Plan
   expiry only after verified stop and effects reconciliation.

The adapter is not selected by startup, CLI, API, Scheduler or legacy Worker
defaults. Do not backfill old receipts, infer results across restarts, or
force-stop a process from a stored PID. For rollout, require an explicit
decision on allowed production actions, trusted effect and stop evidence for
those actions, handling of ambiguous executions, and deployment/rollback
configuration. Untested paths stay disabled; no production data or Windows
password flow is enabled by this branch.


## File read contract

Use a private export tree with no bind mounts and grant one explicitly
approved snapshot per Job. Do not use a home directory, system path, or
production workspace as the root. The policy owner must authorize the
snapshot contents and the in-process recipient independently of the Job
payload. Linux descriptor traversal rejects symlinks, traversal, devices,
hard-linked text files, hidden names and unrecognized paths. Text is strict
UTF-8 and at most 2 KiB. Directory snapshots contain at most 32 approved
names and 2 KiB of canonical sorted JSON. The child emits no partial payload
or mismatched snapshot. An exact digest and current R4 binding are required
before plaintext is returned to the authorized caller. SQLite stores the
evidence digest, never the returned text or directory payload. There is no
API/UI for supplying grants or returning content in this batch. Code still
requires an explicit deployment/rollback decision and trusted production
grant source before enabling any action in production.
