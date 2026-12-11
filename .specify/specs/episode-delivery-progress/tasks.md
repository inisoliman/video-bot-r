# Tasks: episode-delivery-progress

- [x] Verify current phase 3 source, installed 4.38.0 and 27 focused tests; baseline 1007.
- [x] Review scope, privacy, missing quality/gap, retries and legacy-history limitations.
- [x] Add confirmed delivery timestamp, preference persistence and account cleanup.
- [x] Add private last/next/quality options and one-item durable queue with deduplication.
- [x] Exercise targeted offline callbacks and schema tests.
- [x] Verify receipt queries, migration and deduplication on disposable local PostgreSQL
  (7 phase-4 checks plus 23 existing queue checks; container removed afterward).
- [x] Review clean code, privacy, error paths and meaningful test coverage. Regression
  for history-before-send fails on the preserved earlier source and passes after the fix.
- [x] Run full offline checks: 1027 tests, all 73 local Chromium checks, compileall and
  git diff --check. Fixed the existing SyncThread test helper's Timer interference;
  no production behavior was changed to accommodate that test failure.
- [x] Update development plan, README, project tasks and phase documentation.
- [ ] Operator Telegram/mobile smoke check; no live service is authorized in this task.
