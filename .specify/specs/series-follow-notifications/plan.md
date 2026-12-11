# Plan: series-follow-notifications

## Architecture and flow

Existing season controls -> actor-owned private callback -> FollowStore consent and
baseline transaction. Dedicated poller -> global PostgreSQL session lock -> one due
follow -> catalog reconciliation -> channel membership -> durable intent -> consent
and catalog recheck -> text send -> receipt. No row lock or transaction during HTTP.
Cancellation bypasses membership checks but retains private ownership checks.

## Data

- series_follows: owner, normalized name/category/edition identity, active, deadline;
  unique owner/identity.
- series_notifications: follow/season/episode unique key, representative video, status,
  Telegram receipt; cascade on consent/account deletion.

## Review and risks

Engineering review: APPROVE with atomic 429 status/deadline, final consent/catalog
checks, cancellation/re-enable race guard, and no replay after receipt failure.
Serialized conservative polling can delay large follow lists. Metadata identity changes
may create a different episode; renamed/moved series require explicit re-subscription.
There is no retention scheduler, new quota or delivery SLA in this phase.

## Verification

Offline: callback ownership, malformed inputs, subscription bypass, send outcomes,
403/429, worker idempotence and boot readiness; full existing suite.
Local PostgreSQL: real bootstrap twice, concurrent opt-in, competing session, baseline,
reindex, cancellation during HTTP, restart and database/receipt faults, account cleanup.
Operator later: Telegram/mobile consent, new episode, cancel, blocked user and layout.
