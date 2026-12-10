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

## Durable execution checkpoints

- Supplementary instructions are read at the pre-action checkpoint but are not marked consumed yet. The instruction-consumed event is committed in the same SQLite transaction as the action-result checkpoint. A crash before that transaction leaves the instruction pending.
- After an action returns a valid result, the Worker stores the complete JSON output and its SHA-256 digest in an append-only `action_checkpoint` event. The checkpoint is bounded to 128 KB and is integrity-checked before reuse.
- If a later verification or finalization step fails, a retry reuses the saved action output instead of calling the model/action again. This prevents replay of an action whose result is already durably recorded.
- File proposals carry a stable job-and-filename idempotency key. Repeating the same proposal returns the existing record; reusing the key for different content is rejected rather than overwriting.
- Every successful action must return an object with explicit `ok=true`. The Worker records baseline result-envelope and serialization checks even when no business-specific `verify` rule is supplied. Optional business checks are added to the same verification record.
- Final result JSON is checked with strict serialization and a 32 KB limit. Oversized results fail visibly; they are never truncated and marked done.

The checkpoint is deliberately written after the action returns. A process crash after an external side effect but before the checkpoint commit remains an ambiguous at-least-once boundary; the operator must reconcile the external system before authorizing replay. No generic exactly-once guarantee is claimed.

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

- Spawn a real child Python process that writes an `action_checkpoint` to the isolated SQLite database and exits; recover from the parent process and prove the model/action is not invoked again.
- Simulate a completed first step and a second step persisted as `running` at process exit.
- Reload the Worker and prove ordinary polling does not reclaim the running step.
- Prove recovery fails if either operator confirmation is absent.
- Recover with both confirmations and prove the second step becomes unapproved `pending`.
- Prove execution remains blocked until fresh approval.
- Complete the remaining steps and prove the first step was not rerun and the final plan trajectory is consistent.
- Separately prove failed-step retries, downstream dependency recovery, and final plan completion.
- Simulate a crash after the pre-action instruction batch is sealed but before the action-result checkpoint commits; prove the instruction remains pending and is delivered after explicit recovery/reapproval.
- Prove instructions arriving after action start are rejected for that step rather than silently queued behind an already-running action.
- Corrupt the persisted action output without updating its SHA-256 digest and prove both the recovery API and Worker reject it without re-running the model.
- Retry the same file proposal for the same job and filename; prove exactly one proposal row exists and a conflicting payload under the same key is rejected.
- Simulate a verification retry after the action checkpoint exists; prove the action/model call count remains one.
- Run the real three-message-during-analysis scenario in the desktop client; record response order, task checkpoint progression, and final result availability. Mock-only scheduler tests do not satisfy this acceptance.

## Supplementary instruction acceptance and audit projection

- The authoritative receipt is the `instruction_received` event, the optional
  `(job_id, request_id)` receipt, and the `instruction_audit` basis row, all
  committed in one `jobs.db` transaction. If that transaction rolls back, the
  instruction was not received.
- `request_id` is an optional per-job idempotency key (`Idempotency-Key` header
  or body field). Same key and same content returns the existing receipt even
  if the job has since started or become terminal. Same key with different
  content is rejected as a conflict; a keyless request keeps the legacy
  behavior and makes no retry-deduplication promise.
- `audit.db` is a projection, not the receipt authority. A bounded background
  worker (`start_audit_projection`) continuously drains pending rows in batches,
  prioritizes pending over failed, and applies exponential backoff to failed
  rows so one permanent failure cannot block later receipts. A later wake-up
  scans rows written after the previous batch. The worker is stopped by
  `webapp.stop()` / `stop_audit_projection()`.
- Projection is idempotent through `audit_once(audit_ref)`, where
  `audit_ref = job_instruction:<job_id>:<job_events.seq>`. A restart or a retry
  after `audit.db` committed but `instruction_audit.projection_state` was not
  updated still produces one audit row.
- Background start failure never changes acceptance: the receipt transaction is
  already committed, the HTTP response remains 202, and pending state is
  retained for a later drain. A failed thread start releases the worker state.
- Service shutdown closes the projection service before joining the worker.
  An in-flight POST that already committed may still return 202 and leave a
  pending row, but its wake call must not restart a worker after shutdown;
  only the next explicit service start reopens the worker. A live worker also
  scans again on its controlled interval, so a new row written after a
  completed scan is projected without a new HTTP request or manual drain.
- `GET /api/audit` remains read-only: it may show sanitized pending/failed
  projection status, but must not create a database, write, wake, or start the
  worker.

## Rollback

Revert the recovery API, tests, and this contract document together. Do not add automatic stale-`running` reclamation as a rollback shortcut.
