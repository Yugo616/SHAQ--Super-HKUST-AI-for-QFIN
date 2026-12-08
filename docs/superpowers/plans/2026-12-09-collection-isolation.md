# Market collection isolation implementation plan

> **For agentic workers:** Use superpowers:executing-plans and verify each bounded change before integration.

**Goal:** A failed public-market request group must not discard independent healthy groups, while an unusable universe or unsafe failure remains explicit.

**Architecture:** Keep the existing per-symbol recovery and candidate/evidence rules. At the grouped acquisition boundary, retain known partial-capable provider results and sanitized group failure receipts. Reuse an already successful configured chart endpoint across owned workers without altering evidence identity or provider permissions.

**Tech Stack:** Python, unittest, existing isolated collection worker.

**Spec:** User-authorized per-stock failure recovery, complete necessary data, unchanged two methods and histories; overnight timing audit under outputs/shaq-model-sync-2026-12-08/overnight/timing.

## Constraints and review focus

- No new provider, fabricated bars, relaxed candidate rules, changed concurrency, or historical writes.
- Authorization, protocol/integrity, resource, and programming failures remain failures.
- All stock data unavailable must fail even when benchmark data exists.
- A failed middle group must not lose preceding or following groups; missing data stays missing.
- Endpoint preference is transport state, restricted to configured URLs; it does not alter source identity or retries.
- Replay remains separate from timely prediction; do not truncate late research evidence merely to improve a deadline metric.

## Task 1: Preserve healthy acquisition groups

- [x] Add failing integration tests in tests/test_research_collection.py for daily/intraday middle-group failure, unavailable universe, and unsafe errors.
- [x] In research_collection.py continue only classified recoverable errors from a partial-capable market provider; preserve group diagnostics in frozen raw status.
- [x] Run collection, recovery, progress, and preparation tests.

## Task 2: Carry verified endpoint preference between workers

- [x] Add failing tests for a successful backup in one group reused by the next, and rejection of unknown URLs.
- [x] Pass an optional preferred configured endpoint through collection_worker.py and return the working endpoint on success; keep original configuration and checkpoint hashes fixed.
- [x] Verify worker protocol, fallback permission boundaries, and source receipts.

## Task 3: Integration

- [x] Review independent bounded power assertion change and its tests.
- [ ] Run combined regression checks and one exact-head three-platform workflow after necessary changes are batched.
- [ ] Update local installation through verified native packaging, with backup and original account records preserved.
