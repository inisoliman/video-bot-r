# Clarifications: series-follow-notifications

- Private callback is explicit consent and proves an existing private bot conversation;
  no inference from favorites/history. 403 disables future alerts for that follow.
- Follow spans seasons, keeps category/edition separate, and ignores quality in episode
  identity. The existing season selection handles explicit video/quality delivery.
- First opt-in and re-enable baseline current episodes. Inactive-period backlog is not
  notified. Opt-out keeps deduplication history; account deletion removes it.
- The user authorized local code/tests, including disposable local PostgreSQL; live
  Telegram/mobile and production access remain outside scope.
