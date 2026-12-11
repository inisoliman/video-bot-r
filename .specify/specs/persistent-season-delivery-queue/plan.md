# Plan: persistent-season-delivery-queue

**Created:** 2026-12-10T23:24:57.625Z

## Tech Stack

Python + existing psycopg2/PostgreSQL. Immutable episode snapshot; job/session advisory locks; durable sending marker committed before Telegram, orphan sending -> uncertain terminal without replay. Persist 429 due time instead of sleep, guarded owner cancellation; separate idempotent stats transaction after durable receipt. Offline behavioral tests plus isolated PostgreSQL if local runtime available.

## Architecture

`season_delivery` validates/chooses episodes and persists through `QueueStore`.
`season_worker` polls after schema bootstrap; `JobSession` owns a session advisory
lock, commits intent, calls Telegram, then commits receipt. Separate statistics
transactions reconcile receipts. Stop row-locks the job and never waits on HTTP.

## Data Model

| Entity | Fields | Notes |
|--------|--------|-------|
| season_delivery_jobs | owner/chat, quality/title, total/missing, pace, next_at, status, stop_requested, progress message | Unique active chat |
| season_delivery_items | ordered position, episode/video/source IDs, status, Telegram receipt, confirmed_at, stats_recorded | Immutable selection; one episode per job |

## Risks

- Telegram can't guarantee exactly-once: unknown sends and orphan intent halt the job.
- Session locks require session affinity; unlock failure discards the connection.
- Lost commit response never triggers HTTP replay. Stats flag/counters commit atomically.
- Existing empty-DB bootstrap defect found live: corrected parent creation order and primary keys.

## Verification Strategy

- Offline: full unittest suite plus worker/control/subscription/startup boundaries.
- PostgreSQL: isolated local container, complete bootstrap twice, concurrency, process kill,
  rate-limit stop, uncertain receipts, accounting rollback and lost commit acknowledgement.
- Telegram/manual phone verification remains unperformed. No production access or deployment.
