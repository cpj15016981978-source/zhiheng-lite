# Draft PR brief: R4 Linux execution contract

**Review only.** This is a draft description saved on the standalone branch.
It does not open a PR, change the base branch, merge, publish, or enable any
production scheduler, Worker, migration or Windows authentication.

## Scope and evidence

- Review the frozen R4 rev8 corrected design against the Linux branch, based
  on original dev-1.1.0 commit `afce30d55415ffceeff8046695780b907e491f1a`.
- Run `bash scripts/check_r4_linux.sh` from a fresh checkout. It uses a new
  temporary data directory, removes it at exit, and does not run the
  installer, Windows harness or production services.
- The strict SQLite cutover requires explicit compatible aggregation,
  current eligibility, budget, prior execution and recovery authorities;
  it rejects unscoped claims and pre-cutover dispatch tickets. First start,
  due retry and recovery resume are distinct. A wrong-mode rejection audits
  the actual recovery record or NULL; retries retry only that audit, never
  the execution decision. On audit exhaustion the handler records an
  incident and invokes the configured governance hook outside the claim
  transaction; failure to store the incident is signalled to the hook.
- Tests exercise these contracts with isolated SQLite and trusted test
  authorities. They are not proof of a production authority, incident
  delivery, Windows, or an already-enabled user workflow.

## Isolation and open decisions

- PR #5 has a separate draft branch, pinned during this review at
  `ee5c1f9bd873d36a75d9527ae56bdc3f7607e60f`. Do not merge the drafts
  blindly: both branches touch `pai/job_worker.py` and
  `pai/job_runner.py`. The R4 regression includes legacy Job tests, but
  this is not a combined-branch or PR #5 integration result. Recheck exact
  head, file overlap, compatibility and merge order before opening a PR.
- The pre-contract Worker compatibility path must not be used as the R4
  release path. Strict mode has no startup wiring or built-in production
  authorities. Required-Job claims only: optional scheduling after Plan
  success, retry production evidence and live approval source integration
  remain out of scope for this draft. The built-in read/no-op result paths
  still require ordinary approval and are not a full manual-recovery
  executor integration.
- No external model calls, arbitrary filesystem access, production data,
  or Windows password path is enabled. Windows has a separate acceptance
  gate; it does not block a Linux-only review.

## Enablement and rollback recommendation

Keep the independent branch and opt-in schemas off in production. Review
and test cutover/rollback on a database copy before deploying; inventory
running or unresolved generations first. If a rollout is later approved,
stop new R4 claims first, retain the execution, approval and audit records,
reconcile in-flight work, and verify that legacy routes still cannot claim
enrolled Jobs. Do not roll back by dropping marker tables, bypassing gates or
replaying unresolved executions. Require an explicit deploy/rollback plan.
