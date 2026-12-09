# 36 — Context management: long conversations that never break

Status: owner request of 2026-12-09 ("a strategy for this, documented like the harness
strategy"). Applies the principles of [34-harness-rules.md](34-harness-rules.md) to what
a turn sends to the model. Requirement IDs are local to this note (`REQ-CTX-*`).

## 1. Problem

A long conversation must keep working, keep its facts and keep its cost bounded, in the
chat, in projects and through the API.

What exists today:

- **Projects** (`packages/session_context.py`, `packages/session_state.py`): calibrated
  token count; thresholds `compact` at 60 %, `warning` at 80 %, `refuse` at 95 % of the
  model window; the 8 most recent turns (`ATLAS_CONTEXT_RECENT_TURNS`) within 20 000
  tokens (`ATLAS_CONTEXT_RECENT_TOKENS`) are kept verbatim; older turns are replaced by
  the session state (decisions, established facts, open questions, files read, files
  produced, current plan); each compaction is logged.
- **Chat and API**: the whole history is sent on every turn, with no budget. Internal
  steps (router, work plan) read only the last few turns, truncated.

Measured on staging on 2026-12-09 with a fictional conversation whose first turns plant
facts:

| History sent | Result |
|---|---|
| 30 000 tokens, 66 messages | answered in 9 s, all planted facts recalled |
| 135 messages | HTTP 400, request schema limit of 100 messages (`packages/images.py`) |
| 100 000 tokens | HTTP 429 `cost_budget`: 0.28 EUR estimated, 0.10 EUR per-turn reservation (`chat_api.py`) |
| 200 000 tokens | HTTP 429 `cost_budget`: 0.54 EUR |
| 300 000 tokens | HTTP 429 `cost_budget`: 0.77 EUR |

A long chat does not degrade: it stops. Below the wall, quality also falls as the context
grows (published long-context studies measure it well before the window limit), so
sending everything is not a quality guarantee either.

REQ-CTX-01: no turn is refused because the conversation is long, in messages or in
tokens. A refusal remains only for one turn whose own new content exceeds what the model
can take.

REQ-CTX-02: the cost of a turn is bounded by a context budget, not by the length of the
history.

REQ-CTX-03: nothing a person said or a tool returned disappears silently: what leaves the
context stays in the stored conversation and can be read back by the model.

REQ-CTX-04: one mechanism for chat, projects and API.

## 2. What exists elsewhere

Surveyed on 2026-12-09 (sources in section 8):

- **Hosted assistant APIs** offer server-side compaction above a token threshold (the
  history is replaced by a summary the client sends back), context editing that clears
  old tool results when the window fills, and a file-based memory the model writes and
  reads. Desktop coding assistants first evict large tool outputs, then ask the model for
  a summary; one of them warns that several successive compactions reduce accuracy.
- **Open source**: MemGPT / Letta manage context as tiered memory the model moves by
  function calls; Microsoft Agent Framework provides truncation, sliding window,
  collapsing of old tool results and summarization, and always keeps a tool call with its
  result; LangGraph provides message trimming and a summarization node (a reported defect:
  empty summary when one tool result exceeds the summary budget).
- **Research (2026 preprints)**: handoff summaries that keep the last actions verbatim;
  faster compaction by speculative decoding; instability of summary length and content
  on very long contexts.
- **Consensus**: tiers from cheap to costly; fold large tool content first, without a
  model call; keep the recent window intact; summarize with the model only after, into a
  structured form; never split a tool call from its result; keep a memory outside the
  context.
- **Not established anywhere**: a public measurement of what compaction loses, or of
  folding against summarizing on real tasks.

## 3. Principles

1. Code counts, folds and enforces; the model writes meaning. Budget, folding, recent
   window and state verification are deterministic code. The content of the
   conversation state is written by the model. No word list decides what matters.
2. One source per function: one context module; the conversation state reuses the
   project session-state schema.
3. Nothing disappears silently (REQ-CTX-03). The state holds only what the replaced turns
   say.
4. Every tier is a hypothesis: a switch, a unit test with fictional data, an A/B on the
   long-conversation bench, removal if it brings nothing.
5. Privacy follows the conversation: the state is the person's content, same privacy
   level (in strict mode written by the owned model only), same retention, never logged.
6. Thresholds are chosen for quality: the per-turn budget is set where measured quality
   starts to fall and cost stays reasonable, not at 95 % of the window.

## 4. Mechanism: five tiers

Applied in this order on every turn, each only if the previous ones leave the request
above budget.

### 4.1 Context budget

The calibrated token count of `session_context` is applied to every turn. The budget is
a fraction of the model window and stays compatible with the per-turn cost reservation.
Exceeding it triggers the next tiers, never a refusal (REQ-CTX-01, REQ-CTX-02).

### 4.2 Folding of old large content

Outside the recent window, tool results, fetched pages, search results and file texts are
replaced by a short reference: what (title, file name), where from (address, tool), which
turn, and one line of content. No model call. The full content stays readable through
tier 4.5.

### 4.3 Recent window intact

The last turns are sent verbatim within a token limit (defaults as in projects: 8 turns,
20 000 tokens). A tool call and its result are never separated. The 100-message limit
applies to what is sent to the model, not to the stored history.

### 4.4 Conversation state

Turns leaving the recent window are replaced by a structured state: established facts,
decisions, constraints and preferences the person stated, deliverables produced (with
their links), open questions. It is written by the model incrementally (only the turns
leaving the window, merged into the existing state, never a summary of a summary) and
verified by code: every number, date and proper name in the state must appear in the
turns it replaces; an entry that fails is dropped. The person sees one line when the
state is created or updated (conversation condensed, details retrievable).

### 4.5 Recall

A tool that searches the full stored conversation (folded turns and tool content
included), offered to the model once a compaction has happened, so an exact detail is
read back instead of reconstructed. Lexical search over the stored text first.

## 5. Long-conversation bench

Built before any behaviour change.

- Generated fictional conversations from 20 000 to 300 000 tokens and 20 to 400 messages,
  with facts planted at the start, in the middle and inside tool results; probes for
  exact recall, for combining two distant facts, for a constraint given early (language,
  length, format) honoured late, and for a deliverable made early and changed late.
- Sequential replay of long real conversations from the owner's private set (never in
  the repository), with Atlas's own previous answers in the history.
