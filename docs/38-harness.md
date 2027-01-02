# 38. The harness: what it is, its strategy and its limits

Status: describes `main` as of 2027-01-02. Switch values are the code defaults and the
settings shared by staging and production in `infra/instances/common.env`; a value set
only in `staging.env` is marked as a staging trial. When this page and the code disagree,
the code is right and this page is out of date.

Related notes: [34-harness-rules.md](34-harness-rules.md) (the rule counter),
[17-project-mode.md](17-project-mode.md) (project mode and Work),
[31-expectations-ledger.md](31-expectations-ledger.md),
[33-request-constraints.md](33-request-constraints.md),
[36-context-management.md](36-context-management.md).

## 1. What the harness is

The model writes text and tool calls. The harness is everything around it that turns a
request into a result the person can use: it decides which path a turn takes, which tools
the model sees, where those tools run, how a file is published, what is checked before
the result is shown, when the model gets a second attempt, and what the person is told
about the outcome.

Atlas has two kinds of turns.

- **Chat answers.** A plain answer, a researched answer, a drawing or a side-panel app.
  The answer is usually streamed to the person while the model writes it. Checks that
  need the whole answer run only on answers that are not streamed yet (held for their
  checks, or API answers).
- **Work turns.** A turn that must produce a file, run code or act on a machine. It runs
  in the Work loop: an agent loop with declared tools, a sandboxed workspace, publication
  of deliverables and checks on what was published. Work runs in projects, and behind a
  plain chat when the router decides that the request needs it (chat escalation).

Both kinds reach the models through the model gateway, by profile and role, not by model
name (principle 2 of [README.md](README.md)).

```mermaid
flowchart TD
    M[Message] --> P{Project turn?}
    P -- yes --> W
    P -- no --> R{Request router<br/>request_router.py}
    R -- answer, research, drawing, app --> C[Chat pipeline<br/>streamed answer]
    R -- file, run, remote --> W[Work loop<br/>code_mode.py, loop.py]
    W --> T[Declared tools<br/>work_tool_selection.py]
    T --> S[Workspace container<br/>and office engine]
    S --> PUB[Publication<br/>project_document_tools.py]
    PUB --> K{Checks on the file}
    K -- gap and time left --> W
    K -- pass, or bound reached --> F[Final answer]
    F -- proven number gap or<br/>work handed back, once --> W
    F --> U[Person]
    C --> CC[Constraint and number checks<br/>on answers not streamed]
    CC --> U
```

## 2. Strategy

### 2.1 General mechanisms, not rules per case

Requests vary without end; a rule written for one phrasing fails on the next. The harness
therefore follows the principle of [34-harness-rules.md](34-harness-rules.md): code
measures, executes, renders, counts and enforces budgets, privacy and protocols; the
model reads meaning. A word list, a regular expression applied to a person's sentence or
a branch for one case is not accepted as a fix. The accepted changes are a general
mechanism, a measuring instrument, a skill text, the repair of an outage, or a deletion.

`tools/harness_rules.py` counts three kinds of lexical rules in `services/orchestrator/`
and `packages/` (`regex`, `word_tables`, `language_tables`) and compares the totals with
`tools/harness_rules.json`. A total above the baseline fails `tools/prepush.py`; a rise
needs a recorded reason, a decrease needs none. Older lexical rules still exist (for
example the initial tool group of a Work turn, `select_group` in
`services/orchestrator/work_tool_selection.py`); the baseline only lets their number go
down.

### 2.2 Know-how as skills

Know-how learnt from a defect is written as text the model reads, not as code. Built-in
skills live in `skills/<name>/SKILL.md` (front matter: `name`, `runs`, `description`;
then the procedure). The router may name a skill for a turn, and a Work turn can load one
with the `load_skill` tool (`services/orchestrator/skill_tools.py`). Skills are switched
by `ATLAS_SKILLS_ENABLED` (code default off); it is set to `1` in
`common.env`, so skills are offered on staging and in production.

### 2.3 Check the delivered result, by structure

Checks read the result itself (the published file, the rendered page, the numbers of the
answer), not what the model says about it. Code measures what code can measure
(format, pages, tables, formulas and what they read, values, sizes); where meaning is
needed, one bounded model call compares the measured facts with the request. A check
never searches the model's words to decide whether something was delivered: delivery is
known from publication receipts.

### 2.4 One bounded revision with the exact gap

