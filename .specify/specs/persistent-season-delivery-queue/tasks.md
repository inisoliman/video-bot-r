# Tasks: persistent-season-delivery-queue

**Created:** 2026-12-10T23:24:57.644Z

> Mark tasks `[x]` as they complete. Keep each under 30 minutes.

- [x] Read current context and preserve dirty changes; baseline 981 offline tests.
- [x] Add atomic durable snapshots, session locks, intent and receipt state machine.
- [x] Add separate idempotent statistics reconciliation and restart poller.
- [x] Add Arabic progress/refresh/owner stop, including subscription-outage bypass.
- [x] Replace obsolete process-local worker and tests with persistent boundary checks.
- [x] Verify isolated PostgreSQL including process death, concurrent workers and DB faults.
- [x] Fix bootstrap parent/key order discovered against an empty PostgreSQL schema.
- [x] Review production changes with clean-code-guard and test-guard.
- [x] Document workflow, rollback, verification and residual uncertainty.
- [ ] Real Telegram/mobile smoke run by operator; outside this local implementation.
