# TAMS Calm Workspace Design

## Direction

The team selected Calm Workspace. Use warm neutral surfaces, teal accents, soft borders and generous spacing. Give the admin workspace a darker technical option while retaining the same typography, spacing and component states.

## Starting palette

Use these as initial design values and adjust for readable contrast during review.

| Token | Light | Dark |
|---|---|---|
| Background | #F5F5F0 | #141C22 |
| Surface | #FFFFFF | #202B33 |
| Text | #172B30 | #E8F1F0 |
| Muted text | #52666A | #ADBFBE |
| Border | #D4DEDA | #36484D |
| Accent | #087F78 | #51C7BA |

Use a system sans serif font, a consistent spacing scale of 4, 8, 12, 16, 24 and 32 pixels, and restrained corner rounding. Use a visible focus indicator and text alongside status colors. Check contrast for actual foreground and background combinations.

## Navigation

The user workspace has Upload, Library and Activity. Put the primary action near the page heading. Show details for the selected file in context. Keep preferences in a dedicated view.

The admin workspace has Overview, Providers, Experiments and Reports. Keep the overview concise and link to detailed pages. This navigation is a visual organization decision.

## Screen behavior

Support multiple files through Browse and drag and drop. Show names and sizes. Each library row has a clear retrieval action. Display per-file progress and batch totals separately. Use actual progress events and show unknown estimates as unavailable.

## Review

Compare Upload, Library, transfer details and Admin Overview in both themes. Check long filenames, empty states, keyboard navigation and Windows display scaling. Respect reduced motion preferences.

## Reconciliation with Adaptive Studio (Phases 71–82)

The approved **Adaptive Studio** redesign (**Phases 71–82**, documented in [plan.md](plan.md), [phase71_adaptive_studio.md](phase71_adaptive_studio.md), and [phase82_visual_testing_and_final_review.md](phase82_visual_testing_and_final_review.md)) supersedes the initial **Calm Workspace** starting palette and navigation layout above:

- **Palette:** Adaptive Studio replaces the original warm-neutral/teal starting values with a dark-first + crisp light neutral palette (`#111318`/`#1B1E26` dark, `#F5F6F9`/`#FFFFFF` light), violet primary actions (`#8B85FF` dark / `#6258E8` light), cyan secondary network emphasis (`#50C7E8` dark / `#087D9C` light), and semantic success/warning/error colors paired with non-color symbol cues.
- **Navigation:** The **File Library** is the everyday default home with a focused Upload dialog (`Ctrl+Shift+U`), a dedicated **Transfer Center**, Activity, Storage, and Preferences. **Admin Studio** is gated behind server-side authentication (`admin_auth.py`) and organized into 9 destinations (`Overview`, `Providers`, `Network Visualizer`, `Scheduler Lab`, `Experiments`, `Availability`, `Diagnostics`, `Activity Summary`, `Reports`).
- **Preserved Calm Workspace principles:** Focused everyday tasks, generous spacing (`4/8/12/16/24/32 px`), visible keyboard focus, non-color status cues alongside text, honest real telemetry (separate uploaded/downloaded/verified bytes and explicit unavailable states), reduced-motion respect, and strict separation of technical Admin controls from the guest workspace.