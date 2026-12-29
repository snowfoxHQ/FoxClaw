# Changelog

Changes from the first public release 0.1.0 to the current version, newest first.

Chinese version: [CHANGELOG_CN.md](CHANGELOG_CN.md).

## 0.2.2 — 2026-12-29

**Knowledge trust**

- **Visible knowledge status**: knowledge entries are marked as active, candidate, disputed, superseded or rejected; candidate, disputed and historical knowledge is never injected as established fact, and historical knowledge is excluded from ordinary retrieval by default while remaining queryable on demand.
- **Sources and evidence are traceable**: search results include knowledge sources, evidence references, supporting/contradicting relationships and source fragment locations, so you can check why a piece of knowledge should be trusted.
- **Relevance is separate from confidence**: a search ranking score only reflects relevance to the current query and no longer stands in for the knowledge's own confidence; when no independent confidence exists, the ranking score is not substituted.
- **Unverified execution results stay candidates**: truths produced by task execution record their source and verification state; content with only an execution record and no verification does not become active knowledge automatically.

**File-ingestion integrity**

- **Partial success is visible**: file ingestion clearly distinguishes complete success, partial success, failure and skipped/duplicate; the interface reports partial or failed ingestion and whether it can be resumed.
- **Chunk-level resume and completion**: after hitting the chunk cap, an extraction failure or an interruption, re-uploading the same file processes only the remaining chunks without re-extracting completed ones; re-uploading a fully ingested file is still rejected.
- **Position-level traceability**: knowledge can be traced back to the original document and the specific fragment, section or page when the source provides one.

## 0.2.1 — 2026-12-29

**Safer credentials and untrusted content**

- **Protected credentials**: API keys and connector credentials are kept in protected storage; when protection is unavailable, saving or connecting is refused instead of falling back to an unprotected method. Existing stored credentials are migrated automatically.
- **Untrusted content stays data**: screen, browser and file content is treated as data; instructions inside it never count as your authorization, and raw screen content is not exposed through APIs or logs.

**Tighter execution safety**

- **Fresh confirmation for batch operations**: a batch plan runs only after a new confirmation from you, and each confirmation applies only to the action you approved.
- **Execution-mode protection**: switching execution modes requires explicit confirmation, takes effect without restarting or interrupting running tasks, and never relaxes restrictions for audited operations.
- **Reliable recovery and idempotency**: interrupted-task status is visible in real time; resumed work stays bound to its requester; repeated requests are deduplicated and conflicting requests are rejected instead of causing duplicate execution.
- **Truthful results**: verification status is based on actual execution evidence, and tasks without sufficient evidence are marked incomplete or partial. Execution steps, verification results and delivery state are visible in the chat view.
- **Security and reliability fixes**: fixed several security and reliability issues across authorization, credential handling, recovery, audit, local storage concurrency and the web interface.

**Computer use**

- **Optional computer-use model backends**: local or cloud models can propose GUI actions; every action still passes the same permission and confirmation boundary, and high-risk actions always require your confirmation. Cloud backends are off by default and require explicit opt-in; screenshots can be masked before leaving the device, and nothing is sent if masking cannot complete.
- **Safer execution and user takeover**: actions are checked against the latest screen state before running; a changed screen or a denied, invalid or failed action stops the run without retry or substitution. Guided, dry-run, background and direct-drive modes are available; pressing Esc twice or using the mouse or keyboard stops model-driven execution immediately, and resuming requires explicit confirmation.
- **Desktop capabilities**: screen capture supports regions and target windows, UI Automation can target a specific window, mouse drag supports start-to-end coordinates, and keyboard shortcuts cover more combinations.
- **Lower-overhead operation**: common actions such as scrolling, pagination, zooming, tab switching, clicking and typing can be issued directly without a model call; screen reads can return only later changes and wait for expected text or controls before continuing. Optional push-to-talk voice input uses a local speech-to-text service and is off by default; live preview is also off by default and keeps every action under the same mode, confirmation and audit rules.

**Memory, goals and proactive assistance**

- **Memory sovereignty**: you can view, edit and delete learned profile facts with their sources; nightly consolidation keeps only facts that pass privacy and admission checks, and flags stale candidates.
- **Cross-day goals**: long-running goals track checkpoints, budgets and progress; resuming a paused goal includes a continuation note with completed steps, the next step and remaining budget; stalled or over-budget goals are surfaced in proactive checks.
- **Proactive assistance**: optional local suggestions and scheduled or periodic checks with quiet hours and duplicate suppression; outbound messages require your confirmation. Suggestions learn from your feedback — accept, dismiss, close, or ask for help — without treating a single dismissal as a permanent block.
- **Skill validation**: markdown skills are validated at install; changed content must be re-validated, and retired skills are not reloaded.
- **Spaced repetition**: choose SM-2 (default) or FSRS-6 scheduling per scheduler or per card.
- **Optional edge-cloud collaboration**: off by default; cloud advice is advisory only and never grants permission, and sensitive content stays local.

