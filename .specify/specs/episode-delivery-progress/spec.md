# Phase 4: confirmed episode delivery and preferred quality

Scope: Telegram development plan phase 4, after verifying existing phase 3 locally.
Preserve all earlier dirty changes. No upgrade, production connection, commit or deploy.

- In private chat, each season entry exposes confirmed last delivery and next episode.
- Actor identity comes from Telegram, never callback arguments. Groups cannot reveal history.
- A global quality preference is explicitly saved/cleared; explicit individual/season
  selections retain their current meaning and do not silently overwrite the preference.
- Next means exactly episode N+1 in the same season, category and language edition.
  A gap, missing quality or end does not skip, cross season or substitute quality.
- Last means resend the actual last confirmed episode/quality, on explicit request only.
- Legacy history is not proof of delivery. No playback/watched claims or legacy backfill.
- Reuse durable queue receipts, stop, rate handling and uncertainty semantics. A click
  against a confirmed position is deduplicated durably; stale buttons cannot advance twice.

Plan: additive nullable confirmed timestamp and preference table; receipt-aware strict
query; one-item queue requests with unique deduplication key; private callback options.
Preference cleanup joins existing atomic account-data deletion. No new dependencies.

Verification: offline real callbacks with transport/DB blocked; isolated disposable
PostgreSQL for migration, receipts, delayed reconciliation and duplicate requests;
full offline suite, compileall and diff checks. Telegram client layout/live delivery
remain operator checks, outside this local task.
