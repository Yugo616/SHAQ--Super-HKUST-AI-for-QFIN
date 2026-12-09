# Premarket request window implementation plan

> **For agentic workers:** Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Remove unused prior-session intraday data from public chart requests without losing usable analysis or per-stock failure isolation.

**Architecture:** Request the cutoff's New York calendar day in `PublicHistoryRecovery`, preserving completed-bar filtering. Distinguish a successfully answered empty request from a failed request in both per-symbol recovery and grouped premarket collection. Daily history, provider failover, ranking and production strategy stay unchanged.

**Tech Stack:** Existing Python providers, workers and unittest fixtures; no new dependencies.

**Spec:** The user requires useful free data, bounded recovery and unaffected healthy stocks. The frozen Dec 4/7/8 audit found identical 1,563 observations and candidate orders with the day window; 401 observations become valid empty responses. Only actually failed groups should propagate their existing failure diagnostics.

## Global constraints

- Preserve the accepted release candidate `627dd35`, installed application, original evidence and both account methods.
- No replacement bars, authenticated-source bypass, changed retry limits or widened fallback request.
- Preserve per-symbol errors in diagnostics; all-failed unsafe groups still abort.
- Preserve live no-current-stock-price rejection and explicit historical replay labeling.
- Do not infer request latency reduction from response-byte estimates.

## Review focus

- Valid empty replies mixed with a failed symbol must not become a whole-group outage.
- Entire stock-group failures cannot be hidden by successful benchmarks.
- All-current-data-empty live requests must not initiate research; explicit replay can use existing daily fallback after a valid empty answer.
- New York date boundaries must be independent of caller timezone and daylight saving.
- Incomplete bars, daily checkpoints and source identities retain existing handling.

## Tasks

- [x] Pin empty-success, all-failed, time-zone, completed-bar and collection/replay behavior with failing tests in the two existing test modules.
- [x] Make minimal changes in `public_history_recovery.py` and `research_collection.py`, run focused regressions.
- [x] Re-run the frozen candidate equivalence through the implemented provider path; inspect only new output.
- [x] Obtain independent review, verify source diff and preserve the new branch separately from the accepted delivery.

## Ledger

- Base: `627dd3520d0d601137c67e3b9d9ac2d2dc97a94f` on isolated `codex/premarket-window`.
- Native worktree creation did not return; confirmed no worktree or attachment, created a Git worktree and successfully attached it to this chat.
- Ruling: a valid empty response counts as an answered request. Preserve existing per-symbol isolation (including diagnosed per-symbol failures); do not introduce a new global-abort policy based on data volume. Existing whole-group unsafe failure priorities remain in force.
- Baseline: 52 provider/collection tests passed. Six new regression methods produced 20 failing subcases and five errors on the baseline, then all 58 provider/collection tests passed after the fix.
- Final regression: 113 tests across provider recovery, collection, workers, progress, current-day gates, premarket volume and transport retry passed. Includes the added public-provider integration check for a mixed empty/error group followed by healthy groups. `git diff --check` passed.
- Independent review: seven focused tests and a real worker JSON boundary probe passed; daily missing data still fails and the new empty-answer rule does not change daily cache identity. No actionable findings.
- Frozen implemented-provider replay: 1,493 raw response hashes rechecked, 24 actual request groups, 1,563 symbol/benchmark states, 1,489 ranked rows and all selected candidate orders preserved. The 70 original connection diagnostics were retained exactly. Fifteen timezone/boundary cases and eight independently run contract tests passed.
- Integration ruling: preserve the branch for review; do not mutate the already accepted application, release packages or PR #3. No new native packaging or live-network performance claim is made.