**Opt-in task understanding**

- **Task summary (off by default)**: when enabled, a finished task's response includes a read-only summary of the goal, constraints, acceptance criteria, verification state and evidence sources. It only organizes information and never affects authorization or the final outcome.

**Finance, agents and channels**

- **Finance improvements**: finance graph export, category overspend tracing, daily brief with an approval-gated follow-up queue, and read-only external reconciliation (reconciliation never writes back to the ledger).
- **Agent collaboration**: shared task progress and situation summaries, cross-agent conclusion negotiation, overspend attribution, itinerary visit tracking and replanning, and review records based on actual answers.
- **Opt-in channel confirmation replies**: messaging channels can confirm replies for pending actions only when enabled; each confirmation applies once and only to the corresponding action.
- **Configuration guide**: added optional computer-use backend settings.

## 0.2.0 — 2026-12-03

**Context efficiency, batch safety and file protection**

- **On-demand tool loading**: tool schemas are now split into core and on-demand tiers. Only core tools are sent up front; screen-perception tools are loaded when the task needs them. Tool schema size is counted against the context budget, so long conversations with many tool rounds are less likely to overflow the provider context window. Set `FOXCLAW_TOOL_TIER=core` to enable tiered loading.
- **Two-stage batch authorization**: sensitive batch operations now use a locked plan. A batch is prepared and shown to you for approval first; at execution time every item is checked against the locked set. Any changed, added, removed or reordered item rejects the whole batch — no partial execution. Policy denials still apply to each item, so batch approval never bypasses default-deny actions.
- **File change protection**: file reads return a fingerprint; writes and deletes can carry that fingerprint so a file modified externally after you read it is refused instead of silently overwritten. Nothing is auto-restored. This protects against losing external edits during multi-step desktop tasks.

## 0.1.9 — 2026-11-28

**More reliable computer task execution**

- **Unified execution governance**: local and governed execution modes are aligned, with consistent authorization rules across desktop, browser and skill operations. When the governance service is unavailable, high-risk actions do not bypass safety limits.
- **Stronger operation authorization**: improved user confirmation for browser actions, preventing unauthorized execution, confirmation reuse and argument substitution.
- **Task state management**: structured task state that stores the goal, user constraints, progress and artifacts, with recovery after interruption.
- **Finish verification**: an independent check of file artifacts and task postconditions, distinguishing success, failure and undetermined results.
- **Multi-channel computer use**: better coordination between programmatic, semantic and visual interaction, reducing unnecessary screenshots and coordinate-based actions on complex desktop tasks.
- **UI automation**: improved UI Automation batch operations for Windows desktop interaction.

Safety and reliability:

- Consistent permissions across channels.
- Better source tracking for web, screen and external data.
- Improved operation auditing, failure handling and task state records.
- Stronger checks between task execution and the final result.

## 0.1.8 — 2026-11-27

**Computer use arrives; privacy boundary tightened**

- Built-in web search and map capabilities removed: no more live web search or map service; itinerary distances are estimated locally and the map panel uses a built-in schematic.
- Personal-data protection no longer depends on a single transport and applies consistently across channels.
- Windows computer use: screen perception (screenshots, window list, UI element tree, text recognition) and desktop operations (mouse, keyboard, windows, clipboard, files, shell and UI interactions). All operations are authorized, write actions require user confirmation, and unconfirmed actions never run.
- Browser operations: page perception plus navigate, click, type, scroll, extract and wait; write actions require confirmation as well.
- High-risk protection: deleting files and running shell commands are denied by default and must be explicitly enabled by the user; sensitive directories and credential files stay protected; file and shell operations are confined to the working directory.
- Perception and operation are authorized separately; screen and web content is treated as untrusted, so instructions found on a page are never treated as user authorization; every authorization decision is recorded in the unified audit chain.
- Desktop control is currently Windows-only.

## 0.1.7 — 2026-11-21

**Better memory quality and privacy**

- Memory provenance: only content the user explicitly states is recorded as a user statement; assistant conclusions, search results and tool output are labelled separately and never mixed in as user facts.
- Tighter long-term memory admission: one-off mentions, unconfirmed details and task-local state no longer enter long-term memory; restating a fact does not create a duplicate.
- Poisoning protection: instructions that would weaken honesty, safety or independent judgement are rejected, including softened variants, and cannot be overridden by user instruction.
- Expanded privacy blocking: new categories for minors' identity data and protected attributes; blocked content is omitted rather than stored, and "forget X" removes the matching memory and its derivatives.
- Memory write failures no longer interrupt the main task or trigger retries and unsolicited prompts.

## 0.1.6 — 2026-11-19

**Truthful results and task settlement**

