# Plan: Mini App series cards

Existing constitution applies. Clarified from current code: keep video browsing as
the initial view; series browsing is opt-in via a visible view control. Read-only
series summaries are public like the current library; details require existing
HMAC validation and positive signed user ID, with no personal data in the response.

## Architecture

`miniapp_series.py`: strict PostgreSQL grouped query for summaries (filter before
pagination; count unique season/episode pairs); existing `get_series_videos` for
one series and shared `season_identity`/quality/dedup rules for details. No schema
or persistent state change. Mini App routes serialize allowlisted presentation
fields. The existing `/api/library` and `/api/open-video` contracts stay intact.

UI: series/video switch -> paged summaries -> series heading and season/quality
selects -> existing episode cards. Reuse request tickets so late errors/successes
cannot overwrite another view. Back restores the series search/filter page.
No native dialog or new SDK capability required; use ordinary HTML controls.

## Engineering review

APPROVE: strict DB failures must produce generic errors rather than empty success;
one series read computes all quality counts but returned episodes are bounded by
the existing page size. SQL must not cast malformed metadata to integers, and all
search/filter values must be parameters. New reads must not touch Telegram, stats,
follow consent, delivery preferences or private progress. No new migration/rollback
hazard. Full-archive grouping costs a query scan; an index needs measured workload,
not speculative migration. Review error, stale request, deleted seed, absent season,
unknown quality, duplicate rows, sparse episodes and missing season cases.

## Verification

Offline tests: real Flask routes, real signature checks, actual grouping functions,
malformed metadata, separation/dedup/numeric order/pagination and secret exclusion.
Disposable local PostgreSQL: actual grouped SQL, filters, pages, missing values.
Offline Chromium: production HTML/routes with fake data, old/no SDK, read errors,
retry, back, stale replies, signed episode send, narrow/tablet/desktop screenshots.
Full existing suite, compileall and diff check. Telegram/phone stays unverified.
