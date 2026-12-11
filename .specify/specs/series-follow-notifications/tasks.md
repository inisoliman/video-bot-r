# Tasks: series-follow-notifications

- [x] Verify newer phase 3/4 source, pinned/installed 4.38.0 and 47 focused tests.
- [x] Read project context, define consent/baseline/identity/failure boundaries.
- [x] Add additive consent and notification schema with atomic account cleanup.
- [x] Add private opt-in/cancellation callbacks and explicit Arabic controls.
- [x] Add session-serialized poller, durable intent/receipt and atomic 429 deadline.
- [x] Verify 14 PostgreSQL follow cases plus 23 queue and 7 continuation cases.
- [x] Review correctness, privacy, failure races, clean code and meaningful coverage.
- [x] Final checks: 1042 offline tests, compileall, git diff --check; document results
  and remove disposable PostgreSQL container. No live Telegram/native layout verification.
- [ ] Operator Telegram/mobile smoke check; outside this local authorization.