- Measures: exact recall, constraints kept, task continuity, refusals and errors,
  latency, cost per turn, number of compactions, state entries dropped by verification;
  after 2, 5 and 10 successive compactions.
- Each tier alone, then cumulated, against today (which breaks) and against "send
  everything" below the wall.

## 6. Plan

| Step | Content | Switch | Exit criterion |
|---|---|---|---|
| 0 | Bench | none | curves of recall, constraints, cost and refusals by length on the current release |
| 1 | Tiers 4.1 to 4.3, no model call | `ATLAS_CHAT_CONTEXT` | no length refusal up to 300 000 tokens and 400 messages; recent-window recall unchanged; no loss on the private A/B |
| 2 | Tier 4.4, reusing `session_state` | `ATLAS_CHAT_STATE` | old-fact recall at least equal to "send everything" below the wall; constraints kept after compaction; no unverified entry |
| 3 | Tier 4.5 | `ATLAS_CHAT_RECALL` | folded details recalled exactly, no rise in invented facts |
| 4 | One module for chat, projects and API | none | the project-only code path is deleted |

Steps 1 and 3 add no model call. Step 2 adds one bounded call per compaction on the fast
profile (the owned model in strict mode).

## 7. Not solved by this note

- Information loss remains possible; recall limits it.
- Drift across successive compactions is measured, not excluded.
- A long turn still costs more than a short one; it becomes bounded and predictable.
- Long attached documents keep their own hierarchical summary.

## 8. Sources

- Anthropic, context management: https://www.anthropic.com/news/context-management
- Anthropic, compaction: https://platform.claude.com/docs/en/build-with-claude/compaction
- Anthropic, context editing: https://platform.claude.com/docs/en/build-with-claude/context-editing
- OpenAI, compaction: https://developers.openai.com/api/docs/guides/compaction
- MemGPT (2023): https://arxiv.org/abs/2310.08560; Letta: https://docs.letta.com/letta_memgpt
- Microsoft Agent Framework, compaction: https://learn.microsoft.com/en-gb/agent-framework/agents/conversations/compaction
- LangGraph, memory: https://langchain-ai.github.io/langgraph/how-tos/memory
- Parallel compaction for long-horizon agents (2026 preprint): https://arxiv.org/pdf/2605.23296
- RECAP (2026 preprint): https://arxiv.org/pdf/2611.31258
- SpecCompact (2026 preprint): https://arxiv.org/pdf/2611.06876
- Chroma, Context Rot (July 2025): https://trychroma.com/research/context-rot
