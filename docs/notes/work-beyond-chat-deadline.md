# Work beyond the chat deadline

## Survey

- Chat Work (`services/orchestrator/chat_work.py`) creates a hidden scratch project, a project conversation, and a Work session, then binds the native chat conversation to that session. It currently passes `wall_clock=remaining_chat_time - 25`, so Work is stopped by the chat stream deadline rather than by `ATLAS_CODE_WALL_SECONDS`.
- Work (`services/orchestrator/code_mode.py`) already has its own limits, budget reservation, lease generations, request ids, workspace cleanup, and recovery fencing. A new run can use a new request id and the same session id.
- Scheduled tasks (`services/orchestrator/project_scheduler.py`) already run Work outside an HTTP request, with a detached asyncio task, a heartbeat, a fresh `Interaction`, and the project transcript path. This is the in-process precedent for continuing after a chat request ends.
- The transcript adapter (`services/orchestrator/project_transcript.py`) stores the final answer and failure message in the canonical project conversation. The chat binding maps that conversation to the native chat conversation, so a later canonical answer is visible in the same chat.
- Work progress and plan events are emitted through the request's stream sink and persisted by the project transcript path. A detached run can therefore use the same transcript adapter and keep the canonical conversation's plan state current.

## Design

1. A chat Work turn runs with Work's own wall clock. When the chat deadline is close, the request stream is closed with the current plan and a localized continuation notice; the Work task is shielded and continues in the orchestrator process.
2. The detached task uses the same scoped request, workspace, Work session, budget identity, privacy level, and limits. It runs through the existing project transcript adapter, so plan and tool events are persisted at each step and the final answer is stored in the canonical conversation.
3. A registry keyed by native chat conversation id records the active run in the existing Projects SQLite store. A new message in that conversation is answered with the run's live state and does not acquire the same Work session.
4. If the detached run fails, the registry records the terminal reason and the kept session. A later continuation selected by the current router decision (or an explicit resume action) creates a new request id for the same Work session and conversation, preserving the workspace and completed plan steps.
5. The continuation notice and live-state replies use the request's answer language, not the default UI locale.
6. At startup, active registry rows are marked interrupted and a localized message is appended to their native conversation; the same router-selected continuation path can resume them.

The detached task replaces the request's stream sink with a native-conversation writer. Persisted plan events are rendered as the existing plan card markdown and appended at each changed plan; the latest snapshot is also stored in the run registry.

`RISK:` the orchestrator is not currently a durable job runner. A restart closes a detached run as interrupted rather than silently losing it; the person can resume it from the kept session and workspace.