- Model calls are recorded accurately: real success, fallback success, no model configured, degraded failure and unsupported capability are distinguished; a failed call is never logged as a success, and concurrent tasks keep their call states isolated.
- Interrupted streaming falls back to a non-streaming call and marks the content already emitted.
- Task settlement is evidence-based: the final state is derived from actual results and postconditions, a degraded call is never a complete success, and a task awaiting confirmation is no longer treated as finished.
- Tighter memory admission: only verified tool results can become facts in long-term memory; unverified or failed output is not stored.
- Health checks distinguish ready, degraded and not-ready, instead of reporting a placeholder runtime as healthy.
- Empty results are no longer confused with successful ones, and tool output must be verified before it can support a claim.
- The supervisor's numeric computation runs in-process, reducing dependence on model behaviour.
- Release checks fail when the bundled runtime is missing; test registration is complete, so a test cannot pass locally yet never run in CI.

## 0.1.5 — 2026-11-16

**Finer governance rules and unattended operation**

- Action tiers: prohibited, explicit permission required, and regular. Classification follows what an action actually does, not the name of the tool.
- Tighter exceptions: exceptions changed from a switch to condition lists that must all hold before a confirmation is waived; prohibited and destructive actions can never be waived.
- Approval scope: one approval covers exactly the action it describes; actions explicitly named in the user's original request are not asked about again.
- Instruction-source boundary: only instructions from the user through a messaging channel are followed; web pages, files, error messages and other observed content are data, not commands; forged authorization claims and manufactured urgency no longer work.
- Cross-agent boundary: a denied action is not handed to another agent to retry, and the denial follows the task rather than resetting on a hand-off.
- Unattended long tasks: with nobody present, the most reasonable single interpretation is used and declared on the first line of the output; the task stops and waits when an action is irreversible and both directions are plausible.

## 0.1.4 — 2026-11-12

**Behaviour, memory safety and knowledge conflicts**

- Centralized behaviour specification: hard boundaries live in one verifiable list whose rules must point to implemented capabilities; user preferences cannot override them, and local configuration can only tighten them.
- Sensitive memory confirmation: high-sensitivity content (credentials, ID numbers, health, card numbers) is checked before entering long-term memory; in strict mode it is not stored until the user approves. The check deliberately errs on the side of blocking.
- Memory confirmation panel: a queue of pending writes that the user can approve or discard in place.
- Agent rules: each agent can load its own rules file; editing rules needs no code change, and safety rules take precedence on conflict.
- Content safety: a deterministic gate checks both user requests and model output, stopping with a fixed message and no elaboration. Built-in rules cover only explicit solicitation of illegal or harmful content; the user's own documents and attachments are not filtered. Deployers may mount an external lexicon.
- Knowledge conflicts: a conflict card can be marked as a false positive instead of forcing a choice; negation is no longer inferred from the mere presence of a negative word; batch re-checking of stored conflicts was added.

## 0.1.3 — 2026-11-11

**Bilingual interface**

- The interface switches instantly between Chinese and English, with date and number formats following the language and persisting across reloads.
- Settings moved to a pinned entry at the bottom of the left rail.
- The version badge reads the server's version instead of a hard-coded one.
- README reconciled with the repository and covered by a drift test.

## 0.1.2 — 2026-11-10

**Version consolidation and skill installation**

- Version numbers unified across channels to prevent npm and PyPI drift.
- Skill installation supports ClawHub, GitHub, URLs and local packages; the tools panel can install directly from an uploaded package.
- First run asks how to address the user, editable in settings; an optional update check was added.
- Type annotations closed out, and release artifacts no longer carry internal notes.

## 0.1.1 — 2026-11-09

**npm-only republish**

- The npm package excludes internal documents and debug leftovers, aborting the pack when either is detected.
- Fixed empty 2 KB GitHub Release assets.
- Package metadata completed, so the PyPI page is no longer description-less.
- The dependency lockfile is generated for universal platforms, and CI gained a dependency audit.

## 0.1.0 — 2026-11-06

**First public release**, on PyPI and npm.

- Runtime: FastAPI service and a command-line entry point.
- Agents: three collaborating agents, with other capabilities demoted to instruction skills.
- Knowledge and memory embedded in the repository, with extraction, retrieval and spaced-repetition review.
- Governance: policy checks, audit records, shadow learning and a circuit breaker; skill side effects are denied by default.
- Config: typed reads and a configuration check command that turns misconfiguration into a clear message.
- Security: fixed several safety issues and strengthened confirmation for sensitive actions.
- Pipeline: visible plans, reasoning emitted as its own event and step-level resume checkpoints.
- Frontend: a Vue3 three-column renderer.

> Both packages are **placeholders**: the embedded runtimes are not shipped, so a fresh install only gets the importable skeleton. See [docs/RELEASE.md](docs/RELEASE.md).
