# Spec: Mini App series cards (development plan phase 6)

The current checkout already implements phases 1-5. Preserve those changes and
the existing paged video library, favourites, sharing, delivery and SDK fallbacks.

## User outcome

- A separate series view shows one card per name/category/language edition across
  all seasons and qualities, including unique episode, season and quality counts.
- Search and category filters paginate groups, never groups from one video page.
- Opening a series shows seasons, quality counts and missing-in-archive counts;
  selecting a season/quality shows numerically ordered, paged episodes. A duplicate
  episode/quality uses the newest archive row, as existing season delivery does.
- Episodes keep the existing signed private-send and favourite buttons. Viewing a
  series never sends videos, follows a series, or writes history/preferences.
- Unsigned/old clients can browse the existing public library and series summaries;
  detailed series browsing explains that Telegram launch data is required. Clients
  with initData need no new Telegram SDK method.

## Acceptance and limits

No inferred series from titles; invalid/incomplete episode metadata stays available
in the ordinary video library. Never mix categories, seasons or language editions.
Counts describe this archive, not external completeness. New JSON uses an allowlist,
no source chat/message/file identifiers or private progress. Signed initData goes in
a header, never a URL or persistent storage. Loading/empty/failure/retry/back paths,
stale requests, keyboard navigation and narrow RTL layouts must be verified.

No schema migration, new dependency, production contact, commit, push or deployment.
Native Telegram/mobile verification remains an operator task.
