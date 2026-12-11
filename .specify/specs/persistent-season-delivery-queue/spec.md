# Spec: Persistent season delivery queue

**Slug:** `persistent-season-delivery-queue`
**Status:** implemented locally; live Telegram verification pending
**Created:** 2026-12-10T23:24:35.233Z

## What & Why

Phase 1 only: snapshot ordered episodes/quality to PostgreSQL, persistent progress and stop, one active job per chat, cross-worker exclusion, safe restart, no automatic retry for ambiguous Telegram sends; confirmed receipts and separately idempotent view/history accounting; tests offline and optional isolated live PostgreSQL verification. No library upgrade, commit, push or deploy.

## User Stories

- As a user, I can request a quality once, read confirmed N/M, and stop remaining work.
- As an operator, I can restart workers without losing requests or replaying uncertain media.

## Acceptance Criteria

- Pending requests and ordered quality snapshots survive process restart.
- Competing workers cannot copy the same request concurrently.
- Stop cancels pending work and durable 429 deadlines; an already started HTTP call may finish.
- Orphan sending intent and transport uncertainty halt the entire request without replay.
- Only confirmed durable receipts feed atomic idempotent views/history accounting.
- Accounting or notification failures cannot resend media.
- Behavioral tests exercise cancellation, concurrent workers, process death and commit failures.

## Non-Functional

- Bounded polling, no network transaction locks, no new dependency.
- Owner and original-chat checks on progress/stop; stopping bypasses subscription outages.
- Named Arabic progress/stop controls; no secrets or backup data copied into source.

## Out of Scope

- Library upgrades, shareLibrary, next episode, follow notifications, Mini App series cards.
- Commit, push, production deployment, production DB or Telegram access.

## Open Questions

- None blocking implementation; residual Telegram uncertainty is deliberately terminal.
