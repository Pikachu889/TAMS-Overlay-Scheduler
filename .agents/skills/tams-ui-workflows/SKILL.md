---
name: tams-ui-workflows
description: Implement focused TAMS interface workflows such as file selection, library retrieval, progress and navigation using existing service responses and the Calm Workspace design.
---

# TAMS UI Workflows

Read docs/tams_calm_workspace_design.md and inspect src/tams/ui_static.html, src/tams/ui_shared.js and the relevant handlers in src/tams/ui_service.py.

Work on the requested view. Reuse shared formatting and components where they already exist. Keep provider details in the service layer and preserve the existing transfer lifecycle.

Handle Browse and drop through the same file selection flow. Display filenames and sizes. Keep per-file progress separate from batch totals. Place Retrieve beside each eligible library item and show its result in context.

Keep detailed metrics in admin views. Use actual status data, prevent overlapping refresh requests and provide a useful state when a request fails.

Report the files changed, observed behavior and checks performed.