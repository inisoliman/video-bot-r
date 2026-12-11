# Spec: series-follow-notifications

Status: implemented locally; Telegram/mobile verification pending.

## Outcome

Members explicitly opt in from their own private chat. Follow spans seasons of the
same series, category and language edition. A text alert opens existing season quality
choices; it never sends video automatically or changes history/view counters.

## Acceptance criteria

- Existing logical episodes at opt-in form a baseline; new quality/reindex does not
  repeat an episode alert, including after restarts.
- Owner-only cancellation works even when channel membership checks fail.
- Database/session failures prevent new HTTP. Durable intent precedes sending;
  ambiguous outcomes are terminal and only explicit 429 can retry after its deadline.
- Concurrent opt-ins and pollers cannot duplicate logical episode alerts.
- Account deletion removes consent and ledger atomically.

## Constraints

Preserve current functionality and dirty changes. No new dependency, secret, live
Telegram, production DB, commit, push or deployment. No exactly-once claim, metadata
repair, paid messages, historical backfill or new Mini App layout in this phase.
