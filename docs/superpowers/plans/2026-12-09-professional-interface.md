# Professional interface refinement

> **For agentic workers:** Execute the existing user-authorized refinement directly with superpowers:executing-plans; verify the rendered application before preparing the release.

**Goal:** A consistent, square-edged research workspace with direct business labels and readable data tables, included in the still-unpublished 0.9.4 preview.

**Architecture:** Keep the current native webview, navigation, actions and research engine. Refine the existing shared `flat.css` tokens and component rules rather than introduce a new UI framework. Data freshness remains a view of the original verified records; shorten presentation copy without changing eligibility, collection, forecasts or accounts.

**Design references:** Anthropic `frontend-design`; Impeccable Operate/clarify/polish and craft floor; IBM Carbon data-table structure. The user's explicit square-edge brief takes priority over generic radius advice. Existing native fonts, Q mark and quiet neutral palette remain. Use a consistent 4 px spacing scale, 32 px controls, 13 px body, 12 px supporting text, aligned headings and tabular numbers. Meaningful status colors and focus remain visible.

**Scope:** Buttons, fields, navigation, tabs, labels, progress bars, dialogs and replay surfaces use square edges; replace redundant card borders with spacing or separators. Preserve the previously requested circular update indicator, round radio/status dots, chart hit targets and native OS window frame. Preserve each existing action and control ID. No dependency, polling, provider, schedule, strategy or account change.

**Copy:** Use concrete nouns for headings and action verbs for buttons. Remove rhetorical questions, implementation terms such as main/Shadow from ordinary flows, redundant introductions and conversational assurances. Preserve meaningful failure reasons, data limitations, simulation status and recovery actions. Source records and model-generated reports are not rewritten.

## Tasks

- [x] Refine shared CSS at `src/shaq_daily_oracle/desktop/flat.css`; remove scoped residual radii from `style.css` only where inherited rules otherwise override the shared system. Inspect run, editor, history, connections, data, updates and replay at normal/narrow widths.
- [x] Rework `renderData` in `desktop/app.js`: one heading supplied by its existing dialog, a scroll-contained semantic table, consistent ET date/time display, stable status/source columns and expandable notes. Preserve every item and escape all dynamic text. Add focused executable tests for timezone conversion, absent/malformed timestamps and HTML escaping.
- [x] Audit UI strings in `app.js`, `workbench.js`, `connections.js`, `review.js`, `today_progress.js`, `accounts.js`, `software_updates.js`, `comparison.js` and `index.html`. Edit only presentation notes in `LabService.data_status`; keep status computation and data dependencies unchanged.
- [x] Run relevant UI/data-status regressions and visual checks. Verify settings, model choices, update visibility, dialog state and scroll behavior. Review the final diff before native packaging.
- [ ] Commit one complete UI change, run one full three-platform acceptance at that commit, replace the previous unpublished candidate asset set, install locally with preserved records, merge and publish the user-authorized 0.9.4 preview. Never publish the previous packages as if they included this UI change.

## Review focus

- Date/time conversion uses explicit New York time, including DST; missing or malformed input remains visibly missing/original.
- Long provider names, source URLs and statuses cannot force vertical word-by-word labels or overflow the dialog.
- Narrow windows retain all data via a contained scroll area; no clipping of actions or loss of keyboard focus.
- Native checkbox/radio shapes and the conditional circular download button retain their established function.
- Shorter copy preserves distinctions between stale data, no event, missing data, partial failure and connection failure; original financial records stay intact.

## Delivery state at start

PR 3 is merged at `de61ce49a34af71364b06bb8e45893fa45365d20`; its tree equals the already-tested `abcf7cf` tree. No 0.9.4 release or draft was created before this request. The user confirmed merge/publication and then requested this refinement before the update. Existing `0.9.4-abcf7cf` assets are retained as the previous candidate, not the final UI delivery.

## Added scope: interface languages

User requested Simplified Chinese, Traditional Chinese and English in settings. Add a dedicated `ui_language` preference (`zh-CN`, `zh-TW`, `en`), defaulting to existing Simplified Chinese. Persist through the native settings bridge, separate from model configuration and research identity. Translate interface labels and statuses from a shared catalogue; preserve original report bodies, editable methods, identifiers and form values. Switching language updates text and accessible labels in place, retaining open sections, focus, selections and scroll position. Verify all three at desktop/narrow widths and after reload.

Backend preference and translation catalogue are independent workstreams under the parallel-agents skill; parent owns the translation runtime, UI integration, protected report markup and final integration. Only the completed integrated UI is packaged.

## Local acceptance

129 focused UI, translation, settings, data truth and replay navigation checks pass. Browser inspection confirmed Simplified/Traditional/English switch and persisted choice, data table coverage, 980 px layout without page overflow, native dialog keyboard focus and Escape restoration. Fresh whole-diff review findings were resolved with regressions: independent language preference file, original-report protection, canonical translated-text identity, stable dirty labels and validated ET display. Three-platform native packaging remains the final release gate.
