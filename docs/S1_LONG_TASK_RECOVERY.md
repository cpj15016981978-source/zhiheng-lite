# S1 Long-task Recovery Contract
# S1 长任务中断恢复契约

Roadmap: P1  
Permission: L1 (recovery mutates only the local task ledger; execution remains approval-gated)  
Evolution: S1

## Decision

A persisted `running` job is never automatically reclaimed after process restart. The database cannot prove whether the old worker completed an external side effect immediately before it crashed. Recovery is therefore an explicit operator action, followed by fresh approval.

## Recovery protocol

1. Stop the old Worker and confirm that no process can still execute the affected jobs.
2. Inspect the affected plan's job records and event trajectory.
3. For each interrupted step, reconcile possible external side effects with the real target system. If the outcome is unknown, do not replay; resolve it manually first.
4. Call `recover_interrupted_plan(plan_id, worker_stopped=True, side_effects_checked=True)`.
5. The function changes only `running` jobs in that plan to `pending`, preserves completed jobs and attempt counters, appends `interrupted_recovered`, and clears prior approval.
6. A human must approve each recovered job again. The ordinary Worker then enforces dependency ordering and the existing attempt limit.
7. Verify final plan state, ordered step statuses, result payloads, and event history through `trajectory(plan_id)`.

## Safety properties

- No startup hook or normal polling loop automatically resets `running` jobs.
- Recovery refuses to proceed unless both operator confirmations are explicitly boolean `True`.
- Recovery does not mark any step done and does not infer success from a missing process.
- Completed steps remain `done` and are not selected by the pending-job worker.
- Recovered steps have approval revoked and cannot execute until freshly approved.
- Attempt counters are preserved; recovery cannot silently reset the retry budget.
- A retry is at-least-once, not exactly-once. If a step may have produced an external side effect before interruption, the operator must reconcile that effect before authorizing replay.
- The confirmation flags are operator attestations, not automatic process-liveness detection. A future supervisor may provide stronger process identity/lease evidence, but must not weaken the manual side-effect reconciliation requirement.

## Acceptance

- Simulate a completed first step and a second step persisted as `running` at process exit.
- Reload the Worker and prove ordinary polling does not reclaim the running step.
- Prove recovery fails if either operator confirmation is absent.
- Recover with both confirmations and prove the second step becomes unapproved `pending`.
- Prove execution remains blocked until fresh approval.
- Complete the remaining steps and prove the first step was not rerun and the final plan trajectory is consistent.
- Separately prove failed-step retries, downstream dependency recovery, and final plan completion.

## Rollback

Revert the recovery API, tests, and this contract document together. Do not add automatic stale-`running` reclamation as a rollback shortcut.
