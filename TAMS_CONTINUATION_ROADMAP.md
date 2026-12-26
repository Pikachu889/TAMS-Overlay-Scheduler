# TAMS Continuation Roadmap (Revised)

## Full-scale distributed file transfer prototype with Discord and Telegram adapters

## Product intent

Build a local application that can **select a large file**, split its bytes into indexed chunks, **distribute those chunks across authorized destinations on Discord and Telegram**, retrieve them, and **reconstruct the original file** byte-for-byte. Preserve the original filename and extension. Chunking is format-agnostic. Mark a transfer **verified** only when the reconstructed size and whole-file SHA-256 match the local manifest.

The scale target: **the user should be able to upload big files** (single-class "large" files, e.g., multi-hundred-MB to low-single-digit GB, not a 10 KB toy file). Chunk sizes should be chosen per provider capability (e.g., near Telegram's hosted-API caps, conservative for Discord webhooks), not stuck at demo-scale sizes. Distribution across destinations and providers is a first-class feature — that is exactly what TAMS and RR scheduling are for, and it is what makes this a _computer networks_ project rather than a file-uploader project.

Keep the existing Python TAMS core as the starting point. The video uses Node.js and React, but that is not a reason to replace the current implementation. First establish a local service/interface boundary around the Python core; choose the smallest UI stack that fits the repository and team. The intended flow: 
Local UI -> local transfer service -> TAMS scheduler -> provider adapter
                 |                         |               |-- Discord (multi-destination)
                 |                         |               |-- Telegram (multi-destination)
                 +-- local manifest/catalog+-- rate state  +-- future provider


The local manifest is authoritative for chunk order, integrity, and transfer state. Remote messages are transport references; the manifest is the catalog.

## Scope and compliance attitude

- This is a **course prototype, tested in channels the team owns**, not a public service. There is no promise of long-term retention, durability, privacy, or availability from Discord or Telegram, and none should be claimed in the writeup.
- **Distributing chunks across multiple channels/bots/providers is expected and encouraged.** It demonstrates multipath transport, load balancing, and per-route health — core networking concepts. It also incidentally spreads usage; that is fine for a bounded educational experiment in our own destinations.
- **Rate limits are handled by the transport layer, not feared.** Parse `Retry-After`/429 bodies, implement cooldown and rerouting, and measure it — this is a _feature_ to demonstrate, not an obstacle to tiptoe around.
- Still apply ordinary care: use documented APIs and official bot/webhook credentials the team controls; do not automate personal user accounts or use self-bots (those carry real account risk for the student running it).
- Secrets hygiene stays: tokens and webhook URLs never go into the database, logs, screenshots, or the final report.
- The final report should honestly label chat platforms as "not designed for storage" while explaining that the project demonstrates _transport_, reliability, and scheduling over them.

## Facts to validate during implementation

- Telegram hosted Bot API: documents general files up to 50 MB send and `getFile` downloads up to 20 MB. Chunk sizes should be chosen with the **download** cap in mind. Recheck official docs if behavior differs.
- Discord webhooks: confirm attachment listing/retrieval mechanics with a bot token (reading via webhook alone may be insufficient). Determine this early; if readback is painful, document a bot-based retrieval path.
- Rate-limit values change; parse response headers/bodies rather than hardcoding quotas. Discord provides `X-RateLimit-*` headers; Telegram uses 429 with `retry_after`.
- Distinguish **bytes uploaded, bytes downloaded, and hash-verified bytes** in all reports. Goodput under rate limiting is one of the most interesting measurements for a networks report.
- Retention is not guaranteed by either platform; a failed readback mid-transfer should mean a resumable re-transfer of affected chunks, not data loss (the local copy and manifest survive).

## Phase 0 — Project framing

**Goal:** agree on scope as a networks-course deliverable.

**Work:** record target file sizes (small → large), allowed destinations, demo scenario, and what the report claims. Confirm Discord and Telegram credential setup and retrieval feasibility. Decide per-provider chunk sizes.

**Exit check:** a one-page spec: file-size targets, destination list, chunk sizes, retrieval path per provider, and the networking concepts to be demonstrated (multipath, scheduling under asymmetric rate limits, reliability via hashes, resumability).

## Phase 1 — Inspect the code and define contracts

**Goal:** provider-neutral architecture for full-scale transfers without rewriting working TAMS code.

**Work:** map the existing runner, chunker, adapters, schedulers, telemetry, and charts. Define provider operations: upload, lookup/list, download, delete. Define result/error types carrying retry timing and rate-limit scope (per-destination vs global). Define a versioned local manifest: transfer ID, filename, size, MIME hint, chunk size/count, per-chunk and whole-file hashes, provider/destination references, timestamps, state. Keep credentials out of the manifest.

**Exit check:** contracts fit the existing Python project; errors carry provider retry information; nothing prevents resuming an interrupted multi-GB transfer.

## Phase 2 — Local chunking and integrity at full scale

**Goal:** prove reliable round-trip reconstruction for **large files** without a network provider first.

**Work:** streaming chunk read/write (never load the whole file in memory), configurable chunk size, chunk and whole-file SHA-256, atomic manifest updates, reassembly by index, verified atomic move into place. Test with generated multi-GB files. Cover empty/one-byte files, boundary cases, missing/duplicate/corrupt/out-of-order chunks, cancellation, overwrite, and **resume after interruption mid-file**.

**Acceptance:** a multi-hundred-MB file and a multi-GB file both reconstruct byte-for-byte; an interrupted transfer resumes without re-sending completed chunks; corrupt input never yields "verified."

## Phase 3 — Provider feasibility spikes

**Goal:** validate upload and retrieval mechanics per provider at real chunk sizes.

**Work:** for each provider, post chunks at the intended chunk size to each authorized destination, capture references, retrieve, and hash-verify. Confirm per-destination vs shared rate-limit behavior empirically (documented + observed). For Discord, settle the bot-vs-webhook retrieval question. Observe 429 behavior and response headers; record them.

**Exit check:** per-provider capability matrix: upload, list, download, delete, file limits, observed rate-limit scope/timing. Anything unsupported stays visibly unsupported.

## Phase 4 — Provider adapters and durable transfer state

**Goal:** production-ish adapters with resumable state.

**Work:** implement confirmed operations behind the Phase 1 contract. Persist manifest and remote references with schema versioning and atomic writes, updated per chunk. Normalize timeouts, 429s, permission errors, missing files, checksum failures. Bounded retries honoring `retry_after`/`Retry-After`. Chunk records must be idempotent and restart-safe: after a crash, incomplete chunks are retried, completed chunks are not re-sent, and nothing is falsely marked complete.

**Exit check:** adapters pass mocked tests plus small live round trips; kill/restart mid-transfer resumes correctly.

## Phase 5 — TAMS scheduling across providers and destinations

**Goal:** the heart of the project — schedule chunk distribution across multiple destinations and both providers under observed rate limits, and retrieve efficiently.

**Work:** build (or extend) scheduling on route health, per-route rate-limit state, cooldowns, and destination capability. TAMS decides _which chunks go where_ (distribution policy: striping, capacity-aware placement); during retrieval, RR (or an informed ordering) fetches chunks from their recorded destinations, potentially concurrently across providers. Rerouting on cooldown is expected behavior, not an exception path. Compare both schedulers first against deterministic mock rate limits, then a small live run, then the full demo run.

**Acceptance test scenarios:** success, 429/cooldown and reroute, timeout, malformed response, permission error, restart/resume mid-stream, duplicate response, per-destination limit vs shared/global limit. Retrieval under simulated provider outage (one destination down, chunks recovered from others if striped, or transfer re-sent for lost chunks).

**Exit check:** a full upload+download round trip of a large file across both providers with multiple destinations each, hash-verified. This phase _is_ the course deliverable's core.

## Phase 6 — Local user interface

**Goal:** demonstrate the system without command-line archaeology.

**Work:** file picker, destination selection, chunk-size display, start/pause/resume/cancel, progress (chunks sent per destination, current throughput, cooldown status), transfer history, verified-save confirmation, clear failure display with per-chunk state. Local database, OS secret storage where practical. Fine to keep this minimal — a clean two-pane UI is enough.

**Exit check:** a user completes a large verified transfer end-to-end.

## Phase 7 — Robustness and security pass

**Goal:** don't lose the demo to silly failures.

**Work:** validate paths and remote names; prevent traversal; cap concurrency sensibly; atomic writes; redacted logs; no file contents in logs; cancellation cleanup; malformed-manifest handling. Document provider access and retention limits for the report.

**Exit check:** documented cases fail safely; logs contain no secret values or file contents.

## Phase 8 — End-to-end evaluation and demo

**Goal:** produce the numbers and the demo for the report.

**Work:** test matrix: tiny files, boundary files, multi-chunk, multi-GB, varied formats, mock and live. Separate uploaded vs downloaded vs verified bytes; record duration, throughput per provider, reroute counts, 429 counts and their handling, failure recovery. Include **at least one headline run**: a large file distributed across both providers and multiple destinations, interrupted and resumed mid-transfer, reconstructed and hash-verified. A short demo video or live demo.

**Exit check:** every "completed" claim has a hash check; results note mode (mock/live) and honest limitations (retention, provider ToS ambiguity, per-platform caps).

## Phase 9 — Package, document, and present

**Work:** install guide, configuration with secret rotation, project report section on architecture and network concepts demonstrated (multipath transfer, scheduling under heterogeneous rate limits, reliability, resumability), clean-environment setup check, demo instructions.

## AI agent and coding-tool instructions

These instructions apply to Antigravity, CommandCode, Copilot, OpenCode, and any other coding agent.

1. Read `README.md`, this roadmap, `AGENTS.md` if present, and relevant code for the requested phase.
2. Work on **one phase and one bounded task at a time**. Preserve existing experiments and user changes.
3. Before coding, generate a phase prompt from the template below, including concrete repository paths after inspection; do not invent files, APIs, credentials, or results.
4. If a prerequisite, provider capability, or design choice is unclear, stop and ask. Never put secrets in prompts, output, screenshots, manifests, or logs.
5. Use documented official APIs. No self-bots or user-token automation; use the team's own bot/webhook credentials. Honor `Retry-After`/`retry_after` timing — pausing on 429 and rerouting to another authorized destination during cooldown is expected transport behavior.
6. Prefer small changes; keep the Python architecture unless the human approves a stack change. State any new dependencies.
7. State exact validation commands; don't claim tests passed without output.
8. Before editing, report intended files; after editing, report changes, results, limitations, and confirm no secret or unrelated user change was touched. Don't commit/push unless asked.
9. The human confirms each phase's exit check before the next phase. Only one tool edits a given file at a time; integrate on one canonical branch.

### Prompt template for each phase
You are implementing TAMS phase <number and title> only.

Read first: README.md, TAMS_CONTINUATION_ROADMAP.md, any applicable AGENTS.md, and the relevant existing source files.

Goal:
<one user-visible or testable outcome>

Prerequisites and approved decisions:
<completed phase gates, capability findings, and human decisions>

Repository facts:
<actual current files/interfaces found; do not assume>

Allowed scope:
<exact files or modules that may change>
Out of scope:
<later phases, unrelated refactors, unsupported provider features>

Constraints:
- Use documented APIs; honor provider rate-limit timing and cooldown behavior.
- No secret values in code, chat, logs, tests, or output.
- Preserve unrelated user changes and existing experiment evidence.
- Live traffic uses the team's own credentials and destinations as already approved for this course project.

Acceptance criteria:
<observable checks from this phase's exit criteria>

Validation:
<exact commands/checks; distinguish commands not run>

First return a short implementation plan with files to change and unresolved blockers. If prerequisites or API capabilities are not proven, stop and ask. Otherwise implement only this scope, validate it, and report changed files, results, limitations, and secret-safety confirmation. Do not commit or proceed to another phase.






## Short delivery order

Run Phases 0–1 quickly to settle provider retrieval mechanics and chunk sizes. Then local integrity at real scale (Phase 2) with multi-GB-friendly streaming, provider spikes (Phase 3), adapters with resume (Phase 4), and put the most time into **Phase 5** — TAMS scheduling with distribution across destinations and rate-aware rerouting, since that is the networking contribution. UI and hardening follow. The evaluation (Phase 8) should feature one large interrupted-and-resumed, hash-verified transfer across both providers. Start chunk size at provider-appropriate values from the beginning; adjust from observed rate-limit behavior, not from the old demo-scale 512 KiB.

---

**Summary of changes from the previous version:** removed the "quota evasion" framing and the hard prohibition on distributing chunks to evade caps — multi-destination distribution is now the _feature_ being demonstrated, not a risk; raised scale targets from tiny test files to large/multi-GB transfers with streaming and resumability; softened live-traffic approval from per-action to "the team's own credentials and destinations, already approved for the course project"; kept secrets hygiene and documented-API usage since they protect the _students'_ accounts, not just the platforms; retained the phased structure but re-focused Phase 2, 5, and 8 on full-scale, resumable, multi-provider transfers suitable for a computer networks course report.
## Phase 10 — Improve the interface

**Goal** Improve the existing local browser interface for everyday use.

**Deliverables** Add drag and drop and a file picker, responsive layouts, clear transfer details, throughput graphs and estimated completion time when enough data is available. Show accessible status messages and offer light and dark themes.

**Acceptance** A user can select a file, follow progress and locate the verified output on desktop and narrow screens. Unknown estimates are shown as unavailable.

**Agent prompt** Inspect `src/tams/ui_static.html` and `src/tams/ui_service.py`. Propose the smallest interface changes for file selection and progress, then implement the approved scope with accessible controls and clear error states.

## Phase 11 — File library

**Goal** Make previous transfers easy to find and retrieve.

**Deliverables** Extend the local history with search, filters, sorting, transfer details, verification status and a retrieval action. Consider categories and manifest import/export with clear handling of missing remote references.

**Acceptance** A user can find a completed transfer and retrieve its verified file. Incomplete records display their actual state.

**Agent prompt** Inspect the history store and manifest schema. Define any required migration and implement one library workflow at a time, preserving existing records.

## Phase 12 — Scheduling analysis

**Goal** Make scheduling choices understandable through comparable experiments.

**Deliverables** Compare TAMS and Round-Robin using identical local simulated workloads. Show observed upload and download durations, destination availability and estimates with their uncertainty. Respect documented provider limits and shared cooldowns.

**Acceptance** Results identify the workload and policy, distinguish simulated from live measurements and show repeatable comparisons without assuming a performance gain.

**Agent prompt** Review `src/tams/multipath_scheduler.py` and the saved evaluation artifacts. Propose a bounded local comparison and report actual results with limitations.

## Phase 13 — Batch transfers

**Goal** Manage several files from one local queue.

**Deliverables** Add multi-file selection, persistent per-file jobs, aggregate progress, individual pause/resume/cancel controls and restart recovery. Display failures separately for each file.

**Acceptance** After restarting, completed files remain complete and unfinished jobs can be resumed without losing their recorded state.

**Agent prompt** Inspect the transfer service and local history. Design a queue around existing transfer jobs, then implement persistence and controls in small steps.

## Phase 14 — Local previews

**Goal** Help users identify files in the library.

**Deliverables** Show file type icons and optional previews of locally available verified images, PDFs and media where supported. Display archive metadata without automatically extracting files. Fall back to a generic icon for unsupported formats.

**Acceptance** Supported local files show a preview and unsupported files remain usable through the library.

**Agent prompt** Review the library and UI. Propose a small preview component with explicit supported formats and graceful fallback. Explain any proposed dependencies.

## Phase 15 — Performance dashboard

**Goal** Present the computer networks evaluation clearly.

**Deliverables** Display saved TAMS and Round-Robin comparisons, upload and download timelines, destination distribution and completion times. Add filters for run mode and export of the displayed data.

**Acceptance** Charts agree with saved data, label simulated and live runs, and distinguish acknowledged, downloaded and verified bytes.

**Agent prompt** Inspect `plot_results.py`, `phase8-output/` and the evaluation documentation. Build a dashboard from existing results and identify missing metrics without inventing values.

## Phase 16 — Application settings

**Goal** Make recurring preferences easy to manage.

**Deliverables** Add a settings view for the default scheduler, preferred chunk size, theme and output folder. Persist preferences locally and provide a reset to defaults. Display available choices based on the selected provider.

**Acceptance** Preferences survive an application restart, invalid values receive clear feedback, and resetting restores documented defaults.

**Agent prompt** Inspect the UI service and existing local persistence. Propose a versioned preferences format and implement the settings view with defaults and validation.

## Phase 17 — Transfer notifications and activity

**Goal** Help users understand when a transfer needs attention.

**Deliverables** Add an activity timeline for started, paused, resumed, completed and failed transfers. Show in-app notifications and optional desktop notifications where supported. Link each notification to the relevant transfer.

**Acceptance** Events appear once in the correct transfer history, completion notifications follow verification, and users can disable desktop notifications.

**Agent prompt** Inspect transfer state transitions and history. Define the event format and implement the activity view before adding optional desktop notifications.

## Phase 18 — Accessibility and localization

**Goal** Make the interface usable with a keyboard and prepare it for additional languages.

**Deliverables** Add keyboard navigation, visible focus, accessible control names, status announcements and contrast checks. Move interface text into a shared resource format and support locale-aware dates and sizes.

**Acceptance** A user can complete the main local transfer workflow using a keyboard. Interface text can be switched to a second sample locale without changing transfer logic.

**Agent prompt** Review the interface with keyboard and accessibility needs in mind. Implement one workflow at a time and document the checks performed.

## Phase 19 — Demo workspace and report exports

**Goal** Make course demonstrations and comparisons repeatable.

**Deliverables** Add a local demo workspace with sample files, saved experiment configurations, run labels and report exports. Allow users to select saved results and export a summary with charts and the measurement scope.

**Acceptance** A user can reproduce a local simulated demonstration from the documented steps and export a report that accurately labels simulated and live results.

**Agent prompt** Inspect the existing evaluation scripts and saved outputs. Reuse their data formats, add a repeatable local demo workflow, and identify unavailable metrics explicitly.

## Phase 21 — Upload now, retrieve on demand

**Goal** Make uploading and downloading independent user actions.

**Existing behavior** The UI service currently calls the download scheduler immediately after upload, then reconstructs the file. The library currently bases retrieval availability on a verified local output file.

**New work** End an ordinary upload after all required chunks have acknowledged remote references and the manifest is saved. Add an Uploaded state distinct from Downloaded and Verified. Provide an explicit Retrieve action that downloads recorded chunks, reconstructs the file, verifies its size and SHA-256, and saves it to the chosen location. Keep immediate round-trip verification available as an explicit experiment option.

**Acceptance** Uploading makes no download requests in the normal workflow. After restarting the app, a user can retrieve an uploaded file and verify it against the original hash. Failed retrieval never marks the file verified.

**Agent prompt** Inspect the existing upload/download sequence in src/tams/ui_service.py and the manifest state model. Plan the smallest lifecycle change, including compatibility with existing records, then implement the approved scope. Use local mock transfers to validate the two actions separately.

## Phase 22 — Remote file catalog and availability

**Goal** Make the existing library useful for uploads that have no local output yet.

**New work** Extend the Phase 11 library with remote reference completeness, last retrieval time, availability unknown or unavailable, and a clear Retrieve action. Preserve manifests across restarts. Offer a user-initiated availability check where the provider supports it. Explain that a saved reference does not guarantee permanent availability.

**Acceptance** An uploaded file appears in the library after restart without a local reconstructed copy. Missing references are shown accurately and retrieval failures leave the catalog intact.

**Agent prompt** Extend the existing history query and library view rather than creating a second catalog. Specify migration behavior for previously verified records and imported manifests.

## Phase 23 — Adaptive scheduling experiments

**Goal** Identify and measure where TAMS improves on Round-Robin.

**New work** Extend the existing local simulator to compare identical workloads with balanced routes, unequal latency, variable throughput and shared provider limits. Record queue wait, worker idle time, retries, completion time and per-route throughput. Evaluate estimates of completion time using observed transfer durations. Keep comparisons reproducible and honor applicable provider limits.

**Acceptance** Report repeated results for both policies with workload settings and variability. Show where TAMS wins, ties or loses. Set improvement targets after measuring the baseline. A gain in simulation is labeled as simulated.

**Agent prompt** Read src/tams/multipath_scheduler.py and the Phase 12 simulation outputs. Propose one measurable scheduling hypothesis at a time. Validate it against RR on identical local workloads before considering any live comparison.

## Phase 24 — Local storage and cache management

**Goal** Give users control over temporary disk usage.

**New work** Show space used by temporary chunks, previews and reconstructed files. Add a cleanup preview and explicit confirmation. Keep manifests and remote references when removing temporary files. Protect active jobs from cleanup and explain which files will be removed.

**Acceptance** Removing a completed transfer's temporary data frees local space while its library entry remains available for later retrieval.

**Agent prompt** Inspect existing local storage and preview components. Define cleanup eligibility and implement a preview before deletion.

## Phase 25 — Retrieval recovery and destination choice

**Goal** Recover interrupted downloads and make saving predictable.

**New work** Persist downloaded chunk progress, reuse verified local chunks where valid, and resume missing chunks after restart. Let users choose a destination folder and confirm overwrites. Report missing remote chunks with recovery options and retain the catalog entry.

**Acceptance** An interrupted retrieval can resume and produce an exact hash match. Missing or corrupt chunks never produce a verified output.

**Agent prompt** Extend the existing download and reconstruction path. Cover interruption, missing references, existing output files and changed local chunks using local fixtures.

## Phase 26 — Everyday workflow improvements

**Goal** Make common actions convenient after the lifecycle changes.

**New work** Extend existing settings, activity and accessibility features with recent save folders, library shortcuts, clear upload versus retrieval actions, and concise progress estimates for each operation. Offer an option to reveal a successfully saved file in the system file manager.

**Acceptance** Users can upload, leave the app, return to the library and retrieve a file using clear controls and saved preferences.

**Agent prompt** Review existing Phase 10–18 features first. Implement only missing conveniences, preserving current keyboard navigation and settings.

## Guidance for phases 21–26

Begin with Phase 21, then update the library in Phase 22. Phase 23 can use local simulation independently. Phases 24–26 depend on the new lifecycle. Use the shared prompt template for each task and record acceptance evidence before proceeding. Existing Phases 10–19 remain unchanged.

## Phase 27 — Separate the main workspaces

**Goal** Reduce the amount of information visible at once.

**New work** Design a user workspace with Upload, Library and Activity views. Keep the default view focused on the next action. Move experiment charts, demo reports, provider status and operational details to a separate Admin workspace. Use a shared navigation layout and reusable components for status, progress and file rows. Preserve the existing local transfer service.

**Acceptance** A user can upload and find files without seeing experiment controls. Admin views can be opened separately. Navigation preserves an in-progress selection and remains usable with a keyboard.

**Agent prompt** Inspect src/tams/ui_static.html and src/tams/ui_service.py. Map existing controls to user and admin views, propose navigation and component boundaries, then implement the approved view separation incrementally. Document that separate views alone do not provide separate account permissions.

## Phase 28 — Consistent multiple-file selection

**Goal** Make clicking Browse work like dropping several files.

**New work** Allow the native file picker to select multiple files and route both selection methods into the same selection list and batch workflow. Show filenames and sizes without full local paths. Support removing individual files, adding more files and handling duplicate names. Keep real file references internal to the application.

**Acceptance** Selecting three files by clicking Browse or dragging them produces three visible filename rows and three queued jobs when started. No local path appears in the selection list. Cancelling the picker leaves the current selection unchanged.

**Agent prompt** Inspect the file input, drop handlers and batch enqueue flow. Find the difference between click and drop behavior, then unify their handling without changing the existing transfer engine.

## Phase 29 — Clear per-file and batch progress

**Goal** Explain what happened to each file in a batch.

**New work** Investigate the reported three-file upload showing one chunk sent. Determine whether the counter represents one active file, one destination or the entire batch. Show a row per file with state, uploaded bytes, completed chunks and total chunks. Show batch totals separately. Put per-destination counts in expandable details and label their scope. Account for files smaller than one chunk and the final partial chunk.

**Acceptance** A three-file local demonstration shows all three jobs and their individual totals. Aggregate counts reconcile with completed jobs and do not reset without explanation when the active file changes.

**Agent prompt** Trace batch job status from src/tams/batch_queue.py through the UI status response. Reproduce with three files of different sizes using local mocks. Record the cause before changing counters or labels.

## Phase 30 — Direct retrieval from the library

**Goal** Let users retrieve a file from its own library row.

**New work** Put a clearly labeled Retrieve or Download action beside each eligible file. Remove the requirement to scroll down and select a checkbox first. Open a save destination chooser when needed, show retrieval progress in context and offer the verified output when ready. Explain unavailable files and failed retrievals beside the relevant row.

**Acceptance** A user can search for a file and start retrieval directly from its row in one action before choosing the save location. No manual selection step or page hunt is needed. Existing Phase 21 on-demand behavior and integrity checks remain in effect.

**Agent prompt** Extend the existing library and retrieval actions. Inspect current eligibility and save behavior before changing the interface. Keep retrieval state tied to the selected transfer ID.

## Phase 31 — More responsive live progress

**Goal** Make progress feel current during active transfers.

**New work** Publish progress as chunks or byte counts change. Evaluate server events or a faster bounded polling interval against the current one-second refresh. Aim for visible updates within about 250 milliseconds of an available progress event when practical. Coalesce updates, avoid overlapping requests and stop frequent updates when idle. Display actual progress and show an indeterminate state when totals are unknown.

**Acceptance** During a local simulated transfer the displayed counters update promptly as real events arrive. Idle tabs do not continuously request high-frequency updates. The interface stays responsive and reconnects or falls back gracefully after interruption.

**Agent prompt** Inspect the current refresh loop and the points where transfer counters change. Measure update latency first, then propose the smallest event delivery change. Report measured latency and request load from local validation.

## Phase 32 — Admin workspace and interface abstractions

**Goal** Keep operational information available without crowding the user workflow.

**New work** Group existing provider details, per-chunk views, scheduling comparisons, reports and demo controls in the Admin workspace. Share formatting, status components and progress data models across views. Keep provider-specific details behind the existing service interfaces. If separate signed-in roles become necessary, document that as a separate product decision.

**Acceptance** The user workspace shows only everyday actions and relevant status. Admin views reuse the same transfer data and display detailed metrics without duplicating transfer logic.

**Agent prompt** Inventory existing views and service responses. Extract only components used in multiple places, then move operational views to the admin navigation. Preserve existing report exports and settings.

## Phase 33 — Usability review and release checks

**Goal** Confirm the redesigned workflows work together.

**New work** Review empty states, long filenames, multiple selection, upload failures, restart recovery, direct retrieval and narrow screen layouts. Check keyboard navigation and status announcements. Gather feedback from a first-time user and record remaining issues.

**Acceptance** A first-time user can select three files, understand each upload result, find one file and retrieve it successfully. Admin metrics remain accessible separately. Record observed results and unresolved issues.

**Agent prompt** Prepare a local demonstration checklist for the new user and admin views. Record actual outcomes for each scenario and propose focused fixes for failures.

## Guidance for phases 27–33

Keep Phases 21–26 as the existing lifecycle plan. Build the navigation first, then file selection, progress, retrieval and admin views. Reuse the shared phase prompt template and review each phase's acceptance evidence. Desktop packaging remains an unnumbered final release activity.

## Phase 34 — Choose the visual direction

**Goal** Establish a coherent desktop design before changing the interface.

**Options** Compare a calm workspace with a neutral background and teal accents, a compact studio style with navy and cyan accents, and a Windows-inspired layout with restrained system colors. Evaluate both light and dark appearances using the same sample screens.

**Deliverables** Produce a design brief and sample screens for Upload, Library, transfer details and the admin overview. Record the selected theme, spacing, typography, icon style and layout after team review.

**Acceptance** The team selects a visual direction and approves the sample screens. Record the decision before implementation.

**Status (Complete):** Team selected **Calm Workspace**; design brief recorded in `docs/tams_calm_workspace_design.md` with repository skills under `.agents/skills/tams-*`.

**Agent prompt** Use the screenshot and current interface as references. Prepare comparable design proposals with clear tradeoffs and no application changes.

## Phase 35 — Build the shared visual system

**Goal** Give every screen consistent spacing, typography and controls.

**Deliverables** Create shared color and spacing values, buttons, fields, file rows, dialogs, status indicators and empty states. Define hover, focus, disabled, loading and error appearances. Apply the approved theme to a small set of representative screens first.

**Acceptance** The sample screens use consistent components in both themes and remain readable at common Windows display scaling settings.

**Status (Complete — pending team review):** Added `src/tams/ui_theme.css` (served at `GET /ui_theme.css`), documented tokens/states in `docs/phase35_visual_system.md`, added shared component builders (`renderEmptyState`, `renderFileRow`, `renderLoadingState`, dot+text `renderStatusBadge`) in `src/tams/ui_shared.js`, linked the stylesheet and shared builders in `src/tams/ui_static.html`, and verified WCAG AA contrast (`>= 4.5:1` across all 30 light, dark, and admin dark pairs) in `tests/test_phase35_visual_system.py`.

**Agent prompt** Inspect the current HTML and styles. Propose reusable components based on the approved design brief, then implement and document their states.

## Phase 36 — Redesign navigation and page layouts

**Goal** Make everyday tasks feel simple and give detailed views their own space.

**Deliverables** Use a compact sidebar for Upload, Library and Activity, with a contextual page header. Keep advanced settings in their own view. Give the admin workspace distinct Overview, Experiments, Providers and Reports pages. Use expandable details for diagnostic data. Preserve selections when navigating.

**Acceptance** Upload and retrieval each have a clear primary action. The admin overview presents a small set of summary cards and links to detailed pages. Users can navigate without scrolling through unrelated panels.

**Status (Complete — pending team review):** Redesigned `src/tams/ui_theme.css` and `src/tams/ui_static.html` with a compact sticky sidebar (`.app-shell`, `.sidebar`, `.main-col`), contextual `.page-header` blocks placing primary actions near headings, a dedicated `Settings` user view, 4 distinct Admin pages (`Overview` summary cards linking to `Providers`, `Experiments`, and `Reports`), expandable `.diag-details` panels for advanced paths/throughput/per-chunk telemetry, vertical/horizontal keyboard tab navigation (`ArrowUp`/`ArrowDown`/`ArrowLeft`/`ArrowRight`/`Home`/`End`), selection preservation across switches, and automated checks in `tests/test_phase36_navigation_layout.py`.

**Agent prompt** Map existing controls to the approved page layout. Reuse the current service responses and shared components. Implement one view at a time.

## Phase 37 — Refine interaction and feedback

**Goal** Make the app feel responsive and predictable.

**Deliverables** Add restrained transitions, clear loading states, contextual confirmations, inline errors and helpful empty states. Respect reduced motion preferences. Keep file progress and actions visible in the relevant view. Use concise text and consistent icons.

**Acceptance** Common actions provide immediate feedback. Keyboard focus stays predictable, reduced motion works, and errors explain the next available action.

**Status (Complete — pending team review):** Extended `src/tams/ui_shared.js` (`formatActionableError`, `renderIcon`), `src/tams/ui_theme.css` (restrained `tamsDialogIn`/`tamsViewFade` transitions, `.sidebar-status`, `.feedback-bar`, `.banner-next`/`.banner-close`, `.nav-icon`, `scroll-behavior: auto !important;` under `prefers-reduced-motion`), and `src/tams/ui_static.html` (accessible modal dialog replacing all native `prompt()`/`confirm()` calls with focus trap/restore, global feedback bar across all views, `setButtonLoading`/`aria-busy` states, `aria-invalid` inline settings feedback, sidebar live progress indicator, consistent nav icons, and helpful empty states). Verified in `tests/test_phase37_interaction_feedback.py`.

**Agent prompt** Review the implemented views against the design brief. Refine interaction states without changing transfer behavior. Record remaining usability issues.

## Phase 38 — Desktop usability review

**Goal** Evaluate the polished interface before the final packaging activity.

**Deliverables** Review common screen sizes, Windows scaling, long filenames, empty libraries and active transfers. Walk through upload, retrieval and report review with a first-time user. Capture approved screen examples and document findings.

**Acceptance** A first-time user completes the main workflows and can locate detailed admin information. Record remaining issues and resolve release blockers before packaging.

**Status (Complete — pending team review):** Completed live browser usability review at `1280×800` and `720×800` (Light & Dark themes, empty states, 3-file batch upload with long filename, contextual `Retrieve` modal, `Settings`, `Activity`, and `Admin` Overview/Providers/Experiments/Reports). Fixed 7 issues found in audit/review: atomic `/api/batch` summary/jobs snapshot (`batch_queue.py`/`ui_service.py`), sidebar active/focus contrast specificity, hidden empty error banner, unbroken `"Unavailable"` ETA card wrapping, sidebar theme toggle persistence to Settings, `.grid > * { min-width: 0; }` overflow + `.filename-cell`/`.actions-cell` wrapping (zero horizontal overflow on both `1280×800` Upload and `720×800` Library), and explicit counter scope labels. Documented in `docs/phase38_desktop_usability_review.md` and covered by `tests/test_phase38_usability_review.py`.

**Agent prompt** Prepare a usability checklist for the approved screens. Record observed outcomes and propose focused fixes for remaining issues.

## Design decisions and agent skills

The team selected Calm Workspace. The design brief is in docs/tams_calm_workspace_design.md. Repository skills are in .agents/skills/tams-calm-design, .agents/skills/tams-ui-workflows and .agents/skills/tams-usability-review. Agents can read the relevant SKILL.md directly if their tool does not discover repository skills. Review representative screens before applying the design across the app.

The current Admin Workspace notice describes the existing view separation. Account permissions and access control require separate work beyond this UI design plan.

## Desktop packaging and release

Package after the application features are complete. Choose a Windows packaging approach, include interface assets and dependencies, add a launcher and version information, and document installation, startup and shutdown. Provide release notes and a clean-install checklist.

Confirm that a clean Windows environment can launch the packaged app, complete a local simulated upload and on-demand retrieval, and retain settings and catalog entries across restarts.

**Status (Complete — pending final bare-VM sign-off):** Initial `v1.0.0` release built to `dist/tams-desktop-1.0.0-windows.zip` (`42` files, `125,152` bytes). Updated **`v1.1.0`** release (including Phases 39–45 and the R2 chunk-key collision fix) built cleanly to `dist/tams-desktop-1.1.0-windows/` (`42` files) and `dist/tams-desktop-1.1.0-windows.zip` (`147,134` bytes, SHA-256 `6F3CB9A999F7857610B087FCDFF5EB8339B123461A39BDC23722D7B7C95EC72C`) with zero forbidden files or secret matches, leaving the existing running `v1.0.0` launcher untouched. Verified clean extracted launch -> custom settings + simulated upload -> restart -> settings/catalog retained -> on-demand SHA-256 verified retrieval in `tests/test_desktop_packaging.py`. Documented in `docs/windows_packaging_and_release.md`.

**Agent prompt** Inspect the service entry point, interface assets and dependency lock. Propose distribution contents and output paths, then document the approved packaging approach and clean-install results.

## Phase 39 — Simplify file retrieval

**Goal** Replace the Retrieve → Download/Save sequence with one clear Download action in each library row.

**Acceptance** A user can select Download once and receive a verified file without manually clicking Retrieve first.

**Status (Complete — pending team review):** Added unified `TransferService.download_transfer()` and `POST /api/library/download` (`src/tams/ui_service.py`) with verified local copy reuse (SHA-256 checked), automatic re-retrieval when missing/corrupt, atomic custom-folder copy with `409` overwrite confirmation, duplicate in-flight guard (`409 in_progress`), and live `downloading`/`verifying` status updates. Replaced the separate Library `Retrieve` + `Download` controls with one primary `Download` button (`downloadItem()` in `src/tams/ui_static.html`), kept `Reveal` and `Details -> Save to folder…`, and added a contextual `Reveal in Explorer` action in the completion banner. Verified in `tests/test_phase39_simplified_download.py`.

## Phase 40 — Professional transfer experience

**Goal** Make uploads and downloads feel like a modern file manager.

**Acceptance** A three-file transfer remains understandable from start to finish, even when the user navigates to another page.

**Status (Complete — pending team review):** Enriched `get_batch_status()` with live `display_state`, `percent`, `throughput_mbps`, and `eta_seconds` while preserving atomic snapshot reconciliation, and added `POST /api/batch/retry` and `POST /api/retry` (`src/tams/ui_service.py`). Added `renderTransferCard()` and full state badge coverage (`queued`/`uploading`/`uploaded`/`downloading`/`verifying`/`completed`/`paused`/`failed`) in `src/tams/ui_shared.js` with `.tx-card` and `.sidebar-status-bar` styles in `src/tams/ui_theme.css`. Replaced `#batchTable` with per-file cards (`#batchCardList`) featuring expandable chunk/destination details, added aggregate `#batchProgBar`, active-file `#btnRetryActive`, and a cross-page `#sidebarLiveStatus` indicator with live progress bar (`src/tams/ui_static.html`). Verified in `tests/test_phase40_transfer_experience.py`.

## Phase 41 — Refined file library

**Goal** Make the File Library feel like a polished desktop file manager with list/grid views, favorites, recent files, context menus, plain-language availability indicators, and remembered view preferences.

**Acceptance** Users can find and download a file quickly without understanding transfer IDs, manifests or chunk terminology.

**Status (Complete — pending team review):** Added persistent `library_view` (`list`/`grid`) to `src/tams/settings.py` with `SettingsStore.set_library_view()` and non-destructive SQLite `is_favorite` migration (preserved across `upsert()`), `set_favorite()`, `favorites_only`/`recent_only` filters, `name_desc`/`recent` sorts, consistent plain-language `availability_label`/`availability_tone`, `POST /api/library/favorite`, and `POST /api/library/view` in `src/tams/ui_service.py`. Added `renderAvailabilityIndicator()` and `renderLibraryEmptyState()` in `src/tams/ui_shared.js`, Calm Workspace Library/Grid/context-menu/details styles in `src/tams/ui_theme.css`, and rebuilt `#viewLibrary` in `src/tams/ui_static.html` with List/Grid switcher, quick filter pills (`All files`, `Recent`, `Favorites`, `Ready locally`, `Stored remotely`), inline favorite star and single primary `Download` action, `⋯` context menu for infrequent actions, local image thumbnails in Grid view, tailored empty states, and a plain-language File Details panel with technical metadata tucked inside collapsible `Technical details`. Verified in `tests/test_phase41_refined_library.py`.

## Phase 42 — Navigation and visual polish

**Goal** Make the entire application visually cohesive across sidebar spacing, breadcrumbs, icons, button hierarchy, dialogs, toasts, loading skeletons, transitions, reduced motion, Windows DPI scaling, long filenames, and narrow windows.

**Acceptance** Upload, Library, Activity, Settings and Admin pages share a consistent visual language and remain readable at different window sizes.

**Status (Complete — pending team review):** Expanded `src/tams/ui_shared.js` with matching stroke icons (`brand`, `list`, `grid`, `refresh`, `sun`, `moon`, `chevron`, `check`, `alert`, `info`, `download`) and calm loading skeleton helpers (`renderSkeletonRows`, `renderSkeletonCards`, `renderSkeletonList`). Updated `src/tams/ui_theme.css` for Windows DPI scaling (`html { font-size: 100%; }`, `rem`-based sidebar width), sidebar brand badge alignment, breadcrumbs, `.btn-sm`/`.btn-icon-row`/`.btn-link` cohesion, dialog dividers & scroll bounds, bottom-right toast stack (`tamsToastIn`), skeleton shimmer (`tamsSkeletonPulse`), refined `tamsViewFade`, and narrow-viewport wrapping. Wired `#appBreadcrumb` (`updateBreadcrumb`), `#toastStack` (`showToast`, paused on hover/focus, deduplicated within 1.5s, capped at 3), theme toggle `sun`/`moon` icons, Library List/Grid icons, Admin Reports `.btn-link` exports, and Library/Activity skeleton placeholders in `src/tams/ui_static.html`. Verified in `tests/test_phase42_navigation_polish.py`.

## Phase 43 — Cleaner settings and onboarding

**Goal** Help first-time users understand TAMS with a short welcome guide, guided sample upload, clear destination explanations, remembered download folder, purpose-grouped settings, confirmation on reset, unavailable-destination messages, and clear version info.

**Acceptance** A new user can complete a local simulated upload and download without needing the command line or a technical explanation.

**Status (Complete — pending team review):** Added persistent boolean `onboarding_completed` and `SettingsStore.set_onboarding_completed()` (`src/tams/settings.py`). Enriched `inspect_available_destinations()` with plain-language `summary` and actionable `unavailable_reason`, defaulted `download_transfer()` to the remembered `output_dir` preference when omitted, added `POST /api/onboarding/complete`, and extended `GET /api/version` with `python_version` and `mode` (`src/tams/ui_service.py`). Styled `.welcome-card`, `.dest-item.is-unavailable`, `.settings-stack`, `.folder-chips`, and `.about-grid` (`src/tams/ui_theme.css`). Added dismissible/replayable `#welcomeCard` with one-click `Try Guided Sample Upload`, plain-language destination help and unavailable reasons, purpose-grouped `#viewSettings` (Transfers & Downloads, Appearance & Library, Notifications & Guidance, About TAMS), clickable recent download-folder chips, and confirmation dialog on `Reset to Defaults` (`src/tams/ui_static.html`). Verified in `tests/test_phase43_onboarding_settings.py`.

## Phase 44 — Professional admin workspace

**Goal** Organize operational metrics cleanly across Overview, Providers, Experiments, and Reports with on-demand details, clear live vs simulated distinction, and separate uploaded/downloaded/verified byte counts.

**Acceptance** An admin can locate a particular report or metric in a few actions, and the overview remains uncluttered.

**Status (Complete — pending team review):** Added `TransferService.get_admin_summary()` and `GET /api/admin/summary` (`src/tams/ui_service.py`) reporting separate local byte totals (`uploaded`, `downloaded`, `verified`), per-provider availability & recorded chunk/transfer usage, and saved evaluation counts/bytes split by `live` vs `simulated_or_mock`. Extended `renderProviderSummaryRows(destinations, usageMap)` and added `renderModeBadge()` and `summarizeComparison()` (`src/tams/ui_shared.js`). Added Calm Workspace `.byte-strip`, `.compare-grid`, `.compare-card`, and `.report-filter-bar` styles (`src/tams/ui_theme.css`). Upgraded `#adminViewOverview` (concise cards + local byte strip), `#adminViewProviders` (availability + recorded usage + collapsible chunk telemetry), `#adminViewExperiments` (mode scope badge, side-by-side TAMS vs RR cards, byte strip, completion-time chart, and collapsible run-by-run `#dashTable`), and `#adminViewReports` (synced mode/policy filters, readable byte comparison SVG `#reportSvg`, and `.btn-link` verbatim exports) in `src/tams/ui_static.html`. Verified in `tests/test_phase44_admin_workspace.py`.

## Phase 45 — Final desktop experience review

**Goal** Walk through the complete desktop experience across all 11 journeys, themes, keyboard navigation, narrow windows, and Windows display scaling before rebuilding the packaged release.

**Acceptance** All confirmed defects are fixed, actual results and remaining limitations are documented honestly, and automated regression checks pass.

**Status (Complete — pending team review):** Fixed 5 real defects found in audit and live browser review on isolated `http://127.0.0.1:8789` (`0` JS console errors): partial-save `SettingsStore.set_theme()` / `POST /api/settings/theme` and `SettingsStore.set_locale()` / `POST /api/settings/locale` (`src/tams/settings.py`, `src/tams/ui_service.py`, `src/tams/ui_static.html`); fixed-position unclipped `.ctx-popover` with direct mouse-click `Details` handling (`src/tams/ui_theme.css`, `src/tams/ui_static.html`); deduplicated `VERIFIED` toast notifications via `silentToast` / `_lastVerifiedToastTid`; and prevented mid-extension `.bin` wrapping on `.lib-card-name`. Re-verified all 3 UI fixes live in browser and documented the full 11-journey matrix, overflow measurements (`0 px` page overflow at `1280×800`, `720×800`, and `125%`/`150%` DPI-equivalent viewports), remaining manual checks, and packaging readiness in `docs/phase45_final_desktop_review.md`. Verified end-to-end (including full server restart) in `tests/test_phase45_desktop_review.py`.

## Phase 46 — File previews

**Goal** Preview supported images, PDFs, text, audio, and video in a desktop-quality modal, with clear fallbacks for unsupported formats and remote-only files.

**Acceptance** Supported local verified files preview cleanly (including safe text previews and seekable audio/video via HTTP byte ranges), unsupported or remote-only files show clear fallbacks without auto-downloading, and existing Library workflows remain intact.

**Status (Complete — pending team review):** Built on existing Phase 14/41 preview backend (`src/tams/previews.py`, `src/tams/ui_service.py`). Added allowlisted text format previews (`TEXT_EXTS`, bounded 256 KiB streaming `read_text_preview()` with binary NUL rejection and truncation metadata), `parse_byte_range()` for HTTP `206`/`416`/`Accept-Ranges: bytes` media seeking, `extra_roots` support in `is_safe_preview_path()` so verified copies in configured/recent output folders can preview safely, and `GET /api/library/preview_text` (HTML/JS served safely as `text/plain; charset=utf-8` + `nosniff`). Replaced the inline bottom preview box with an accessible `#previewModalBackdrop` / `#previewModal` dialog featuring Prev/Next navigation, keyboard `Escape`/`ArrowLeft`/`ArrowRight` handling, focus restoration, media pause/unload cleanup, image Actual-size zoom toggle, safe `textContent` text preview with Copy button, read-only archive inspection, and Calm Workspace fallbacks for unsupported formats and remote-only files (`src/tams/ui_static.html`, `src/tams/ui_theme.css`, `src/tams/ui_shared.js`). Verified in `tests/test_phase46_previews.py` and full suite (`97 tests — OK`).

## Phase 47 — Collections and folders

**Goal** Organize library files into nested collections/folders with create, rename, move, and safe delete operations while preserving file identities, manifests, and existing tags.

**Acceptance** Users can create, rename, move, and safely delete collections and move files between collections without changing `transfer_id`, hashes, manifests, or download behavior.

**Status (Complete — pending team review):** Added non-destructive SQLite `collections` table and `transfers.collection_id` column migration (`HistoryStore` in `src/tams/ui_service.py`, preserved across `upsert()`), `_validate_collection_name()`, cycle-safe `move_collection()`, identity-preserving `set_collection()`, and safe `delete_collection()` (promotes child folders and files to parent/Unfiled without deleting any file). Added `GET /api/collections`, `collection_id` filtering on `GET /api/library` (including `__unfiled__`), and `POST /api/collections`, `/api/collections/rename`, `/api/collections/move`, `/api/collections/delete`, and `/api/library/move`. Added Calm Workspace `.lib-layout` Collections rail, breadcrumb & subfolder bar, clickable folder pills, `Move to collection…` context menu / Details action, and accessible `openSelectDialog()` reusing `#tamsDialog` (`src/tams/ui_static.html`, `src/tams/ui_theme.css`, `src/tams/ui_shared.js`). Verified in `tests/test_phase47_collections.py` and full suite (`100 tests — OK`).

## Phase 48 — Search and filters

**Goal** Search the library by filename and combine filters by file type, date, size, and status cleanly with collections, tags, quick filters, and sorting.

**Acceptance** Users can combine filename search with file type, date range, size range, and status filters, see removable active-filter chips and result counts, and clear filters in one click.

**Status (Complete — pending team review):** Added `_SIZE_RANGE_BOUNDS`, `_VALID_FILE_TYPES`, `_parse_optional_nonneg_int()`, `_parse_iso_date_prefix()`, and `_date_range_bounds()` in `src/tams/ui_service.py`. Extended `HistoryStore.query()`, `TransferService.get_library()`, and `GET /api/library` with `file_type` (`image`, `pdf`, `text`, `audio`, `video`, `archive`, `other` via `classify_file`), `date_range` (`today`, `7d`, `30d`, `90d`, `older`), explicit `date_from`/`date_to`, `size_range` (`small`, `medium`, `large`, `xlarge`), explicit `min_size`/`max_size`, and `total_matching` response count (invalid values degrade safely). Reorganized `#viewLibrary` filter controls into Calm Workspace two-row `.filter-bar` + `.filter-bar-secondary` with debounced search (`debouncedLoadLibrary()`), result count, removable active-filter chips (`#libActiveFilters` / `removeSingleFilter()`), and one-click `Clear filters` (`src/tams/ui_theme.css`, `src/tams/ui_static.html`). Verified in `tests/test_phase48_search_filters.py` and full suite (`103 tests — OK`).

## Phase 49 — Transfer Center

**Goal** Provide a dedicated queue view with per-file progress, pause, resume, retry, cancellation (where supported), and safe bulk queue controls without duplicating transfer logic.

**Acceptance** Users can inspect active uploads, in-flight downloads, and queued batch jobs in one Transfers tab, filter by status, control individual items or run bulk Pause All / Resume All / Retry Failed / Clear Finished, and preserve Library history when clearing finished queue entries.

**Status (Complete — pending team review):** Added `BatchQueueStore.clear_finished()` (`src/tams/batch_queue.py`, removes only `uploaded`/`verified`/`cancelled` queue rows without touching Library history or manifests). Enriched `get_batch_status()` with `can_pause`/`can_resume`/`can_retry`/`can_cancel` flags and added `get_transfer_center_status()`, `pause_all_transfers()`, `resume_all_transfers()`, `retry_failed_transfers()`, and `clear_finished_transfers()` plus HTTP routes `GET /api/transfers/queue` and `POST /api/transfers/{pause_all,resume_all,retry_failed,clear_finished}` (`src/tams/ui_service.py`). Added `transfers` icon (`src/tams/ui_shared.js`), `.nav-count-badge`/`.tc-toolbar` styles (`src/tams/ui_theme.css`), and `#tab-transfers` + `#viewTransfers` reusing `TamsShared.renderTransferCard()` with status filter pills, aggregate KPIs/progress, explicit note that in-flight download verification cannot be cancelled mid-check, live sidebar badge, and `"Open Transfer Center"` shortcut from Upload (`src/tams/ui_static.html`). Verified in `tests/test_phase49_transfer_center.py` and full suite (`106 tests — OK`).

## Phase 50 — Transfer history

**Goal** Upgrade the Activity Timeline into a searchable transfer history with clear timestamps, outcome badges, and actionable error messages.

**Acceptance** Users can search history by filename, error message, or transfer ID, filter by outcome and date range, view localized timestamps and next-step hints on failed events, and jump cleanly to Library or Transfers.

**Status (Complete — pending team review):** Extended `ActivityStore` (`src/tams/activity.py`) with `_activity_date_bounds()`, `list_events()` filters (`search`, `event_type` including `errors`/`outcomes` aliases, `date_range`, `transfer_id`), and `summary_counts()`. Updated `GET /api/activity` (`src/tams/ui_service.py`) to accept filter params and return `total_matching` and `counts` while keeping `events` backward-compatible. Upgraded `#viewActivity` (`src/tams/ui_theme.css`, `src/tams/ui_static.html`) with KPI strip, debounced search, outcome/date/ID filters, Clear filters button, XSS-safe `_escHtml()` rendering, localized `formatDate()` timestamps, actionable `.act-error-box` callouts via `formatActionableError()`, contextual Library/Transfers links, and desktop-alert gating so filtered queries do not misfire notifications. Verified in `tests/test_phase50_transfer_history.py` and full suite (`109 tests — OK`).

## Phase 51 — Storage overview

**Goal** Show recorded storage usage, file counts by type/status, local disk free capacity, and honest per-provider capacity status.

**Acceptance** Users can view total/local/cache/disk storage metrics, drill into Library by file type, and see clearly which providers do vs do not report storage quotas (without fabricated numbers or secrets).

**Status (Complete — pending team review):** Added `TransferService.get_storage_overview()` and `GET /api/storage/overview` (`src/tams/ui_service.py`) computing catalog totals (`total_files`, `total_recorded_bytes`, `ready_locally`, `stored_remotely`), `by_file_type` usage shares, OS `shutil.disk_usage()` local disk metrics, `scan_storage()` cache breakdown, and manifest-derived per-provider recorded files/chunks/bytes (`mock` reports local disk free space; `discord`, `telegram`, and `r2` honestly report `capacity_reported=False` with `available_bytes=None`). Added `storage` icon (`src/tams/ui_shared.js`), `.stor-grid`/`.stor-bar-*`/`.stor-prov-*` styles (`src/tams/ui_theme.css`), and `#tab-storage` + `#viewStorage` with clickable file-type bars linking into filtered Library and a `"Manage Cleanup"` link to Admin Providers (`src/tams/ui_static.html`). Verified in `tests/test_phase51_storage_overview.py` and full suite (`111 tests — OK`).

## Phase 52 — Desktop integration

**Goal** Add appropriate native OS notifications, optional tray behavior, background transfer visibility, and safe managed folder shortcuts without adding external dependencies.

**Acceptance** Managed folders open safely (traversal/unmanaged paths rejected), native notifications redact secrets and respect the user toggle, background transfer continuity is surfaced clearly, and Windows launcher supports optional `--tray` cleanly.

**Status (Complete — pending team review):** Added stdlib-only `src/tams/desktop.py` (`desktop_capabilities()`, `list_folder_shortcuts()`, strict `resolve_managed_folder()`, `open_folder_in_file_manager()`, env-var-isolated `send_native_notification()` with `redact_secrets()`, and optional Windows PowerShell `NotifyIcon` helper `start_windows_tray_helper()`). Added `--tray` flag and interactive native notifications enablement in `src/tams/launcher.py`. Added `GET /api/desktop/status`, `POST /api/desktop/open_folder`, `POST /api/desktop/test_notification`, and `_maybe_notify_native()` hooks in `src/tams/ui_service.py`. Added **Open Downloads Folder** in Library, background continuity note in Transfer Center, clickable browser notifications (`tag` + focus + Library/Transfers navigation), permission/test-notification controls, and `#desktopIntegrationCard` folder shortcuts in Settings (`src/tams/ui_theme.css`, `src/tams/ui_static.html`). Verified in `tests/test_phase52_desktop_integration.py` and full suite (`116 tests — OK`).

## Phase 53 — Preferences

**Goal** Persist theme, UI density, download location, notifications, and keyboard shortcut preferences with a clear shortcut guide and working global shortcuts.

**Acceptance** All preference fields validate strictly, survive restarts, migrate older settings files cleanly, reset to documented defaults, and drive live theme, density, and keyboard shortcut behavior without losing recent folders.

**Status (Complete — pending team review):** Extended `src/tams/settings.py` with `ALLOWED_DENSITIES` (`comfortable`, `compact`), `density`, and `keyboard_shortcuts_enabled` defaults/validation (auto-migrating older JSON files), plus partial setters `set_density()` and `set_keyboard_shortcuts_enabled()`. Added `POST /api/settings/density` and `POST /api/settings/shortcuts` (`src/tams/ui_service.py`). Added `[data-density="compact"]`, `.shortcuts-table`, and `kbd.kbd-key` styles (`src/tams/ui_theme.css`). Added `#setDensity`, `#settingsGroupShortcuts` (`#setKeyboardShortcuts` + reference table), accessible `#shortcutsModalBackdrop` cheat sheet (`?`), global shortcut dispatcher (`Alt+1`..`Alt+6`, `/`, `Alt+T`, `?`, `Esc`, `←`/`→`), flicker-free cached density (`applyDensity()`), and preserved `recent_output_dirs` on Settings save (`src/tams/ui_static.html`). Verified in `tests/test_phase53_preferences.py` and full suite (`119 tests — OK`).

## Phase 54 — File details

**Goal** Provide a dedicated File Details side panel showing metadata, verification status, dates, and chunk/destination information without leaving the Library view.

**Acceptance** Clicking Details on any file opens a slide-over side panel displaying verification status & SHA-256 copy, metadata with inline Tag/Collection actions, Created/Updated/Retrieved dates, destination distribution, and a collapsible secret-free per-chunk list; Esc and backdrop click close it and restore focus.

**Status (Complete — pending team review):** Enriched `TransferService.get_library_item()` (`src/tams/ui_service.py`) with structured `dates`, `verification` (status, tone, label, whole-file SHA-256, separate uploaded/downloaded/verified bytes), `providers_used`, `chunks` (capped at 200 with `chunks_truncated`, `sha256_prefix`, secret-free `provider:alias` destinations), `chunks_total`, and `chunks_with_refs`. Added Calm Workspace slide-over drawer styles (`.details-backdrop`, `.details-drawer`, `.details-verify-card`, `.details-chunk-table`) in `src/tams/ui_theme.css`. Upgraded `#libDetails` into `#libDetailsBackdrop` / `#libDetails` drawer with `closeDetailsPanel()`, focus restoration, image thumbnail, primary actions, **Copy SHA-256**, inline Tag/Collection actions, Dates section, destination chips, collapsible `Technical details · Per-chunk list`, and a **Details** link in Preview modal footer (`src/tams/ui_static.html`). Verified in `tests/test_phase54_file_details.py` and full suite (`121 tests — OK`).

## Phase 55 — Recycle Bin

**Goal** Provide soft delete, identity-preserving restore, and clearly confirmed permanent deletion with honest provider deletion limitations.

**Acceptance** Soft-deleted files leave Library, Collection counts, and Storage Overview while preserving manifests/local files; restoring returns them intact (falling back to Unfiled if their folder was removed); permanent deletion requires explicit confirmation, removes only catalog + `tams_ui_runs/<id>`, never touches custom saved folders, and explains remote provider deletion limits honestly.

**Status (Complete — updated with API-backed permanent delete, pending team review):** Added non-destructive `transfers.deleted_at` column migration and `soft_delete()`, `restore()`, `delete_permanently()`, and `count_trash()` on `HistoryStore` (`src/tams/ui_service.py`), excluding trashed rows from default queries, collection counts, and storage overview. Added `PROVIDER_DELETION_LIMITATIONS`, `list_trash()`, `soft_delete_transfer()`, `restore_transfer()`, `_delete_remote_chunks()`, `permanent_delete_transfer()` (requiring `confirm=true` and prior soft delete, refusing active transfers, calling each provider adapter's `delete(remote_ref)` API for recorded chunks before removing `tams_ui_runs/<id>`), `empty_trash()`, and routes `GET/POST /api/library/trash`, `POST /api/library/restore`, `POST /api/library/delete_permanent`, and `POST /api/library/trash/empty` (plus `trash_count` in `GET /api/collections`). Added `trash` icon (`src/tams/ui_shared.js`), `.trash-banner`/`.col-nav-divider` styles (`src/tams/ui_theme.css`), and **Recycle Bin** in the Collections rail with provider-limitations banner, **Restore**, **Delete Permanently**, **Empty Recycle Bin**, and **Move to Recycle Bin** in file context menu and Details drawer (`src/tams/ui_static.html`). Verified in `tests/test_phase55_recycle_bin.py`.

## Phase 56 — Backup and restore

**Goal** Export and restore catalog metadata, validate compatibility before restoring, and clearly explain what is included and excluded.

**Acceptance** Users can export a secret-free catalog backup JSON (collections, transfer records, embedded chunk manifests, optional UI preferences and Recycle Bin items), validate compatibility and warnings before applying a restore, restore into a fresh workspace with honest non-verified status until downloaded, and retrieve restored files on demand with SHA-256 verification.

**Status (Complete — pending team review):** Added stdlib-only `src/tams/backup.py` (`CATALOG_BACKUP_SCHEMA_VERSION = "1.0"`, `BACKUP_SCOPE_EXPLANATION`, `export_catalog_backup()`, `validate_catalog_backup()`, `restore_catalog_backup()`), enforcing secret-key and regex checks, schema major-version compatibility, `transfer_id` path-traversal rejection, manifest validation via `TransferManifest.from_dict()`, parent-first collection restoration, atomic manifest writes, conflict handling (`skip` / `overwrite`), and honest `uploaded`/`interrupted` restored states (never falsely marked locally verified). Added `HistoryStore.restore_collection_record()` / `restore_transfer_record()`, `TransferService.{export,validate,restore}_backup()`, and routes `GET /api/backup/export`, `POST /api/backup/validate`, and `POST /api/backup/restore` (`src/tams/ui_service.py`). Added Calm Workspace `.backup-scope-grid`, `.backup-scope-card`, `.backup-actions-row`, and `.backup-validate-box` styles (`src/tams/ui_theme.css`) and `#settingsGroupBackup` in Settings (`src/tams/ui_static.html`). Verified in `tests/test_phase56_backup_restore.py` and full suite (`128 tests in 48.936s — OK`).

## Phase 57 — Accessibility

**Goal** Strengthen keyboard navigation, focus states, screen-reader labels, reduced-motion handling, forced-colors support, and responsive layouts across User and Admin workspaces without changing the Calm Workspace palette.

**Acceptance** Skip link moves focus to `<main tabindex="-1">`; sidebar tablists use roving `tabindex`; all modals/drawers trap focus and restore it on close; context menus support arrow/Home/End/Escape keys; Import Manifest JSON is keyboard-operable; key tables carry `.sr-only` captions and `scope="col"`; users can pick `system` / `reduce` / `normal` motion in Settings; narrow viewports keep drawers, dialogs, and tables usable without horizontal overflow.

**Status (Complete — pending team review):** Added `ALLOWED_REDUCED_MOTION`, `reduced_motion` default/validation, and `SettingsStore.set_reduced_motion()` (`src/tams/settings.py`) plus `POST /api/settings/reduced_motion` (`src/tams/ui_service.py`). Added `.sr-only`, strengthened `:focus-visible` ring (using existing `--focus` and `--accent-soft` tokens), `[data-reduced-motion="reduce"]` + `@media (prefers-reduced-motion: reduce)`, `@media (forced-colors: active)`, and responsive drawer/dialog/table/touch-target rules (`src/tams/ui_theme.css`). Added `#srAnnouncer` + `announceSr()`, roving `tabindex` on `#userTabs`/`#adminTabs`, `aria-pressed` on workspace switch buttons, reusable `_trapFocusInContainer()` across `#previewModal`, `#libDetails`, `#shortcutsModal`, and `#tamsDialog`, keyboard-operable **Import Manifest JSON** button, `aria-haspopup="menu"` + arrow/Home/End/Escape navigation on context menus, dynamic badge/dialog/favorite ARIA labels, `<caption class="sr-only">` + `<th scope="col">` on data tables, and `#setReducedMotion` in Settings (`src/tams/ui_static.html`). Verified in `tests/test_phase57_accessibility.py` and full suite (`130 tests in 50.984s — OK`).

## Phase 58 — Updates and diagnostics

**Goal** Display version, release notes, and offline-first update policy, and provide user-readable secret-free diagnostic exports in JSON and plain text.

**Acceptance** `GET /api/version` preserves legacy keys and adds release channel, platform, architecture, update policy, and release notes; `GET /api/diagnostics` exports readable `.txt` and `.json` reports excluding credentials, webhook URLs, S3 keys, raw file contents, and local folder paths; Settings **About, Releases & Diagnostics** lets users inspect release notes, preview diagnostics safely via `textContent`, copy the summary, and download `.txt` or `.json`.

**Status (Complete — pending team review):** Added `RELEASE_CHANNEL`, `UPDATE_POLICY`, and `RELEASE_NOTES` (`src/tams/__init__.py`). Added stdlib-only `src/tams/diagnostics.py` (`DIAGNOSTIC_SCHEMA_VERSION = "1.0"`, `DIAGNOSTIC_EXCLUDED_ITEMS`, `build_release_info()`, `build_diagnostic_report()`, `format_diagnostic_text()`) with recursive secret-key and `redact_secrets()` guards, path-omitted preferences summary, catalog/storage health, secret-free provider readiness, and redacted recent activity. Added `TransferService.get_diagnostics()`, upgraded `GET /api/version`, and added `GET /api/diagnostics?format=json|txt&download=0|1` (`src/tams/ui_service.py`). Added `.release-notes-list`, `.diag-privacy-note`, `.diag-preview-box`, and `.diag-preview-pre` styles (`src/tams/ui_theme.css`) and upgraded `#settingsGroupAbout` into **About, Releases & Diagnostics** (`src/tams/ui_static.html`). Verified in `tests/test_phase58_updates_diagnostics.py` and full suite (`132 tests in 51.417s — OK`). Phases 46–58 are now complete; standalone executable packaging remains the unnumbered final release milestone.

---

# Scheduling Research Track (Phases 59–65)

## Phase 59 — Scheduler audit and baseline

**Goal** Inspect existing RR and TAMS implementations, concurrency, retry behavior, and telemetry; preserve the original TAMS scheduler as a benchmark option; document algorithmic limitations, experimental gaps, and reproducible baseline measurements.

**Status (Complete — pending confirmation):** Added `"tams_original"` alias to `SchedulerPolicy` with explicit policy validation in `src/tams/multipath_scheduler.py` (preserving exact Phase 5 token-bucket selection behavior untouched for Phases 60–64 comparisons). Ran reproducible offline baseline (`run_experiment.py --runs 3 --payload-mb 1 --chunk-kb 128 --workers 3 --output-dir tmp\phase59_baseline`) and documented full architecture, limitations, test/simulator gaps, SeaweedFS adapter gap, and `simulated` vs `live` baseline summary in `docs/phase59_scheduler_audit.md`. Verified in `tests/test_phase59_baseline_audit.py`.

## Phase 60 — Custom completion-time scheduling

**Goal** Implement configurable predicted completion-time model $E_i = L_i + C / \max(B_i, \epsilon) + Q_i + W_i$ handling cold starts, stale data, and concurrent in-flight work without double-counting, while preserving `tams_original` and `rr` for benchmarking.

**Status (Complete — pending confirmation):** Added stdlib-only `src/tams/completion_scheduler.py` (`CompletionTimeConfig`, `RouteScore`, `compute_completion_time()`, `decompose_transfer_observation()`, `CompletionRouteState`, `CompletionTimePool`) with injectable monotonic clock, peer/default cold-start priors, stale-observation decay, non-double-counted `L_i + C/B_i` decomposition (exact two-size linear recovery and single-size conservation), and net queued work `Q_i = max(0, raw_Q_i - W_i)`. Wired `"tams_completion"` (and default `"tams"`) into `src/tams/multipath_scheduler.py` via optional `completion_config`, leaving `"tams_original"` and `"rr"` preserved verbatim. Verified in `tests/test_phase60_completion_scheduler.py` (deterministic asymmetric mock: `rr` `0.3097s` [4/4/4], `tams_original` `0.2827s` [5/4/3], `tams_completion` `0.1252s` [10/1/1], SHA-256 verified).

## Phase 61 — Adaptive measurements and workload balancing

**Goal** Add EMA smoothing ($\hat{x}_{i,t} = \alpha x_{i,t} + (1 - \alpha)\hat{x}_{i,t-1}$, $\alpha = 0.25$ initial), reliability scoring ($R_i = E_i(1 + \lambda F_i)$, $\lambda = 1.5$ initial, $F_i \in [0, 1]$), stale-route exploration (5% initial), pending-bytes accounting, and optional fairness analysis.

**Status (Complete — pending confirmation):** Extended `src/tams/completion_scheduler.py` with `update_ema()`, `compute_reliability_score()`, `CompletionTimeConfig.for_policy()` ablation presets (`tams_completion`, `tams_ema`, `tams_reliability`, `tams_adaptive`/`tams`), bounded `failure_rate_ema` $\in [0, 1]$, `total_bytes_sent`, optional disabled-by-default `fairness_penalty`, and eligible-only stale-route exploration with deterministic RNG support. Wired all ablation policies into `src/tams/multipath_scheduler.py` while keeping `"tams_original"` and `"rr"` untouched. Verified in `tests/test_phase61_adaptive_balancing.py` (targeted 20 tests OK, `SECRET_SCAN_CLEAN`).

## Phase 62 — Recovery and dynamic route selection

**Goal** Separate temporary vs permanent failures, honor required provider retry delays, add gradual post-cooldown restoration, reassign failed chunks safely, prevent duplicate completion records, and record recovery telemetry while maintaining Discord/Telegram/R2/SeaweedFS compatibility.

**Status (Complete — pending confirmation):** Added `FailureKind` and `classify_failure()` (`none`, `temporary`, `permanent_route`, `permanent_payload`), bounded exponential backoff (`backoff_factor=2.0`, `max_backoff_s=30.0`), gradual restoration ramp (`recovery_max_in_flight=1`, `recovery_ramp_successes=2`), optional `max_route_consecutive_failures`, `abort_in_flight()`, and pool recovery/failure counters (`src/tams/completion_scheduler.py`). Extended `MultipathRunSummary` with `retry_count`, `wait_time_seconds`, `route_changes`, `recovery_events`, `recovery_time_seconds`, `temporary_failures`, `permanent_failures`, `scheduling_overhead_seconds`, and `per_destination_bytes`, wrapped adapter calls against unexpected exceptions to prevent leaked in-flight counters, enforced strict manifest-lock duplicate completion protection, and added fail-fast permanent route exclusion (`src/tams/multipath_scheduler.py`). Verified in `tests/test_phase62_recovery_dynamic.py` (24 targeted tests OK, `SECRET_SCAN_CLEAN`).

## Phase 63 — Controlled network simulations

**Goal** Build/extend a deterministic simulator modeling shared bandwidth, concurrency, and queueing across 10 required scenarios with independent network traces and $\ge 10$ repetitions per scenario.

**Status (Complete — pending confirmation):** Added optional injectable `clock` to `MultipathPool` (`src/tams/multipath_scheduler.py`). Added stdlib-only processor-sharing discrete-event simulator `src/tams/network_sim.py` (`RouteProfile`, `ScenarioSpec`, `SharedBandwidthNetwork`, `SimRunResult`, `run_simulated_transfer()`, `run_scenario_repetitions()`, `build_live_alternating_order()`) modeling shared link bandwidth $B_i(t)/n_{\text{tx}}$, time-indexed latency jitter, bandwidth shifts, outages, and per-destination/global token buckets independently of scheduler choices across all 10 scenarios (`equal_speeds`, `one_fast_two_slow`, `sudden_slowdown`, `variable_latency`, `temporary_outage`, `rate_limit_responses`, `route_recovery`, `different_chunk_sizes`, `multiple_concurrent_files`, `large_transfers`). Ran `spikes/phase63_controlled_simulations.py --repeats 10` exporting `phase63-output/sim_runs.csv` and `phase63-output/sim_summary.json` (`mode="simulated"`). Verified in `tests/test_phase63_network_sim.py` (including 2-chunk shared-bandwidth check taking exact `2.0s` on a `1 MB/s` link).

## Phase 64 — Benchmarking, ablation and statistical evaluation

**Goal** Compare RR, `tams_original`, completion-time, +EMA, +reliability, and full adaptive TAMS across full metrics, P50/P95, confidence intervals, paired tests, $G_T$, $G_B$, and parameter sensitivity sweeps. Report negative results honestly.

**Status (Complete — pending confirmation):** Added stdlib-only `src/tams/benchmark_stats.py` (`percentile()`, `t_critical_95()`, `summarize_sample()`, `compute_time_improvement_pct()`, `compute_goodput_improvement_pct()` with explicit zero-denominator `None`, `paired_comparison()`, `run_ablation_benchmark()`, disjoint `TUNING_SCENARIOS`, `run_sensitivity_sweeps()` over `ema_alpha`, `reliability_lambda`, `exploration_prob`, `chunk_size_bytes`, and `num_workers`, and `capture_recovery_timelines()`). Ran `spikes/phase64_benchmark_ablation.py --repeats 10`, exporting `phase64-output/{ablation_runs.csv,ablation_summary.json,sensitivity_runs.csv,sensitivity_summary.json,recovery_timelines.json}` (`mode="simulated"`). `tams_adaptive` beat RR on 8/10 scenarios (`G_T` `+8.78%` to `+72.04%`), tied on `equal_speeds` (`+0.00%`) and `variable_latency` (`-0.20%`), and honestly trailed `tams_original` on `sudden_slowdown`, `temporary_outage`, and `route_recovery`. Verified in `tests/test_phase64_benchmark_stats.py`.

## Phase 65 — Final graphs and CN report documentation

**Goal** Export reproducible CSV/JSON results, generate all required charts, document formulas/methodology/limitations/honest negative cases, and update README and roadmap. Standalone desktop packaging remains the unnumbered final release milestone.

**Status (Complete — pending team review):** Added reproducible chart/export generator `spikes/phase65_generate_charts.py` (stdlib + `matplotlib` `Agg` backend, zero new dependencies). Exported all 5 Phase 64 CSV/JSON datasets plus SHA-256 checksum manifest into `phase65-output/data/phase65_chart_manifest.json`, and generated all 8 PNG charts in `phase65-output/charts/` (`01_completion_time_by_scenario.png` through `08_parameter_sensitivity.png`, all labeled `Mode: Simulated`). Authored `docs/phase65_cn_final_report.md` covering $E_i$, zero double-counting decomposition, EMA, reliability scoring $R_i$, $G_T$/$G_B$, RR vs. `tams_original` vs. `tams_adaptive`, shared-bandwidth methodology, disjoint tuning vs. evaluation datasets, hardware/network assumptions, reproduction commands, verbatim simulated tables, strictly separate saved live reference runs, and honest ties/underperformance cases. Updated `README.md` and `docs/agent_handoff.md`. Verified in `tests/test_phase65_charts_report.py`. Phases **0–65** are complete; Phases **66–70** follow below, with standalone desktop packaging remaining the unnumbered final release milestone.

---

# Feature Track (Phases 66–70)

## Phase 66 — File Availability Monitor

**Goal** Track per-file and per-chunk remote availability using existing manifests, provide manual and optional scheduled checks with bounded provider requests and rate-limit cooldown awareness, display last checked time, stale status, and plain-language failures, and clearly distinguish metadata existence checks from full retrieval + SHA-256 verification.

**Status (Complete — pending team confirmation):** Added stdlib-only `src/tams/availability_monitor.py` (`ProviderRateGuard`, `AvailabilityMonitorScheduler`, `probe_manifest_availability()`, `aggregate_chunk_results()`, `explain_probe_error()`, `format_monitor_status()`, `is_check_stale()`). Extended `src/tams/settings.py` with validated `availability_check_enabled`, `availability_check_interval_minutes` (`15`/`60`/`360`/`1440`), and `availability_stale_after_minutes`. Added non-destructive SQLite migrations in `HistoryStore` (`transfers.availability_checked_at`, `transfers.availability_summary_json`, and `chunk_availability` table) and wired `check_availability()`, `check_availability_batch()`, `run_scheduled_availability_check()`, `get_availability_monitor_status()`, `update_availability_schedule()`, and HTTP endpoints `GET /api/availability/status`, `POST /api/availability/schedule`, `POST /api/library/check_availability`, and `POST /api/library/check_availability_batch` in `src/tams/ui_service.py`. Updated `src/tams/ui_shared.js`, `src/tams/ui_theme.css`, and `src/tams/ui_static.html` with a metadata-only **Remote availability** card + per-chunk Availability column in File Details and a **File Availability Monitor** card in Admin Workspace → Providers. Verified in `tests/test_phase66_availability_monitor.py`.

## Phase 67 — Transfer Planning

**Goal** Add a clear pre-upload summary showing selected filenames, total size, estimated chunk count, eligible providers, historical duration estimate with uncertainty, temporary disk requirement, expandable advanced scheduling details, and dynamic updates on file/setting changes.

**Status (Complete — pending team confirmation):** Added stdlib-only `src/tams/transfer_planner.py` (`estimate_chunk_count()`, `evaluate_destination_eligibility()`, `extract_historical_throughputs()`, `estimate_duration()`, `estimate_temp_disk()`, `build_transfer_plan()`). Added non-destructive SQLite columns `transfers.upload_duration_s` and `transfers.upload_throughput_bps` in `HistoryStore` (preserved across later state updates via `COALESCE`), recorded upload timing in `TransferService._record()`, added `TransferService.plan_transfer()`, and wired `POST /api/plan` (`src/tams/ui_service.py`). Added Calm Workspace `.plan-*` styles (`src/tams/ui_theme.css`) and dynamic `#transferPlanCard` (`refreshTransferPlan()`, debounced across file selection, policy, chunk size, destinations, manual paths, round-trip toggle, and settings reload) with collapsible **Advanced scheduling details** (`src/tams/ui_static.html`). Verified in `tests/test_phase67_transfer_planning.py`.

## Phase 68 — Session Recovery

**Goal** Persist transfer state and confirmed chunk references to detect unfinished transfers on launch, offer Resume/Retry/Discard, validate saved state, avoid unnecessary re-uploads, prevent duplicate completion records, and explain unrecoverable cases while preserving integrity verification.

**Status (Complete — pending team confirmation):** Added stdlib-only `src/tams/session_recovery.py` (`find_incomplete_temp_files()`, `cleanup_incomplete_writes()`, `normalize_manifest_for_resume()`, `validate_recovery_state()`). Added non-destructive SQLite columns in `HistoryStore` (`source_path`, `destinations_json`, `replication_factor`, `verify_round_trip`, `operation_kind`, `recovery_dismissed`), startup `mark_in_progress_interrupted()`, `list_unfinished_transfers()`, `set_recovery_dismissed()`, and `set_operation_kind()`. Added `TransferService.{list_recoverable_sessions,resume_session,retry_session,discard_session}()` (reconciling uncertain completions with 0 re-uploads, skipping confirmed chunks on upload resume, reusing SHA-256-verified local chunks on download resume, and reusing the same `transfer_id` to prevent duplicate records) plus HTTP endpoints `GET /api/recovery/sessions`, `POST /api/recovery/resume`, `POST /api/recovery/retry`, and `POST /api/recovery/discard` (`src/tams/ui_service.py`). Added Calm Workspace `.recovery-*` styles (`src/tams/ui_theme.css`), Upload-view `#uploadRecoveryBanner`, and Transfer Center `#sessionRecoveryCard` (`src/tams/ui_static.html`). Verified in `tests/test_phase68_session_recovery.py`.

## Phase 69 — Visual Chunk Map

**Goal** Visualize recorded chunk distribution with consistent provider colors/labels, per-chunk state and details on selection, grouped/virtualized support for large files, accessible text alternatives/legend, simplified map in File Details, and detailed map in Admin Workspace.

**Status (Complete — pending team confirmation):** Added stdlib-only `src/tams/chunk_map.py` (`PROVIDER_STYLES`, `STATE_LABELS`, `provider_style()`, `normalize_chunk_display_state()`, `build_chunk_map()` with automatic grouping above 120 chunks up to 64 buckets, provider/state filters, and accessible plain-text summary). Added `TransferService.get_chunk_map()`, `chunk_map_preview` on `get_library_item()`, and `GET /api/library/chunk_map` (`src/tams/ui_service.py`). Added shared `CHUNK_PROVIDER_STYLES` + `renderChunkMap()` (`src/tams/ui_shared.js`), Calm Workspace `.cmap-*` styles (`src/tams/ui_theme.css`), simplified clickable map inside File Details (`#detailsChunkMap`), and detailed filterable/grouped inspector in Admin Workspace → Providers (`#adminChunkMapCard`). Verified in `tests/test_phase69_chunk_map.py`.

## Phase 70 — Interactive Network Visualizer

**Goal** Create an Admin Workspace CN demonstration interface showing TAMS, providers, animated chunk movement (live vs clearly labeled simulation), throughput/latency/active requests/wait times, route changes and recovery, side-by-side RR vs TAMS playback with pause/resume/replay/speed, reduced-motion support, and reuse of Phase 63–65 outputs.

**Status (Complete — pending team confirmation):** Added optional `record_trace=False` + `SimRunResult.trace_events` in `src/tams/network_sim.py` (preserving exact Phase 63–65 determinism when disabled). Added stdlib-only `src/tams/network_visualizer.py` (`list_visualizer_scenarios()`, `build_simulated_comparison_trace()` reusing Phase 63–65 scenarios and saved `ablation_summary.json` benchmarks with event sampling for large workloads, and strictly separated `build_live_telemetry_snapshot()`). Added `TransferService.get_visualizer_live_snapshot()` and GET routes `/api/visualizer/scenarios`, `/api/visualizer/trace`, and `/api/visualizer/live` (`src/tams/ui_service.py`). Added Calm Workspace `.viz-*` styles with reduced-motion support (`src/tams/ui_theme.css`) and `#adminNetworkVisualizerCard` inside **Admin Workspace → Scheduling Experiments** (`src/tams/ui_static.html`) featuring synchronized side-by-side RR vs. TAMS SVG playback, Play/Pause/Replay/Speed/Scrubber controls, route metrics table, live event feed, and strictly separated Live Telemetry mode. Verified in `tests/test_phase70_network_visualizer.py`. Phases **0–70** are now complete; standalone desktop packaging remains the unnumbered final release milestone.

## Admin Authentication and Minimal Guest Activity Logging

**Goal** Keep the User workspace completely open without an account while gating all Admin views and API endpoints behind fail-closed, environment-configured server-side session authentication, and record strictly minimal guest session entries (`ip`, coarse `device_name`, offline coarse `location`, and `last_seen_at` timestamp).

**Status (Complete — pending user confirmation):** Added stdlib-only `src/tams/admin_auth.py` (`AdminAuthManager`, `GuestActivityStore`, PBKDF2-SHA256 password hashing, offline `ipaddress`-based coarse location, coarse OS/browser `parse_device_name()` without raw `User-Agent`). Gated `PROTECTED_ADMIN_GET_PATHS` and `PROTECTED_ADMIN_POST_PATHS` in `src/tams/ui_service.py` with `HttpOnly; SameSite=Strict` server-verified `tams_admin_session` cookies; added `/api/admin/auth/{status,login,logout}` and protected `/api/admin/guest_activity`. Added `#adminLoginGate`, `#adminProtectedContent`, `#adminSessionBar` / `#btnAdminLogout`, and `#adminGuestActivityCard` (`#adminGuestTable`) in `src/tams/ui_static.html` and `src/tams/ui_theme.css`. Documented env var setup and rotation (placeholders only) in `docs/config_and_secret_rotation.md`. Added `tests/_admin_test_helper.py` and `tests/test_admin_auth_guest_activity.py` and updated 7 existing Admin HTTP test modules.

## Phase 71 — Design system and application foundations

**Status (Implemented and verified, pending user confirmation):** Added the Adaptive Studio design tokens, reusable components, a development-only synthetic Library preview and component usage documentation. System, Light and Dark persist through the existing settings API. Focused Phases 35, 37, 53 and Admin Auth checks passed, and the full suite ran 199 tests in 77.046s with OK. Chrome verified contrast-related presentation, keyboard behavior and theme persistence using an isolated mock-only service. See [design foundations](docs/phase71_adaptive_studio.md) and [handoff](docs/agent_handoff.md).

## Phase 72 — Application shell and navigation

**Status (Implemented and verified, pending user confirmation):** The Adaptive Studio shell adds persistent collapsible navigation, a narrow-window drawer, workspace context, a Library search entry, a docked or modal File Details panel, and a bottom transfer indicator. The existing Admin session check controls entry from the top bar and guest links. Focused navigation and auth checks passed, and the full suite ran 199 tests in 77.191s with OK. See [the handoff](docs/agent_handoff.md) for the browser walkthrough and reproduction steps.

## Phase 73 — File Library redesign

**Status (Implemented and verified, pending user confirmation):** Library opens after onboarding with the original Upload flow reachable from its heading. The Adaptive Studio Library supports keyed selection, contextual move and recycle actions, late-read protection, scoped retry states, independent preview and favorites, and responsive details and action menus. Thirty-three focused tests and the isolated Chrome walkthrough passed. The full suite ran 199 tests in 76.409s with OK. See [the handoff](docs/agent_handoff.md) for verification details.

## Phase 74 — Upload and download experience

**Status (Implemented and verified, pending user confirmation):** A focused dialog shares Browse and drop selection, updates estimates through the existing planner, and tracks queued uploads per file. Submission receipts prevent duplicate jobs on retry. Download and Save to folder share the verified service flow, with separate messages for browser handoff and confirmed folder saves. Twenty-two focused tests passed, and the full suite ran 199 tests in 76.119s with OK. See [the handoff](docs/agent_handoff.md) for the isolated browser walkthrough.

## Phase 75 — Transfer Center

**Status (Implemented and verified, pending user confirmation):** Added persisted `batch_id` migration and `group_batches()` in `src/tams/batch_queue.py`, live/paused/failed confirmed chunk and byte snapshots (`_extract_job_chunk_snapshot()`) plus `source_path` redaction from public queue responses in `src/tams/ui_service.py`, upgraded `renderTransferCard()` in `src/tams/ui_shared.js` with distinct file/chunk metrics, actionable errors, and preserved expanded details, and upgraded `#viewTransfers` (`data-design="adaptive"`) in `src/tams/ui_static.html` and `src/tams/ui_theme.css` with multi-file batch groups, coalesced request/stale-response guards, unchanged-HTML re-render skipping, automatic recovery-banner refresh on queue actions, and synchronized `#transferFooter`. Verified via focused tests, full suite (`202 tests in 79.362s — OK` before the two small walkthrough-driven DOM/recovery refresh tweaks; Transfer Center focused suite re-verified after), and isolated mock-only Chrome walkthrough (`1280×800` Dark/Light + `390×844` Light). See [the handoff](docs/agent_handoff.md).

## Phase 76 — Motion and interaction system

**Status (Implemented and verified, pending user confirmation):** Implemented all eight Adaptive Studio interactions in `src/tams/ui_shared.js`, `src/tams/ui_theme.css`, and `src/tams/ui_static.html`: toggle squash (`role="switch"` + `bindToggleSquash`), hold-to-confirm SVG ring (`bindHoldToConfirm` with early-release abort suppression and accessible confirmation-dialog click/Enter alternative), tap pill glide (`bindPillGlide`/`syncPillGlide` on Library pills, View toggle, Transfer Center pills, and segmented tabs), delayed skeleton handoff (`.handoff-enter`), button-to-progress width lock (`setButtonProgressState` across `indeterminate`/`determinate`/`success`/`retry`), origin-aware context menus (`--menu-origin-x`/`--menu-origin-y` + `tamsMenuPop`), centered `#searchExpandDialog` (`#shellSearch`, `Arrow`/`Home`/`End`/`Enter`/`Escape`, stale-query abort/sequence guards, focus restoration), and liquid heart favorites (`renderHeartIcon` + optimistic flip + revert on failure), plus FLIP list reordering, sidebar/drawer transitions, and restrained card lift under full reduced-motion overrides. Added `tests/test_phase76_motion_interactions.py`. Verified via focused suite (`22 tests OK`), full suite (`203 tests in 83.004s — OK` prior to two walkthrough-driven fixes: early-hold abort click suppression and active pill-glide `--selected-ink` contrast fix), and isolated Chrome walkthrough (`http://127.0.0.1:8796`). See [the handoff](docs/agent_handoff.md).

## Phase 77 — Admin Studio and activity overview

**Status (Implemented and verified, pending user confirmation):** Added protected anonymous aggregate `GET /api/admin/activity_summary` (`TransferService.get_admin_activity_summary()` in `src/tams/ui_service.py`) containing strictly aggregate counts, outcomes, separate bytes, and UTC daily buckets with zero filenames, transfer IDs, error text, or guest identifiers. Expanded Admin Studio (`#wsAdmin[data-design="adaptive"]`) into all nine dedicated destinations (`Overview`, `Providers`, `Network Visualizer`, `Scheduler Lab`, `Experiments`, `Availability`, `Diagnostics`, `Activity Summary`, `Reports`) in `src/tams/ui_static.html`, `src/tams/ui_theme.css`, and `src/tams/ui_shared.js`, separating **Anonymous Aggregate** (`#adminActivitySummaryCard`) from **Restricted · Identifiable · Not Anonymous** (`#adminGuestActivityCard`), keeping Diagnostics and exports strictly isolated from guest logs, and adding `_adminAbortCtrl` / `_clearProtectedAdminUi()` / `_handleAdminUnauthorized()` for clean logout and 401 session-expiry cleanup. Added `tests/test_phase77_admin_studio.py`. Restored `#adminChunkMapCard`, Local Storage & Cache, and closing `</section>` inside `#adminViewProviders` after first test/walkthrough catch; re-verified all nine views, Diagnostics redaction, Activity Summary segregation, Dark/Light themes, and logout in isolated Chrome (`http://127.0.0.1:8797`, zero console errors). See [the handoff](docs/agent_handoff.md).

## Phase 78 — Visual Chunk Map

**Status (Implemented and verified, pending user confirmation):** Added explicit `unknown` state (`?`), `STATE_SYMBOLS` for all six states (`↑`, `↓`, `✓`, `!`, `…`, `?`), missing chunk record gap detection, and `build_missing_manifest_chunk_map()` in `src/tams/chunk_map.py` with `include_technical` permission scoping (`scope="guest"` vs `"admin"`). Enforced `scope=admin` server-side authentication (`401` unauthenticated) on `GET /api/library/chunk_map` in `src/tams/ui_service.py` while keeping guest File Details and unscoped requests Phase 69 compatible without admin technical fields, and defaulted `limit` to `0` so grouped loads match their active bucket. Upgraded `renderChunkMap()` in `src/tams/ui_shared.js` with `.cmap-dist-bar`, provider share percentages, explicit state symbols/labels, `.cmap-missing-banner`, grouped bucket drill-down (`Prev`/`Next`, actual visible range), keyboard arrow navigation (`handleChunkMapKeydown`), and a Grid/Table toggle with a semantic accessible `<table>`. Updated `src/tams/ui_static.html` and `src/tams/ui_theme.css` with `Unassigned`/`Unknown` filters, `_adminFetch()` gating, logout cleanup, and Adaptive Studio styling (fixing `↑ Uploaded` chip contrast, initial grouped bucket slice, and bucket hover styles after walkthrough). Added `tests/test_phase78_visual_chunk_map.py` (`4 tests OK`; full suite `209 tests in 82.893s — OK`; post-fix Phases 69/77/78 `9 tests in 2.630s — OK`) and re-verified all five synthetic files across Light/Dark themes in isolated Chrome (`http://127.0.0.1:8798`, zero console errors). See [the handoff](docs/agent_handoff.md).

## Phase 79 — Interactive Network Visualizer

**Status (Implemented and verified, pending user confirmation):** Enriched `src/tams/network_visualizer.py` with `recovery` milestones, downsampled cumulative-goodput `timeline` series, shared `chart_scales` (`time_max_s`, `goodput_max_mbps`, `bytes_max`, `units`), `avg_latency_ms`, `recovery_time_available`, honest `snapshot_only` / `is_packet_capture` flags, distinct `mode_class` (`idle`/`mock`/`live`), `configured_providers`, and explicit `missing_metrics`. Upgraded `#adminViewVisualizer` in `src/tams/ui_static.html` and `src/tams/ui_theme.css` with `#vizErrorBanner` (Retry), `#vizSampledBanner`, `#vizReducedNote`, shared-scale RR vs TAMS SVG chart (`#vizTimelineChart`), semantic static comparison table (`#vizComparisonTable`), filterable static event list (`#vizEventScope` + `Show full trace`), reduced-motion discrete 0.25s step playback, request sequence guards, `visibilitychange` stop, logout clearing, distinct mode badges (`is-sim`/`is-live`/`is-mock`/`is-idle`), and snapshot-only live provider pills with zero moving packets. Added `tests/test_phase79_network_visualizer.py` (`5 tests in 0.787s — OK`), ran full suite (`214 tests in 82.631s — OK`), and verified all flows across Dark/Light themes in isolated Chrome (`http://127.0.0.1:8799`, zero console errors, zero HTTP >= 400). See [the handoff](docs/agent_handoff.md).

## Phase 80 — Accessibility and responsive refinement

**Status (Implemented and verified, pending user confirmation):** Deduplicated and coalesced `announceSr(msg, opts)` (`1500ms` repeat suppression, `20ms` burst coalescing), removed `aria-live="polite"` from high-frequency containers (`#vizEventsFeed`, `#sessionRecoveryList`, `.avail-stats-grid`), added explicit Tab focus traps and focus restoration on `#uploadDialog` (`_uploadDialogReturnFocus`) and `#searchExpandDialog`, and guarded `#tamsDialog` focus restoration with `_mainContent` fallback while preserving Phase 37's `prevFocus.focus()` contract in `src/tams/ui_static.html`. Added non-color symbol cues (`badge-cue`: `✓`, `!`, `…`, `•`) in `src/tams/ui_shared.js`, plus dashed/thickened badge borders, `:focus-visible` outlines, `forced-colors: active` rules, `.viz-split-grid` stacking below `1120px`, wrapping for long `ur-Latn` translations/filenames, and `#vizSavedBench`/toolbar wrapping below `900px` in `src/tams/ui_theme.css`. Added `tests/test_phase80_accessibility_responsive.py` (`21 focused tests OK`; full suite `217/218` initially with 1 Phase 37 literal check fixed; post-fix Phases 37/80 `5 tests in 0.693s — OK`). Completed keyboard-only guest/admin journeys and 24/24 **emulated** viewport/scaling/zoom checks (`1024×768`, `1366×768`, `1920×1080`, `125%`, `150%`, `200%` zoom, Dark & Light) in isolated Chrome (`http://127.0.0.1:8800`, zero overflow, zero console errors); physical Windows OS DPI scaling and screen-reader checks remain pending host verification. See [the handoff](docs/agent_handoff.md).

## Phase 81 — Desktop experience polish

**Status (Implemented and verified, pending user confirmation):** Added honest browser-host capability fields (`custom_title_bar=False`, `remembered_window_bounds=False`, `title_bar_note`, `window_bounds_note`) in `src/tams/desktop.py`, secret-free readiness logging in `src/tams/launcher.py`, and graceful shutdown pausing (`TransferService.prepare_shutdown()` + `_shutting_down` guard in `src/tams/ui_service.py`) so active single-file and batch transfers persist cleanly as `paused` across restarts. Updated `src/tams/ui_static.html` with dynamic `document.title` sync (`_syncDocumentTitle()`), gentle `beforeunload` staging guard (`_uploadSubmitting`), conflict-safe shortcuts (`Ctrl+K`, `Ctrl+Shift+U`, `Ctrl+,`, `Space` outside interactive controls/inputs) leaving browser-reserved keys (`Ctrl+1`/`Ctrl+2`, `Ctrl+U`, `Ctrl+J`) untouched, honest denied/unsupported notification guidance, and all six capability rows in Desktop Integration. Added `tests/test_phase81_desktop_polish.py` (`4 tests in 1.505s — OK`), ran full suite (`222 tests in 84.816s — OK`, including `test_desktop_packaging.py` inside a temp dir), and verified all flows in isolated Chrome (`http://127.0.0.1:8801`, zero console errors, zero HTTP >= 400). See [the handoff](docs/agent_handoff.md).

## Phase 82 — Visual testing and final review

**Status (Complete — pending user sign-off; standalone release requires separate authorization):** Executed the full regression suite (`222 tests in 84.552s — OK`, including `test_desktop_packaging.py` inside a temp dir with repository `dist/` untouched) and completed an end-to-end isolated mock/simulated Chrome walkthrough (`http://127.0.0.1:8802/`, `0` console errors, `0` HTTP `>= 400` responses across 50 requests). Verified Guest journeys (first use, Dark/Light/System cycling, Upload planning & upload-only completion, 3-file batch progress + actionable error, interruption/resume recovery, Library persistence, favorites, `Ctrl+K` search/no-matches, verified Download handoff) and Admin journeys (login gate, Overview with separate byte accounting, Visual Chunk Map with all 6 states + technical inspector + 160-chunk buckets, Network Visualizer `temporary_outage` synchronized RR vs TAMS playback & snapshot-only `LOCAL MOCK ACTIVITY` separation, Activity Summary segregation, logout cleanup), plus `Ctrl+,`, `reduced-motion`, and emulated `683×384` (200% zoom eq., zero overflow). Captured and inspected 6 sanitized screenshots under `docs/review_evidence/phase82/`. Published [phase82_visual_testing_and_final_review.md](docs/phase82_visual_testing_and_final_review.md) with the pass/fail/unrun matrix and **Conditional Go** release-readiness recommendation, and reconciled `docs/tams_calm_workspace_design.md`, `README.md`, `docs/plan.md`, and `docs/agent_handoff.md`.

All Adaptive Studio phases (71–82) are complete and ready for review.

## Unnumbered Release — Standalone Windows x64 Executable (`TAMS.exe` v1.2.0)

**Status (Promoted to `dist/tams-desktop-1.2.0-windows-exe/` for GitHub Releases upload; prior `v1.0.0`/`v1.1.0` ZIP releases preserved):**
- Added repository legal & safety files: [LICENSE](LICENSE) (MIT), [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md), and [DISCLAIMER.md](DISCLAIMER.md), and emphasized the disclaimer at the top of [README.md](README.md).
- Separate build lockfile `requirements-build.txt` (`pyinstaller==6.22.3`, `pywebview==6.2.1`, `pythonnet==3.2.1`); `requirements-lock.txt` untouched.
- Integrated user-supplied brand logo (`src/tams/assets/tams.ico`, `tams_logo.png`) and skippable MP4 startup splash (`startup_splash.mp4`, HTTP `Range` `206`, session-once + reduced-motion/`?no_splash=1` bypass). Version bumped to `1.2.0` (`2026-12-27`).
- Added frozen-safe `runtime_paths.py`, WebView2 host `desktop_window.py` (with offline default-browser fallback), `tams.spec`, `scripts/build_windows_exe.py`, and upgraded `launcher.py` (sanitized rotating logs, data-dir writability exit `3`, verified single-instance markers, `--browser`/`--no-splash`/`--setup-admin`). Built-in salted PBKDF2-SHA256 Admin hash remains active inside frozen `TAMS.exe` per user choice (override via `--setup-admin` or env vars; fail-closed via `TAMS_ADMIN_USERNAME=`).
- Updated release bundle staged at `dist/tams-desktop-1.2.0-windows-exe-v2/` (`TAMS.exe` `16,807,343` B, SHA-256 `f97726e0888a48e7326f826fd1ec84f05e4efee5dbc8e92685613d38cfe81a85`, `75` TOC entries, `0` forbidden hits, `tams.adapters.relay_adapter` verified in `PYZ.pyz`, plus `BUILD_MANIFEST.json`, `DISCLAIMER.md`, `LICENSE`, `THIRD_PARTY_LICENSES.txt`, and `SHA256SUMS.txt`). Includes Backend Relay client (`src/tams/adapters/relay_adapter.py`), shared `/v1/*` servers (`src/tams/relay_server.py` + `relay/cloudflare-worker/`), always-visible Discord/Telegram/R2 destinations, and unified purple `<body data-design="adaptive">` styling (`docs/relay_deployment_guide.md`).
- Verified: `node --check relay/cloudflare-worker/src/worker.js` (`exit=0`); full source suite `232 tests in 89.140s — OK (skipped=5)`; frozen `tests.test_windows_exe_packaging` `5 tests` passing; isolated Chrome visual check confirming purple accent unification, Preferences Backend Relay URL input, and visible Discord/Telegram/R2 destinations (`0` console errors, `0` HTTP `>= 400`).
- Earlier `dist/tams-desktop-1.2.0-windows-exe/TAMS.exe` was open on the host and left untouched with its matching manifest/checksums; close it and replace with `dist/tams-desktop-1.2.0-windows-exe-v2/` when ready.
- Remaining unrun/blocked checks noted honestly: clean bare offline Windows VM (no Python/WebView2), interactive native WebView2 window chrome inspection, physical DPI/screen-reader pass, code signing/SmartScreen, and live Telegram (`api.telegram.org:443` unreachable). See [windows_packaging_and_release.md](docs/windows_packaging_and_release.md).
