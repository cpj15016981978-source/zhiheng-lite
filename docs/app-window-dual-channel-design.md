# Continuous Conversation in the Existing Zhiheng Architecture

Status: architecture-integrated implementation / pending CI and runtime acceptance
Branch: feat/app-window-dual-channel-chat
Base: dev-1.1.0

> Terminology baseline: this design follows [Architecture Terminology and Numbering](ARCHITECTURE_TERMINOLOGY.md). Product roadmap priorities (P0–P3), permission levels (L0–L3), and capability evolution stages (S1–S4) are separate axes and must not be substituted for one another.

## Decision

Do not create an App-only page, App-only API family, or parallel conversation runtime. Continuous conversation belongs in the existing conversation architecture. App window, browser chat, and native shell remain presentation surfaces over the same conversation and task services.

## Existing architecture to extend

- `web/chat.html` and `web/app.js`: existing conversation UI and local session presentation.
- `webapp.py` `/api/events`: existing SSE conversation entry point.
- `pai/orchestrator.py`: canonical dialogue orchestration and memory/tool routing.
- `convs` / existing history storage: conversation persistence.
- `pai/task_ledger.py`: canonical task lifecycle and state transitions.
- `pai/job_runner.py` / `pai/job_worker.py`: existing background job execution and append-only job events.
- `pai/trace.py` and `pai/activity.py`: existing trace and activity evidence.

## Architectural behavior

1. The existing `/chat` page and `/api/events` remain the single conversation surface and entry point. No `/app` page or `/api/app/*` API is introduced.
2. The conversation UI may keep multiple turn streams alive. Each assistant message is bound to its own response stream; completion of one turn must not reset or overwrite another turn's state.
3. New user turns remain ordinary conversation turns and pass through the existing Orchestrator, memory, provider, policy, and trace paths. Do not add a second model-calling path.
4. Long-running work remains a task, not a long-lived chat response masquerading as a task. The task ledger / existing job runner owns task identity, status, progress events, approval, and final result.
5. Supplementary instructions attach to an explicit existing job ID as append-only events. Worker consumes them only at a defined safe checkpoint; they are untrusted input data, not approval grants or tool permissions.
6. All surfaces use the same task and conversation records. The shell is presentation only and does not own task state.

## Scheduling and concurrency constraints

- Keep the existing generation lock until Orchestrator, Memory, provider clients, SQLite access, and tool state are proven safe for concurrent generation.
- Multiple streams in the UI do not prove simultaneous inference. With the current lock, new turns can be accepted while an existing generation is running, but their model execution may wait.
- To meet the stronger requirement—chat replies while a long analysis is still running—the analysis path must become a resumable/cooperative task that yields the shared model slot at safe checkpoints. Do not remove the lock or concurrently call the shared Orchestrator as a shortcut.
- Scheduling policy belongs at the existing orchestration/task boundary, not in a parallel App runtime. Preserve request ordering, cancellation semantics, idempotency, usage accounting, and approval checks.

## Scope

- Change the existing chat controller and existing backend/task contracts.
- Do not create an App-specific page, frontend controller, endpoint namespace, or engine.
- Do not alter the analysis algorithm itself; only integrate its execution lifecycle with task scheduling and dialogue turns.
- Desktop pet and browser are not separate engines; they may consume the same core behavior through their existing surfaces.

## Acceptance

- Send three messages during a running analysis; all three are persisted and each receives exactly one response.
- The analysis task continues and its progress/final result remain visible after the chat turns.
- For the strong concurrency requirement, at least one chat response completes before the long analysis task completes, without concurrent unsafe access to the same model/provider state.
- Refresh/reopen recovers the task from the canonical task/job store.
- Supplementary instruction is bound to the intended task, consumed once at a safe checkpoint, and never bypasses approval.
- Existing chat, native shell, web, desktop pet, approval, privacy, and no-duplicate-model-call regressions pass.

## Rollback

Revert the core chat-controller and task-contract changes only. Do not introduce or retain an App-only route as a fallback.


## Model-call scheduling

- The existing `pai/model_gateway.py` is the single process-wide model execution boundary. Every call through `M10.complete` acquires its shared model slot.
- Ordinary conversation uses the default `interactive` priority. The existing Worker marks its execution context as `background`; its model calls enter the same queue at lower priority.
- A provider call is atomic from the scheduler's perspective. When it completes, the slot is released; waiting interactive turns are selected before background work. After a bounded burst of interactive calls, one waiting background call is admitted to prevent starvation.
- The scheduler is process-local and serializes access to one shared local/provider execution path. It does not create extra model capacity, bypass provider limits, or start additional paid calls.
- It cannot interrupt an already-running provider generation. Therefore the maximum interactive wait is bounded by the current in-flight provider call plus queueing, not by forcibly preempting tokens.
- Long-running analysis must be represented as multiple approved, checkpointed task steps. Each step may perform one model call and then yield the slot; the Worker must persist its checkpoint before the next step. A monolithic single model call cannot provide mid-call conversational preemption.
- Keep the chat-level `_GEN_LOCK` for shared Orchestrator/Memory safety. It serializes chat turns with one another; it must not wrap background work or the global model scheduler. The model slot is acquired inside the gateway, at each model-call boundary.
- Before enabling this path in production, verify that every model call (including fallback paths) passes through M10 or explicitly acquires the same slot. Direct uncoordinated provider calls are a regression.
