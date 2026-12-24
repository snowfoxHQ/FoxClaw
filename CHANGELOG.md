# Changelog

Changes from the first public release 0.1.0 to the current version, newest first.

Chinese version: [CHANGELOG_CN.md](CHANGELOG_CN.md).

## Unreleased

**Safer credentials and untrusted-content boundaries**

- **Skill credential redaction**: credentials are hidden in skill listings, saves and stored data; save results separately report whether configuration was written and whether credentials were stored, instead of showing success when nothing was saved.
- **Protected MCP and model credentials**: credentials for MCP connections and model access are kept in protected credential storage; credential-bearing connections are refused when the required protection is unavailable. Model connections, connectivity tests and knowledge-base configuration go through protected handling and fail closed instead of falling back to plaintext. Existing plaintext or Base64 credentials migrate automatically to secure storage when read, and existing MCP credentials are also stored securely without losing the original configuration.
- **External content treated as data**: desktop action results and browser page content are labeled by source and treated as data; later permission checks inherit the source label, and perception capabilities return only labeled content instead of raw content.

**Tighter execution governance**

- **One-time confirmation for batch plans**: executing a batch plan requires a fresh user confirmation; an earlier plan identifier alone can no longer bypass confirmation.
- **Skill and execution-mode protection**: skill installation data cannot override the global execution policy; governed execution checks local authorization when taking over an existing task; auto mode adds staleness checks and stricter protection when the service is unavailable; approval information and risk levels stay consistent across processes.
- **Desktop capability fixes**: desktop capabilities are enabled by default with limits on what can be observed; screen capture supports regions and target windows, UI Automation can target a specific window, mouse drag supports start-to-end coordinates, and keyboard shortcuts cover more combinations.

**Truthful results and visible delivery**

- **Verification from real evidence**: verification status is derived from actual execution evidence; evidence and final status are saved with the session and delivered over the stream.
- **Execution results in chat**: the chat view shows execution steps, verification status, the final check result and delivery state.
- **Tighter verification rules**: desktop verification requires a success marker and normalized file evidence; tasks with action records but no evidence are marked as incomplete or partial instead of complete.

**Recovery, idempotency and traceability**

- **Reliable recovery**: recovery status is visible in real time; recovery reliably claims ownership and keeps checking it during execution; resumed work stays bound to the original requester and the same task.
- **HTTP and server-side idempotency**: HTTP requests support idempotency keys and conflict detection; server execution records are saved persistently with tighter state transitions; an inconclusive idempotency lookup no longer triggers a blind resubmit.
- **Tracing and audit**: request tracing keeps the same identity across streaming responses and connection switches; audit records support signature verification and link model-call evidence; concurrent access to local storage is more reliable.
- **Runtime execution-mode switching**: execution mode can be switched from the API and settings panel without restarting the process or disturbing in-flight tasks.

**Computer use**

- **Pluggable backends and optional cloud models**: pluggable computer-use backends with risk-based selection and failure classification, preferring an available backend and falling back to the standard path when none is usable; two-step confirmation binds each one-time confirmation code to the exact candidate action. Cloud backends remain off by default; screenshots can be masked by region before sending (masking fails closed), masked areas can be revealed only through an explicit authorized action, and each cloud call records the backend and a hash of what was sent in the audit trail.
- **Observation authorization**: screen content comes only from explicitly authorized observation scopes; raw screenshots are never exposed through APIs or logs.
- **Step-by-step execution loop**: computer-use tasks can follow a plan one action at a time. The plan is discarded when the screen has changed, and a denied, invalid or failed action stops the run — nothing is retried or substituted automatically.
- **Tighter pre-action checks**: actions are validated against the latest observation before running; UI elements are re-checked for changes, coordinate actions must stay close to a recently located element, sensitive input fields and restricted regions are refused, and high-risk steps always require confirmation.
- **Operating modes and user takeover**: guided, dry-run (plan only, no real input), background (no pointer movement or foreground takeover) and direct-drive modes. Pressing Esc twice or physically using the mouse or keyboard immediately stops model-driven execution; resuming requires explicit confirmation.
- **Instant commands**: common operations such as scrolling, page turning, zooming, tab switching, clicking and typing can be issued directly without a model call.
- **Optional voice input and live preview**: push-to-talk voice input uses a local speech-to-text service and is off by default; live preview is also off by default and keeps every action under the same mode, confirmation and audit rules.
- **Local diagnostics**: per-stage timing and outcome metadata is stored locally without screenshots, action arguments or user text, to spot slower stages and compare improvements.
- **Lower-overhead computer use**: UI element trees and screen text can be read once with only later changes returned, along with stable control references; bounded condition waits let a task pause until expected text or a control appears, reducing repeated full-screen reads. The local suggestion model can prefer element-tree and text understanding and fall back to screenshots when unavailable; cloud screenshots still require explicit opt-in and masking. Physical takeover and emergency stop are now active in the execution path, with explicit confirmation required to resume; step-by-step planning and common instant commands are wired into the same permission and confirmation boundary.

**Opt-in lightweight task semantics**

- **Unified task summary and traceable links (off by default)**: when enabled, a finished task's response includes a read-only task summary covering the goal, entities, constraints, plan, acceptance criteria, verification state and evidence sources. A minimal cross-domain glossary groups common terms such as amount, budget, account, itinerary, file, knowledge and rule, and links entities, constraints, history memories, knowledge-base entries and verification evidence so each conclusion can be traced to its source.
- **Understanding and evidence only**: the layer only organizes information read-only; it never takes part in authorization decisions or changes the final task outcome, and history is treated as reference evidence only. Behavior is unchanged when off.

**Finance, agents and channels**

- **Finance improvements**: finance graph export, category overspend tracing and read-only external reconciliation (reconciliation never writes back to the ledger).
- **Agent collaboration**: task-level shared progress and compact situation summaries, collaboration quality metrics (block rate and average confidence), cross-agent negotiation of conclusions, causal attribution for finance overspend, itinerary visit tracking and replanning, and learning review behavior signals.
- **Opt-in channel confirmation replies**: messaging channels can validate replies containing a confirmation code against the exact pending action, and the code can be used only once; behavior is unchanged when not enabled.
- **Documentation**: added a computer-use backend architecture overview and synced the configuration docs for optional cloud backends.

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