When a check finds a gap that code can prove, the model gets it back with the exact
finding (the cell, the value code computed, the missing requirement) and one bounded
chance to fix it. Each mechanism has its own bound (section 3). Where a revision can be
compared with what it replaces, a worse one is discarded (3.12, 3.13). After the bound,
the result is delivered as it is and the finding is logged.

### 2.5 Carry the task through while time and budget remain

A Work turn asked for a file keeps working toward that file while the turn can still
afford another round and a publication. It stops on its limits (time, cost, steps), or
when another round would not change the outcome (3.6), and the person is then told that
the file was not created and why. An answer that hands the job
back to the person, when the tools could have done it, is sent back once.

### 2.6 Measure, keep what measures better, delete the rest

Every mechanism has a switch, and the switch is kept in the code until measurements
decide. A mechanism that does not improve measured results is turned off and then
deleted. Examples on `main`: the three answer veracity layers (`ATLAS_GROUNDING`,
`ATLAS_UNSOURCED_DETAILS`, `ATLAS_SOURCE_FAITHFULNESS`) are `off` in `common.env` after
measurements showed no quality loss without them and lower latency and cost; the use gate
(`ATLAS_USE_GATE=0`, section 3.15) is off after it reduced stability.

### 2.7 Owner principles

- The result must work for the person: a file that opens, computes and contains what was
  asked, not a file that merely exists.
- No excuses: an obstacle is worked around by another legitimate means; only the steps
  that only the person can take (a password, a choice) are left to them.
- The state shown to the person is the real state: a step is never shown as done when it
  is not, a file is never announced when it was not published, and "verified" is said
  only of a file whose check ran and passed (`services/orchestrator/work_closing.py`).

## 3. Mechanisms in service

Each entry gives what the mechanism does, where it runs, its switch with the code default
and the value on hosted instances, and its bound.

### 3.1 Request router

- **What.** One short model call per plain chat turn decides what the turn asks for:
  `answer`, `research`, `drawing`, `app`, `file`, `run`, `remote` or `other`, with the
  file format and an optional skill. `file`, `run` and `remote` go to Work
  (`WORK_KINDS`). A capability that is absent falls back to one that can deliver (a
  drawing without image generation is drawn as SVG, never refused).
- **Where.** `services/orchestrator/request_router.py`; fallback classifier in
  `router_local.py`.
- **Switch.** `ATLAS_MODEL_ROUTER` (code default off; `1` in `common.env`).
- **Bound.** Two small models on two providers are asked at once with reasoning off; the
  first role is asked again after `ATLAS_MODEL_ROUTER_HEDGE_MS` (default 900 ms); the
  whole decision is bounded by `ATLAS_MODEL_ROUTER_TIMEOUT` (code default 2 s, `4` in
  `common.env`). Without a decision, a local classifier trained on synthetic examples
  decides; the older keyword gates decide only if that classifier is unavailable.

### 3.2 The Work loop

- **What.** One agent loop serves project turns and chat escalation. A chat turn routed
  to Work creates a hidden personal scratch project ("Chats") and a Work session bound to
  the conversation, then runs the same `process_work` as a project turn and streams its
  events into the chat.
- **Where.** `services/orchestrator/code_mode.py` (`process_work`, limits in
  `settings`), `loop.py`, `chat_work.py`. The native loop is the default engine; an
  alternative container engine (`ATLAS_WORK_ENGINE=opencode`) exists and is not used on
  hosted instances.
- **Switches.** `ATLAS_PROJECT_MODE=1` and `ATLAS_CHAT_WORK=1` in `common.env` (both off
  by default in code).
- **Bounds.** Per Work turn: `ATLAS_CODE_MAX_STEPS` 40 tool calls,
  `ATLAS_CODE_MAX_MODEL_CALLS` 41 model calls, `ATLAS_CODE_WALL_SECONDS` 1200 s (a
  session ceiling may lower it), `ATLAS_CODE_COST_EUR` (code default 3, `1` in
  `common.env`). A command has 30 s unless it asks for more, up to what the turn has
  left less the time to answer, or the organisation's `command_seconds` when that is
  lower; of a long output its beginning and its end are kept. A call repeated with the
  same result is stopped after 3 repetitions (`closing.REPEAT_LIMIT`) and the same failure after 5 (`tool_failures.SAME_FAILURE_STOP`);
  the turn then closes with an explanation instead of being cut.

### 3.3 Workspace sandbox

