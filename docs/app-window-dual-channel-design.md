# App Window Dual-Channel Conversation Design

Status: implementation baseline / pending runtime isolation
Branch: feat/app-window-dual-channel-chat
Base: dev-1.1.0 @ fbbd5292333975a2ccfe00d9b9bf6dc1bf635d0b

## Decision
Implement continuous conversation only in the standalone App window. Keep web chat, desktop pet, and existing analysis algorithms unchanged. Do not remove or weaken the global generation lock as a shortcut.

## Verified current behavior
- `start-window.bat` opens `http://127.0.0.1:8753/chat`.
- `desktop_shell.py` also opens `/chat`; it is a separate native shell path and must not be silently changed as part of the Edge App-window work.
- `web/chat.html` contains the main UI. Its `setStreaming(true)` disables the send button and input; one global `stream` / `streaming` pair represents one active response.
- `webapp.py` serves `/chat` from the shared `PAGES` mapping.
- `POST /api/events` streams responses through `_sse_chat`; ordinary model generation is guarded by process-wide `_GEN_LOCK`.
- `pai/job_runner.py` is a separate opt-in background-job subsystem (disabled unless `PAI_JOB_RUNNER` is enabled). It is not automatically the same as every ongoing analysis shown in the App.
- `pai/task_ledger.py` is a separate state ledger and does not itself execute analysis.

## Required architecture
1. Add a dedicated App-window page and frontend controller. Do not alter `/chat` send behavior.
2. Add App-specific backend endpoints; do not change `/api/events` or `/api/chat` semantics.
3. Give each submitted message an independent request ID and response stream. Do not use one global stream handle or streaming flag to control all messages.
4. Keep long-running analysis in its existing task/job execution path. The App UI subscribes to task status/events and displays progress without cancelling or replacing the task when chat is sent.
5. Supplementary instructions are task-scoped append-only input events. They identify the target task explicitly and are consumed only at a defined safe checkpoint. Otherwise show them as pending.
6. Preserve approval gates, nonce/origin checks, loopback-only binding, secret filtering, and tool authorization.
7. Do not add model calls for progress rendering, summarization, or message fan-out. Use existing provider settings and record actual usage.

## Concurrency safety constraints
- Do not remove `_GEN_LOCK` or call the shared `orch` concurrently.
- Before overlapping model generations, verify thread-safety of `Orchestrator`, `Memory`, provider clients, conversation persistence, and shared SQLite connections.
- If the configured local model/provider supports only one generation at a time, accept messages independently and queue inference fairly. This is request concurrency, not simultaneous inference; communicate the distinction in the UI.
- A background analysis must have an explicit task ID and durable state/events before the UI can promise it survives chat requests. Do not infer that any long SSE response is already a resumable job.

## Acceptance tests
- App-only route is reachable; `/chat` remains behaviorally unchanged.
- During a deliberately blocked analysis, submit three chat messages. All are retained and each receives one response; none cancels analysis.
- Analysis progress remains visible and final result is delivered.
- Supplementary instruction is attached to the selected task ID and cannot be applied to another task.
- Refresh/reopen recovers task status and result from durable state.
- High-risk operations still require existing approval.
- Progress polling/reconnect does not duplicate model calls.
- Web chat and desktop pet regression tests pass.

## Rollback
Revert only App-window page, App-specific endpoints, and App launcher route. Do not revert shared `/chat`, analysis implementation, task ledger, or approval subsystem.

## Implementation gate
The repository does not yet establish that all analyses are durable jobs or that the shared orchestrator/provider stack is safe for simultaneous inference. First establish App-only request isolation and durable task association. Do not claim true simultaneous inference until runtime properties are tested.
