# TAMS Phase 35 — Shared Visual System (Calm Workspace)

**Direction:** Calm Workspace (approved in Phase 34, documented in [tams_calm_workspace_design.md](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/docs/tams_calm_workspace_design.md)).  
**Stylesheet:** [ui_theme.css](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/ui_theme.css) (served at `GET /ui_theme.css`).  
**Shared JS components:** [ui_shared.js](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/ui_shared.js) (`window.TamsShared`).  
**Dependencies added:** None. **Secrets stored:** None.

## 1. Color Tokens & Contrast Ratios (WCAG AA)

| Token | Light | Dark | Admin Dark Override |
| --- | --- | --- | --- |
| `--bg` | `#F5F5F0` | `#141C22` | `#0E151A` |
| `--panel` | `#FFFFFF` | `#202B33` | `#182229` |
| `--surface` | `#FFFFFF` | `#1A242B` | `#121A20` |
| `--surface-subtle` | `#EDEFE9` | `#10171C` | `#0B1115` |
| `--text` | `#172B30` | `#E8F1F0` | `#E8F1F0` |
| `--muted` | `#52666A` | `#ADBFBE` | `#ADBFBE` |
| `--border` | `#D4DEDA` | `#36484D` | `#2C3D42` |
| `--accent` | `#087F78` | `#51C7BA` | `#51C7BA` |
| `--accent-ink` | `#FFFFFF` | `#0B2224` | `#0B2224` |
| `--ok-ink` / `--ok-bg` | `#14634A` / `#E8F5EF` | `#86E5BE` / `#16322B` | inherited |
| `--warn-ink` / `--warn-bg` | `#7C4A03` / `#FEF5E4` | `#FCD47B` / `#332A16` | inherited |
| `--err-ink` / `--err-bg` | `#991B1B` / `#FDECEC` | `#FCA5A5` / `#3A1D21` | inherited |
| `--danger-bg` / `--danger-ink` | `#B91C1C` / `#FFFFFF` | `#B91C1C` / `#FFFFFF` | inherited |

All primary text, muted text, accent button/link, semantic status, and admin surface pairs meet WCAG AA (`>= 4.5:1`), verified programmatically in `tests/test_phase35_visual_system.py`.

## 2. Spacing, Typography & Motion

- **Font stack:** System sans-serif (`--font-sans`) and monospace (`--font-mono`) with `rem` sizing (`--text-xs: 0.75rem` to `--text-xl: 1.5rem`, `--lh-base: 1.5`) so Windows display scaling (100%, 125%, 150%, 175%) scales cleanly.
- **Spacing scale:** `--space-1: 4px`, `--space-2: 8px`, `--space-3: 12px`, `--space-4: 16px`, `--space-5: 24px`, `--space-6: 32px`.
- **Corner radii:** `--radius-sm: 6px`, `--radius-md: 10px`, `--radius-lg: 12px`, `--radius-pill: 999px`.
- **Reduced motion:** `@media (prefers-reduced-motion: reduce)` collapses transitions and animations (`indeterminate`, `.spinner`).

## 3. Shared Component States

| Component | Default | Hover | Focus-visible | Disabled | Loading | Error |
| --- | --- | --- | --- | --- | --- | --- |
| Buttons (`button`, `.sec`, `.ghost`, `.danger`) | Teal / neutral / transparent / red | Darker teal / subtle neutral / soft teal / darker red | `2px solid var(--focus)` | `opacity: 0.5`, `not-allowed` | `[aria-busy="true"]` / `.is-loading` | Pair with `.banner.err` |
| Form fields (`input`, `select`, `textarea`) | `--surface` + `--border` | `--accent` border | `2px solid var(--focus)` | `--surface-subtle`, `opacity: 0.55` | `.is-loading` | `[aria-invalid="true"]` / `.field-error` |
| File rows (`.file-row`, `.dest-item`) | `--surface` + `--border` | `--accent` border | Inner control focus ring | Inner control disabled | `.is-loading` | `.is-error` |
| Status badges (`.badge`) | Dot + text label | — | — | — | Pair with `.spinner` | `.badge.err` (dot + text) |
| Dialogs (`.tams-dialog`) | `--panel` + `--shadow-md` | — | Button focus ring | Disabled confirm button | `[aria-busy="true"]` | Inline `.banner.err` |
| Empty states (`.empty-state`) | Dashed border + title + desc | — | — | — | Replace with `.loading-state` | Replace with `.banner.err` |

## 4. Shared JS Builders (`window.TamsShared`)

- `renderStatusBadge(state)` — indicator dot + text label (never color-only).
- `renderEmptyState(title, description)` — consistent empty state container.
- `renderFileRow(item, actionsHtml)` — filename + size + optional note + actions (no `source_path`).
- `renderLoadingState(message)` — polite ARIA live spinner + text.
- Existing helpers preserved: `formatBytes`, `formatDate`, `formatEta`, `normalizeProgress`, `renderProviderSummaryRows`.