- **What.** Work tools that run code or build files run in a Work container built from
  `infra/docker/Dockerfile.work`, never on the Atlas host (remote tools act on machines
  the person declared, [18-remote-runners.md](18-remote-runners.md)). Office files can
  also be built by the office engine, which runs a script written by the model in its
  own container (no network, read-only, own job directory) and returns a native XLSX, DOCX or PPTX with
  every formula computed and stored.
- **Where.** `services/orchestrator/code_tools.py`, `code_worker.py`, `office_build.py`.
- **Switches.** `ATLAS_WORK_IMAGE` (pinned image id), `ATLAS_WORK_EGRESS=registries`
  (package registries only, through the filtered egress), `ATLAS_WORK_CARRY=1` (the
  workspace persists across turns of a session), `ATLAS_WORK_SAVE=1` (outputs saved to
  the project; overwrites need the owner's approval). `build_office_file` is offered when
  `ATLAS_DOCENGINE_URL` is set (set on both hosted instances).

### 3.4 Tool groups and declarations

- **What.** A Work step declares the core tools (`update_plan`, `request_approval`,
  `switch_tool_group`) and one group: `documents`, `spreadsheets`, `presentations`,
  `code`, `files`, `research` or `remote`. Switching group only changes what the next step
  sees; it grants no authority, and every execution still passes the scoped broker and
  worker checks. In a group that builds files, the delivery tools (`publish_document`,
  and `build_office_file` when offered) are always declared; the rest of the group and
  the extras fill the remaining room and yield first. Only declared tools run: a call to a
  tool the model was not shown is refused with the declared tools of the group and how to
  reach the tool.
- **Where.** `services/orchestrator/work_tool_selection.py`.
- **Switch.** `ATLAS_DELIVERY_TOOLS_DECLARED` (default `1`; `0` restores the earlier
  five-slot cut, where any tool of the current group could run undeclared).
- **Bound.** At most 16 declarations per step (`GATEWAY_CAPACITY`, the gateway limit).

### 3.5 Publication and its argument contract

- **What.** `publish_document` stores a deliverable and returns a receipt only once the
  file is stored and verified, in the format the request names. Workspace files can be
  published by path; the accepted spellings (`/workspace/<path>`, `./<path>`) are
  normalized, fields the path form ignores are dropped, and a refusal names the accepted
  forms and the published suffixes. When the request names one office format, the first
  file delivered must be that format.
- **Where.** `services/orchestrator/project_document_tools.py` (`publish`,
  `workspace_call`).
- **Switch.** None: the contract always holds.

### 3.6 Delivery persistence

- **What.** Whether the requested file exists is a fact code holds (the receipts of the
  turn). A final answer while the file is still missing goes back to the model with that
  fact and the next call to make. If the turn still ends without the file, the answer
  starts with a notice written by code, in the person's language, saying that the file
  was not created and why; lines announcing a file are left out and the content stays as
  an inline fallback.
- **Where.** `services/orchestrator/work_delivery.py`.
- **Switch.** `ATLAS_DELIVERY_PERSIST` (default `1`; `0` restores a single send-back).
- **Bound.** Send-backs stop when the turn can no longer afford a round (time:
  `project_document_tools.repair_fits`; cost and model calls: `loop.turn_budget`), after
  2 consecutive send-backs answered without any tool call (`MAX_IDLE`), or when the same
  refusal came back 2 times for unchanged content (`MAX_SAME_REFUSAL`).

### 3.7 Formula grammar

- **What.** Workbooks built by the renderer are computed by a bounded local evaluator
  that writes each formula's value into the file. It accepts numbers, text, logical
  values, references, the usual operators and a closed list of functions; anything else
  is refused with a named reason. Empty cells are read as Excel reads them. Text that
  looks like a number is never skipped in silence (`formula_requires_numeric_cells`). A
  reference outside a sheet's table is refused (`formula_reference_outside_table`). Sheet
  prefixes follow Excel's grammar, quoted or not; a prefix naming no sheet is refused with
  the sheets that exist.
- **Where.** `packages/doc_render/formulas.py`, `packages/doc_render/spreadsheet.py`.

### 3.8 Workbook substance and dependency checks

- **What.** The evaluator proves that each value is what its formula computes; these
  checks look at whether each formula reads the cells it should, by structure only
  (positions, values, formula tokens; no words). Findings include a range that stops
  before numbers of its own column (`aggregate_range_leaves_out_cells`), a reference to
  the row beside a total (`reference_beside_total`), parallel formulas across sheets where
  one reads a misaligned line (`parallel_reference_misaligned`,
  `parallel_range_misses_row`), a formula whose inputs are all empty
  (`formula_reads_only_empty_cells`), and typed numbers that copy results of another sheet
  instead of referencing them (`value_copied_from_formula`). Models that read a workbook
  (the checks, the closing) are shown each formula with its value and the labelled cells
  it reads, not formula text alone.
- **Where.** `packages/doc_render/references.py`; refusal in
  `services/orchestrator/project_document_tools.py` (`substance_check`); view in
  `deliverable_check.shown_text`.
- **Switches.** `ATLAS_FILE_SUBSTANCE` (default `on`; `off` removes the checks and the
  value view), `ATLAS_FILE_DEPENDENCIES` (default `on`; `off` leaves out the copied-value
  and empty-input rules).
- **Bound.** A finding is refused at publication while the turn has time for the repair,
  at most 3 times per kind and turn (`SUBSTANCE_REFUSALS`), never twice for the same
  bytes. Then the file is published and the findings are logged
  (`publish_kept_after_refusal`); no note is added to the answer.

### 3.9 Recalculation of published workbooks

- **What.** A workbook written by a script carries formulas without results. Before it
  is checked and published, the office engine of the Work container recalculates it; if a
  formula cell has no value, or a value the engine does not compute, the engine's file is
  published instead. Files whose values are already right are published byte for byte.
- **Where.** `services/orchestrator/spreadsheet_values.py`, called from
  `project_document_tools.py`.
- **Switch.** `ATLAS_SPREADSHEET_RECALC` (default `1`).
- **Bound.** 60 s per recalculation (`RECALCULATE_SECONDS`). It never fails a
  publication: a workbook the engine cannot open is published as it was, and logged.

### 3.10 Deliverable check

- **What.** Before a file is announced, code measures it (format, pages, sections, tables
  with columns and rows, pictures drawn, characters the format could not draw, text), and
  one small JSON call compares those facts, the text and, for paged formats, a picture of
  the first page (vision role, not used in strict privacy) with the request and earlier
  messages, and lists what is missing. A new version of an existing file is also compared
  with the current version: an unrequested loss is a gap. The parts that match specific
  details and provided sources against the turn's evidence follow `ATLAS_UNSOURCED_DETAILS`
  and `ATLAS_SOURCE_FAITHFULNESS`, both `off` on hosted instances.
- **Where.** `services/orchestrator/deliverable_check.py`.
- **Switch.** `ATLAS_DELIVERABLE_CHECK` (default `1`).
- **Bound.** The first time gaps are found in a turn, the file is refused once for repair.
  A file published with gaps still open carries them, and the closing instruction makes
  the answer say so.

### 3.11 Expectations ledger

- **What.** One list per deliverable of what the person asked over the whole
  conversation. Each turn the model returns new, changed and removed requirements as JSON;
  code applies the update, and a requirement leaves the list only when the person's
  message explicitly asks it (verified by finding the quoted words in the message). After
  each version, every active requirement is checked: by an executable assertion where
  possible (an element and an interaction in the rendered app, a section, table or slide
  in a document), otherwise by one call to the turn's own profile. A requirement fails
  only on positive evidence. Design: [31-expectations-ledger.md](31-expectations-ledger.md).
- **Where.** `services/orchestrator/expectations.py`.
- **Switch.** `ATLAS_EXPECTATIONS` (default `1`).
- **Bound.** At most 2 repairs within the turn's time (`MAX_REPAIRS`); a document or a
  deck once, shared with the deliverable check. A version delivered with requirements
  still unmet names them.

### 3.12 Request constraints

- **What.** Form constraints of a reply (begin with given words, one sentence, the
  answer alone, a word not to use, an order of titles) are read, checked on the reply's
  structured view, and repaired once. Repairs that need no model are made by code; in
  `full` mode, one model reading, one verifier call and one rewrite cover the rest, and
  the rewrite is kept only when it meets strictly more constraints and breaks none that
  passed. Unmet constraints are logged, never written into the reply. Design:
  [33-request-constraints.md](33-request-constraints.md).
- **Where.** `services/orchestrator/constraints/` (`pipeline.py`).
- **Switch.** `ATLAS_ANSWER_CONSTRAINTS` (`off`, `code` the code default, `full`; `full` in
  `common.env`). In strict privacy, `full` falls back to `code` unless
  `ATLAS_OWNED_MODEL_REVIEW=on`.
- **Bound.** One pass per turn, never a loop. A streamed reply is not checked.

### 3.13 Number provenance and revision of answers

- **What.** Numbers an answer presents as results are confronted with what the turn
  holds. A gap is only what code can prove: a written calculation that does not hold, a
  total that is not the sum of the amounts listed just before it, or a number stated with
  a delivered workbook's label that is none of that label's values. In a Work turn,
  values the person gives as data in the request are also looked for in the delivered
  files; one found in none of them is a gap. Structural guards keep dates, times, ranges,
  years, small whole numbers and counts the file's structure already satisfies out of
  that check.
- **Where.** `services/orchestrator/number_provenance.py`, `answer_numbers.py`,
  `loop.py`.
- **Switch.** `ATLAS_NUMBER_PROVENANCE` (`off` the code default, `log`, `revise`;
  `revise` in `common.env`).
- **Bound.** An answer with gaps goes back once with each gap and the value code
  computed. A Work answer goes back through the loop, with its tools, so the model may
  fix and republish the file; if no file was published since and the revision has more
  proven gaps, the first answer is kept (`number_revision_discarded`). A chat answer not
  yet sent gets one rewrite, kept only when it removes gaps and keeps the answer's links.
  A streamed chat answer is never rewritten. Each turn logs one line with the counts.

### 3.14 Hand-off review

- **What.** When a turn used tools, one short call reads the final answer and says
  whether it asks the person to do something the assistant could have done with its
  tools, or leaves out a requested part the tools could give. If so, the model gets one
  more round with that task. Physical actions, secrets only the person has, and choices
  that are theirs do not count.
- **Where.** `services/orchestrator/handoff_review.py`.
- **Switch.** `ATLAS_HANDOFF_REVIEW` (default `on`; requires `ATLAS_MODEL_ROUTER=1`).
- **Bound.** One review per turn, 8 s, skipped when less than 25 s remain.

### 3.15 Chat-escalated Work time

- **What.** A file or a run asked in a plain chat gets the Work time of a project: the
  chat stream's deadline becomes the Work limit plus 25 s for the chat to close the turn
  (at least the chat's 300 s allowance), and Work ends before it, so the turn closes with
  its answer or its explanation instead of a cut stream. A Work run stopped by the model
  service is run once more when at least 90 s of Work time remain.
- **Where.** `services/orchestrator/chat_work.py`.
- **Switch.** `ATLAS_CHAT_WORK_FULL_TIME` (default `1`; `0` keeps the 300 s chat
  allowance).

### 3.16 Use instruments and the use gate (gate off)

- **What.** `use_file` opens a workspace office file in the office engine: a workbook is
  recalculated, optionally after edits made on a copy, and every formula's value comes
  back with what the edits changed; a document, deck or PDF is laid out into pages that
  are counted, read and optionally drawn. `use_app` opens a workspace HTML file in a
  headless browser and runs the agent's steps. The original file is never modified, and
  each result carries the sha256 of the bytes used. The use gate refuses a publication
  once until the agent has used the current content of the file.
- **Where.** `services/orchestrator/use_tools.py`, `use_evidence.py`.
- **Switches.** `ATLAS_USE_TOOLS` (default `on`). `ATLAS_USE_GATE` (code default `1`,
  **`0` in `common.env`: off on staging and production**). With the gate off, the use
  instruments are not added to the file-building groups, so a Work turn that builds a
  file is not shown them; recalculation at publication (3.9) and the publish contract
  (3.5) do not depend on the gate.
- **Why off.** On staging the gate moved file builds toward workspace scripts. Files
  stayed correct on the substance bench, but deck design and turn stability regressed
  across three acceptance batteries. It stays off until a measured design replaces it.

### 3.17 Invisible review

- **What.** Findings of review checks are never appended to the answer as a service note
  or a marker. A check may correct the answer through its bounded revision, or leave it
  unchanged; suppressed findings are logged with the check name, a count and the outcome,
  never with answer text.
- **Where.** `services/orchestrator/invisible_review.py`.
- **Switch.** `ATLAS_INVISIBLE_REVIEW` (default `on`).

### 3.18 Context management

- **What.** Projects count tokens against the model window, compact at 60 %, warn at 80 %
  and refuse at 95 %; the most recent turns (`ATLAS_CONTEXT_RECENT_TURNS`, default 8)
  within `ATLAS_CONTEXT_RECENT_TOKENS` (default 20 000 tokens) are kept verbatim; older
  turns are replaced by a session state (decisions, facts, open questions, files, plan).
  For long chats, the tiers of [36-context-management.md](36-context-management.md) are
  switched by
  `ATLAS_CHAT_CONTEXT`, `ATLAS_CHAT_STATE` and `ATLAS_CHAT_RECALL` (all off by default;
  `ATLAS_CHAT_CONTEXT=on` in `staging.env` only). API callers can opt in to trimming of
  old tool outputs with the header `X-Atlas-Context-Trim: on`.
- **Where.** `packages/session_context.py`, `packages/session_state.py`,
  `packages/chat_context.py`, `services/orchestrator/context_trim.py`.

### 3.19 Examiner

- **What.** A delivered result is presumed not done until proven. An exam is written from
  the person's own messages, before and without seeing the work, and audited against
  their words by a second model. Code then describes every delivered file without judging
  it (the observation: every cell of a workbook with its formula and the result the office
  engine recomputes, each slide of a deck, the paragraphs, tables and rendered pages of a
  document, what a web page shows in the browser, the size and colours of an image, the
  run of a code tree's tests). A model of another family than the one that did the work
  judges each check of the exam on that observation; it may use the files by structured
  actions only (a workbook what-if, steps on a web page, a look at one picture or rendered
  page) and answers `proven`, `failed` or `not_proven` with its evidence. Every failure is
  read again by a second reader (confirmed, overturned or unclear). A check that could not
  run is `not_proven`, never `proven`.
  Overall: `failed` when a critical check failed or nothing was delivered although a file
  was asked, `partial` when a secondary check failed or a critical one is not proven,
  `proven` otherwise; `not_proven` when nothing could be established and
  `not_applicable` when no file was asked or delivered.
- **It decides the turn** (`govern`, both hosted instances). The writer receives the exam
  as its definition of done. The files are examined before the final answer; a failure
  goes back with what was expected and what was observed, as long as the turn can pay a
  repair, another examination and the reply. Repairs stop when a round proves nothing
  more, when a check was already sent back the allowed number of times, or when they have
  taken their share of the turn. The best examined version is the one delivered. The reply
  is written from the evidence, and code adds the checks that failed or could not be
  verified. Whatever exists is delivered with its real state; only a turn that leaves
  nothing usable ends failed.
- **When it stands aside.** With no independent model at the turn's privacy level, or when
  it could not judge, the checks of 3.10 and the following sections work as before.
- **Where.** `services/orchestrator/examiner.py` (the logic, usable offline on a folder
  of files and a list of messages), `examiner_observe.py`, `examiner_turn.py` (the turn,
  the gateway calls, the instruments), `examiner_govern.py` (repairs, best version, reply,
  state), `examiner_store.py` (results kept 30 days under `$ATLAS_DATA_DIR/examiner`).
- **Switches.** `ATLAS_EXAMINER` (`govern` in `common.env`; `shadow` records and changes
  nothing; default `off`). The reading profiles are the roles `examiner` and
  `examiner_second` of `picture_roles` in `services/model-gateway/routing.yaml`;
  `ATLAS_EXAMINER_PROFILE` and `ATLAS_EXAMINER_SECOND_PROFILE` name others.
- **Not covered yet.** App and drawing turns answered in the chat (`app_turn.py`) and chat
  answers without a file.

### 3.20 Permanent supervisor and projects led to their end (trial)

- **Why.** One turn has limits; a project does not. Work that needs many turns was held in
  one turn's plan and forgotten with it, and the person had to come back to ask for the
  rest.
- **The supervisor.** A plain program, one per person, over the projects they chose. It
  reads what is already stored and calls no model while nothing moves. It can start an
  interrupted turn again, answer a question the person's own words already settle, or tell
  the person. It asks a model one bounded question per finished turn: how did it end? It
  approves nothing outside the project and raises no ceiling.
- **The specification.** In a project led to its end, the author first publishes a file the
  person can read and change: the goal, what is expected, the decisions taken, what is
  still open, and the stages as a task list. Every turn reads it as it stands. A stage is
  ticked only when someone who did not make it has tried it; a tick written by the author
  counts for nothing.
- **The review.** After a turn that delivered files, five roles that are not the author
  look at the product: one uses it as the person would; one reads the source and lists
  what will go wrong; two readers sort the reports against what earlier reviews already
  asked for; another tries to show that each report is wrong, by using the product; a
  witness without the source says whether what was done shows what is reported. Only what
  stands is sent to the author, with what was expected and the cause. What showed a defect
  is done again on the corrected files. A program is started in a workspace of the
  reviewer's own, without network; a review in which something could not be tried and
  nothing was proven does not count as a clean one.
- **After a restart.** A question or a review that was under way is written on the
  conversation's record until its result comes back, and given again once the service is
  back.
- **The end.** Two fresh reviews in a row that prove nothing important (one for a stage
  that has another after it), two corrections in a row that solve nothing, or the amount
  spent. The person is told which, with what is left. There is no limit of time, steps or
  turns.
- **Rights.** New versions of the project's own files are applied without a card, since
  every version is kept. A deletion, a command on a machine, a repository and a connector
  keep their approval.
- **Where.** `services/retrieval/project_supervision.py`, `project_activity.py`,
  `project_lead.py` (what a review leads to), `project_stages.py` (the specification);
  `services/orchestrator/project_supervisor.py`, `project_lead.py`, `critic.py`.
- **Switches.** `ATLAS_SUPERVISOR` and `ATLAS_SUPERVISOR_LEADS` (both off by default and
  set in no shared settings file: trial instance only), `ATLAS_LEAD_EUR` (default 10: what
  the turns and the reviews may cost together since the person's own last message). The
  organisation's daily and monthly model ceilings apply as well: the operator sets them
  with `python3 -m services.retrieval.project_install --daily-model-eur`,
  `--monthly-model-eur`, `--turn-cost-eur` and `--command-seconds`.
- **Known limits.** A review costs about 0.3 EUR (measured on a one-page app and on a
  program of several files) and takes about four minutes. Reviews do not find everything at once, so corrections come in
  several rounds. Remarks on how a product looks cannot be refuted by using it and do not
  converge. A project kept on owned servers only is not reviewed, for lack of a second
  model.

## 4. How it is measured

- **Unit and integration tests in CI** (`make lint`, `make typecheck`, `make test`, the
  `verify-*` gates), without live model calls. The mechanisms above are tested with inputs
  built from invented data (workbooks, answers, tool results).
- **Harness rule counters.** `tools/harness_rules.py --check` runs before every push
  (`tools/prepush.py`): lexical rules may not grow without a recorded reason.
- **Staging acceptance battery.** Every release goes to staging first and passes a
  battery of real multi-turn requests through the public interface and the API (research
  with sources, attached documents, pictures, API keys, project turns with deliverables),
  at each privacy level. Delivered files are opened and read, not counted.
- **Substance bench.** For files that compute, a bench opens each delivered workbook,
  recomputes its totals from the data the request imposed, and edits an input on a copy
  to check that the results follow. A file that only looks right fails it.
- **A/B on the same build.** For accounts listed in `ATLAS_EXPERIMENT_ACCOUNTS` (staging
  only), the request header `X-Atlas-Experiment` turns named harness switches on or off
  for that request, echoed in `X-Atlas-Experiment-Applied`
  (`services/orchestrator/experiments.py`). A mechanism is kept only when its arm
  measures better, and removed when it does not.
- **Promotion.** Production receives a release only after these pass on staging and the
  owner approves the promotion. Settings meant for both instances live in
  `infra/instances/common.env`, so production never runs a configuration that staging did
  not.

## 5. Limitations

These are the current, known limits. They are stated so that nobody relies on the harness
for more than it does.

- **Model limits.** Atlas runs on open-weight models. Choices that need judgement (which
  category an ambiguous item belongs to, how to structure a document) are the model's, and
  the harness cannot make them right. Application logic the model writes (a game rule, a
  calculation in an app) is checked by rendering and by the expectations ledger, which
  can show that an element exists and reacts, not that its logic is correct in every case.
- **Structure is not meaning.** The workbook checks find formulas that read the wrong
  shape (a row off, a misaligned sheet, a copied value). A formula with the right shape
  that computes the wrong concept (a margin computed on the wrong base, a sum of the right
  column for the wrong period) passes them.
- **Presence, not position.** Values given in the request are checked for presence in
  the delivered files, not for being in the right cell or role. Number provenance proves
  contradictions only; a number that is merely unsupported is not a gap.
- **False positives.** Structural checks can flag a correct file (a typed value that
  legitimately equals a result elsewhere). Refusals are therefore bounded (3.8, 3.10);
  after the bound the file is published and the finding is logged, which also means a
  real defect can pass after the bound.
- **Pictures by code are fragile.** Drawings made as SVG by the model
  ([21-pictures-by-code.md](21-pictures-by-code.md)) depend on its spatial skill; checks
  can see that a picture was drawn, not that it looks right.
- **Streamed answers cannot be revised.** A chat answer shown while it is written is
  never rewritten afterwards: constraint repairs and number revisions apply only to
  answers that are not streamed, and to Work answers.
- **One revision per answer.** Each check gets one bounded revision (or the small number
  stated in section 3). What is still wrong after it is delivered.
- **Ceilings per turn.** A Work turn stops at 40 tool calls, 41 model calls, 1200 s (or
  the session ceiling) and 1.50 EUR on hosted instances; a chat turn reserves 0.10 EUR
  (0.30 EUR with attachments) against the person's budget (`chat_api.py`), and monthly
  caps apply per person and per instance (`ATLAS_USER_MONTHLY_EUR`,
  `ATLAS_GLOBAL_MONTHLY_EUR`). A large task can reach these limits; the turn then closes
  with an explanation, and delivers what it made with its real state. Calls made at the
  same time count one by one towards the 40.
- **Latency.** Checks, refusals and repairs add time to Work turns: a refused file costs
  another writing call and another publication. The router adds a bounded call to every
  chat turn.
- **Long chats in production.** With `ATLAS_CHAT_CONTEXT` off in production, a chat sends
  its whole history; very long chats can reach the per-turn cost reservation or the
  request schema limit of 100 messages (measured in
  [36-context-management.md](36-context-management.md)). The fix is a staging trial.
- **Lexical rules remain.** The rule counter shows that older word lists and regular
  expressions still exist in `services/orchestrator/` and `packages/`; they are being
  reduced, not gone.
- **Switches that exist but are off.** `ATLAS_USE_GATE`, `ATLAS_GROUNDING`,
  `ATLAS_UNSOURCED_DETAILS`, `ATLAS_SOURCE_FAITHFULNESS`, `ATLAS_DOCUMENT_WORK`,
  `ATLAS_CHAT_STATE`, `ATLAS_CHAT_RECALL` are off on hosted instances;
  `ATLAS_CHAT_CONTEXT` is on in staging only. Their code is
  documented here and in its modules so that it is not mistaken for active behaviour.

## 6. Where to look

| Area | Code | Notes |
|---|---|---|
| Routing | `services/orchestrator/request_router.py`, `router_local.py` | |
| Work loop and limits | `services/orchestrator/code_mode.py`, `loop.py`, `closing.py`, `tool_failures.py` | [17-project-mode.md](17-project-mode.md) |
| Chat escalation | `services/orchestrator/chat_work.py` | |
| Tool declarations | `services/orchestrator/work_tool_selection.py` | |
| Workspace and office engine | `services/orchestrator/code_tools.py`, `code_worker.py`, `office_build.py`, `infra/docker/Dockerfile.work` | |
| Publication and delivery | `services/orchestrator/project_document_tools.py`, `work_delivery.py`, `work_closing.py`, `spreadsheet_values.py` | [deliverable-previews.md](deliverable-previews.md) |
| Workbook computation and substance | `packages/doc_render/formulas.py`, `references.py`, `spreadsheet.py` | |
| Checks on files | `services/orchestrator/deliverable_check.py`, `expectations.py` | [31-expectations-ledger.md](31-expectations-ledger.md) |
| Checks on answers | `services/orchestrator/constraints/`, `number_provenance.py`, `answer_numbers.py`, `handoff_review.py`, `invisible_review.py` | [33-request-constraints.md](33-request-constraints.md) |
| Use instruments | `services/orchestrator/use_tools.py`, `use_evidence.py` | |
| Examiner | `services/orchestrator/examiner.py`, `examiner_turn.py`, `examiner_govern.py` | |
| Supervisor and led projects | `services/retrieval/project_supervision.py`, `project_lead.py`, `project_stages.py`, `services/orchestrator/critic.py` | |
| Context | `packages/session_context.py`, `packages/chat_context.py`, `services/orchestrator/context_trim.py` | [36-context-management.md](36-context-management.md) |
| Skills | `skills/*/SKILL.md`, `services/orchestrator/skill_tools.py` | |
| Switches | `infra/instances/common.env`, `staging.env`, `production.env`, `services/orchestrator/experiments.py` | |
| Rule counter | `tools/harness_rules.py`, `tools/harness_rules.json` | [34-harness-rules.md](34-harness-rules.md) |
