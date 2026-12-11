# Clarifications: persistent-season-delivery-queue

**Created:** 2026-12-10T23:24:57.607Z

## Decisions

- User handoff supplies acceptance criteria; no additional user clarification needed.
- Keep group delivery and all season/category/language/quality selection rules.
- One active request per chat; only requester in that chat can stop or inspect it.
- Stop during in-flight HTTP permits its final receipt but blocks the next episode.
- Unknown outcomes never resume automatically, even if intent was saved before actual HTTP.
- Use direct/session-pooled PostgreSQL for session advisory locks; no transaction pool support.
- Local backup is data-only; inspect column names, do not restore or print its contents.
