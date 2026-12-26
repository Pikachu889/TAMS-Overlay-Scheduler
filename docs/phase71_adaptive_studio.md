# Adaptive Studio design foundations

Open [the component preview](phase71_component_preview.html) directly in a current desktop browser from the repository. The preview uses the shared styles and JavaScript from `src/tams`. Its Library example uses synthetic data, and its actions simulate feedback locally. The application service and desktop bundle continue to serve their existing assets. The preview lives outside the bundle's asset allowlist.

## Theme and tokens

The existing Settings file retains `dark` and `light` values and accepts `system`. The default stays Dark. Settings → Appearance & Library offers all three choices. The sidebar control and Alt+T cycle Dark → Light → System. The server settings are authoritative for the application, and the browser cache supplies the initial render before settings load. The preview has its own browser cache and defaults to System.

Use `data-design="adaptive"` on the document element to enable the Adaptive Studio palette. The theme initializer sets `data-theme-preference` to the saved choice and `data-theme` to the rendered Light or Dark palette. System follows `prefers-color-scheme` and never writes the resolved color scheme as the user's preference.

| Semantic token | Existing component token | Use |
|---|---|---|
| `--canvas` | `--bg` | Page background |
| `--layer` | `--panel`, `--surface` | Cards and fields |
| `--layer-raised` | `--surface-subtle` | Segmented backgrounds and secondary hover |
| `--primary` | `--accent` | Primary action and selection boundary |
| `--secondary` | | Confirmed progress and secondary indicators |
| `--success`, `--warning` | `--ok`, `--warn` | Status accents paired with a text label |

Use `--text` and `--muted` for text, `--control-border` for actionable boundaries, and `--focus` for the keyboard outline. Use the matching on-color foreground on filled buttons, and the status ink paired with its status background for notice text. The Phase 35 tests check those text pairs at 4.5:1 and control borders, focus, and progress accents at 3:1.

Use Segoe UI and system fallbacks with `.studio-heading`, `.studio-caption`, and `.studio-metric` for predictable typography. Use the existing 4–32 px spacing scale, 6–12 px radii and two shared elevations. Motion uses `--ease-calm` and the shared durations for hover (150 ms), press (100 ms), toggle (200 ms), menu (180 ms), panel (250 ms), page (240 ms) and feedback (400 ms). Later phases can use these durations when applying transitions. The existing reduced-motion rules also apply to the preview.

## Components

| Component | Implementation |
|---|---|
| Button | Use a native `button` with `.sec`, `.ghost`, or `.danger` for variants. Preserve the action label or announce pending work separately. Use `disabled` to prevent duplicate activation and `aria-busy` during work. |
| Input | Associate a visible label or a screen-reader label. Use `aria-invalid` and `aria-describedby` for an actionable error. |
| Toggle | Use the `.studio-toggle` label with a checkbox carrying `role="switch"`. Its native checked state controls the visual. |
| Segmented tabs | Use `.studio-segments` with a tablist, named tabs, and linked tabpanels. Set the initial selected tab and hidden panels in HTML. Call `TamsShared.bindSegmentedTabs(tablist)` once for left/right and Home/End support. |
| Card | Use `.card` with a heading. Use the notice inside the card to describe loading or a partial result without hiding usable content. |
| Dialog | Use a native `dialog.studio-dialog` with an accessible title. Open with `showModal()`, set initial focus, and handle explicit Cancel and Escape. The browser restores focus to the opener. |
| Menu | Use `details.studio-menu` with a summary and ordinary action buttons in `.studio-menu-list`. Close on selected actions and Escape, and restore focus to the summary. |
| Notification | Keep a `.studio-notice` status region in the DOM, use `data-tone` for success, warning, or error, and state the result and available action in text. |
| Progress | Use labeled native `progress.studio-progress`. Set `value` only for confirmed progress. For indeterminate work, omit `value` and describe the current state in text. |

## Review path

1. Open the preview. Choose Light and Dark, then choose System and change the browser or OS theme. Reload to verify the selected mode.
2. Tab through Theme, Upload, Search, Preview state, the active file-group tab, and file actions. Use arrow keys within the tablist. Open Upload with Enter and dismiss it with Escape. Check that focus returns to Upload.
3. Select Empty, Loading, Partial results, and Failed. Retry to see the recovered state. Use the search and Favorite controls, then narrow the viewport to check wrapping.
4. In an isolated application instance, save System in Settings, reload, and change the browser theme preference again. Save an explicit mode and repeat the preference change.
