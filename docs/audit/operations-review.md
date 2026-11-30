# Operations / Maintenance Source Audit — video-bot-r

Read-only static audit of runtime & maintenance tooling outside the core/handler
hot path. Produced for the whole-project source audit. The original audit ran
**no scripts, no live DB/Telegram/Render contact, no dump restore, and no tests**;
product source was not modified by the audit itself.

**Status: the scoped fixes in §4 were implemented afterwards (code written, no
execution).** Implementation ran no script, no import that connects, no restore, no
live DB/Telegram/Render contact, no install, and no Git publication. Nothing was
staged, committed, pushed, or deployed. `docs/backup.sql` was never modified.

- Scope owner: operations tranche (this file).
- Concurrently owned (NOT edited here): `member-media-review.md`, `admin-comments-review.md`.
- Method: full-file static read of all 25 assigned files; entrypoint mapping via
  call/import search; structural inspection of `docs/backup.sql` (read-only).
- Deferred to lead, run once after ALL edits: `python -m unittest discover -s tests`
  and `git diff --check`. **Not executed** (see §5).

Convention: identifiers/SQL shown verbatim from source. Personal values
(usernames, Telegram `user_id`s, real `file_id`s, `DATABASE_URL` credentials) are
redacted as `<…>` and never reproduced here.

---

## 1. Coverage (read coverage per file + reachability)

All assigned files were read in full. "Entrypoint" = how the code is reached in
practice (verified by call/import search, not assumed).

| File | Lines | Reachability / entrypoint | Class |
|---|---:|---|---|
| `scripts/pg_backup.py` | 155 | CLI `python scripts/pg_backup.py <out.sql> [--data-only]` | operator backup tool |
| `history_cleaner.py` | 373 | **live**: `webhook_bot.py:28` import, `start_history_cleanup()` at `:2016` (daemon thread) | scheduled runtime |
| `db_audit.py` | 359 | CLI (`python db_audit.py > report.txt`) | read-only diagnostic |
| `db_optimizer.py` | 216 | CLI / admin action | production mutator (index/ANALYZE) |
| `migrate_database.py` | 367 | CLI, interactive confirm | destructive migration |
| `check_file_ids.py` | 192 | CLI (`--check/--clean/--execute`) | check + gated UPDATE |
| `fetch_history.py` | 109 | CLI one-shot legacy | self-described one-time fetcher |
| `fix_database_file_ids.py` | 171 | CLI | forward→re-fetch writes |
| `fix_videos_professional.py` | 182 | CLI | copy/forward→re-fetch writes |
| `reset_file_ids.py` | 52 | CLI, gated `--confirm` | destructive bulk NULL |
| `extract_channel_thumbnails.py` | 155 | CLI | forward→thumbnail writes |
| `update_thumbnails.py` | 175 | CLI one-shot | send_video→thumbnail writes |
| `update_metadata.py` | 104 | **live**: `callback_handlers.py:34` admin job | rebuild metadata |
| `bot_manager.py` | 100 | helper (PID guard) | runtime helper |
| `stream_utils.py` | 101 | import (`config`); stream-token codec | security-sensitive util |
| `scripts/__init__.py` | 1 | package marker | inert |
| `scripts/convert_docs_to_video.py` | 198 | **live**: `callback_handlers.py:679` admin job | doc→video conversion |
| `scripts/heal_archive.py` | 135 | **live**: `callback_handlers.py:631` admin job | archive heal |
| `scripts/pytba_probe.py` | 71 | CLI probe (offline type build only) | read-only probe |
| `legacy/bot.py` | 16 | none (reference stub) | inert |
| `legacy/keep_alive.py` | 13 | none (reference stub) | inert |
| `scratch/check_counts.py` | 21 | none found | scratch, top-level connect |
| `handlers/maintenance_progress.py` | 116 | used by 3 admin maintenance jobs | progress UI |
| `handlers/maintenance_checklists.py` | 86 | used by 3 admin maintenance jobs | optional checklist |
| `handlers/telegram_rate_limit.py` | 121 | used by heal/convert + progress | 429 helper |

Files NOT re-audited here (out of this tranche / "already audited" per task):
`config.py`, `db_manager.py` (read only for `execute_query`/pool contract, §3),
`db_pool.py` (same), `state_manager.py`, `utils.py`, `gunicorn_config.py`,
`miniapp.py` (miniapp-review), `webhook_bot.py` (webhook-review), `group_cleanup.py`.
Their import-time network posture was checked only where a maintenance file imports them.

---

## 2. Findings (prioritized)

Severity is ranked by operational blast radius, not by how "loud" the code is.
Each finding cites exact code. Proven = deterministic from the code as written;
Design = intentional-but-risky; Note = informational/hardening.

### 🔴 P1 — `pg_backup.py` emits COPY data rows in tuple form (restore is broken)

> **Status: writer FIXED (§4.1). Existing `docs/backup.sql` untouched and still unusable.**
**Proven (serialization defect). Class: correctness / data-loss-on-restore.**

`scripts/pg_backup.py:111-112`:
```python
values = "".join("\t(" + ", ".join(_literal(v) for v in row) + ")\n" for row in rows)
out.write(f"COPY {table} ({columns}) FROM stdin;\n{values}\n\\.\n")
```
Each data line is written as a **literal TAB + parenthesized, comma-space-joined**
tuple, e.g. (real ids redacted):
```
COPY video_ratings (id, video_id, user_id, rating) FROM stdin;
	(<n>, <n>, <n>, <n>)
\.
```
This was verified against the real artifact `docs/backup.sql` (e.g. the
`video_ratings` block at `docs/backup.sql:2399-2409`), which matches the writer
byte-for-byte in format. PostgreSQL COPY **text** format separates fields with the
delimiter (TAB) and does **not** accept literal `(…)` wrappers or `", "` field
separators. Consequences, precisely (client-dependent, hence not stated as an
absolute "zero rows"):

- The dump is produced by this script, not hand-concatenated: the repeated
  `COPY <same table>` headings (e.g. `bot_users` 9×, `video_archive` 13×) exactly
  match the `_write_table` "one COPY statement per `BATCH`(=100) rows" loop
  (`pg_backup.py:107-115`) and the header comment "one statement per 100 rows".
- **Multi-column tables (≥3 cols: `video_archive`, `video_comments`,
  `user_favorites`, `user_history`, `video_ratings`, …):** each data line contains a
  single real TAB then `(v1, v2, …)`. The parser reads field 1 = empty, field 2 =
  the literal `(…)` string, then "extra data after last expected column" → that
  COPY command errors.
- **2-column tables (`bot_settings`, `required_channels`):** the line parses as two
  fields with the entire `(k, v)` tuple landing in the **second** column →
  silently **corrupt** data, no error.
- **Whole-file transaction wrapper:** `main()` writes one `BEGIN;` (`:145`) and one
  `COMMIT;` (`:148`) around every table. Under `psql`, once any statement inside a
  transaction errors, subsequent statements are rejected until COMMIT/ROLLBACK, so
  the trailing COMMIT behaves as a ROLLBACK and the transaction loads **nothing**.
  If the operator runs `--data-only` **without** the wrapper, or with a client that
  is not `ON_ERROR_STOP`, per-COPY outcomes differ (some 2-col tables may commit
  corrupt rows while others abort) — so the exact result depends on client/flags.
  **Recommendation: treat the artifact as not restorable as-is until the writer is
  fixed and a fresh dump is validated end-to-end.**
- Backup side is otherwise **read-only-safe by construction**: `set_session(
  readonly=True, autocommit=False, isolation_level="REPEATABLE READ")`
  (`:67`) + `conn.rollback()` (`:149`) + `conn.close()`; it never writes the source
  DB. So the risk is entirely on the **restore** path and on **false backup
  confidence** (headers, per-table row counts, TRUNCATE lines and `\.` terminators
  all look correct while the payload is unusable).

**Minimal fix (applied in this batch, see §4.1):** emit proper tab-delimited
COPY-text rows — drop the `\t(` + `", ".join` + `)` wrapper — i.e.
```python
values = "".join("\t".join(_literal(v) for v in row) + "\n" for row in rows)
out.write(f"COPY {table} ({columns}) FROM stdin;\n{values}\\.\n")
```
`_literal` already produces correct COPY-text scalars (`\N`, `\t`, `\n`, `\r`,
`t`/`f`, ISO datetimes). The applied version also adds quoted identifiers, catalog
intersection, and a newline-sanitized `--` comment.

**Regression cases (added offline in `tests/test_operations_audit.py`, NOT run):**
assert every data line between a `COPY … FROM stdin;` and its `\.` splits on `\t`
into exactly `len(columns)` fields, contains no leading `\t(` wrapper and no `, `
field separator; assert a 2-col table does not receive a `(a, b)` string blob; and a
tiny-parser escape round-trip.

### 🟥 P1 — Missing `commit=True` silently drops both `fix_*` re-fetch writes

> **Status: FIXED (§4.2).**
**Proven (transaction semantics). Class: silent no-persist (the scripts' whole job).**

`fix_database_file_ids.py:108` and `fix_videos_professional.py:109` both call:
```python
db.execute_query(update_sql, (new_file_id, new_thumb_id, video['id']))
```
with **no `commit=True`**. Contract check (read-only inspection of the core, not
edited): `db_manager.execute_query(query, params=None, fetch=None, commit=False)`
(`db_manager.py:396`) commits **only** when `commit=True` (`:408-411`) and has **no
commit and no rollback on the success path** (rollback only under `psycopg2.Error`,
`:412-417`). `db_pool.get_db_connection` documents *"success: commit/rollback is the
caller's responsibility; no auto-commit"* (`db_pool.py:144`). Neither `fix_*` script
opens its own connection or ever calls `conn.commit()` — it relies entirely on
`execute_query`'s per-call commit. Therefore the `file_id`/`thumbnail_file_id`
UPDATE is **not committed at the call site** and is discarded when the pooled
connection is returned — while the scripts log `Updated …` / return a positive
count. Corroboration: the sibling `scripts/heal_archive.py:87` and
`scripts/convert_docs_to_video.py:89` implement the **same** UPDATE correctly with
`commit=True`; `update_metadata.py:86` uses an explicit `conn.commit()`. So the
omission in the two `fix_*` scripts is a defect, not a convention.
Secondary risk: because the pooled connection is returned without rollback, the
stray uncommitted UPDATE can be co-committed by an unrelated later `commit=True`
call on the same pooled connection (write-coupling across requests).

**Minimal fix:** add `commit=True` to both call sites. **Regression cases:** mock
`execute_query` and assert the file_id UPDATE is issued with `commit=True`; assert
the success counter only advances when the write reports success (§ P3 below).

### 🟨 P2 — `stream_utils.py` can sign stream tokens with a hardcoded secret

> **Status: FIXED (§4.4), dormant helper (zero runtime importers).**
**Proven. Class: security / auth-bypass on the streaming endpoint.**

`stream_utils.py:23-30`:
```python
def _get_signing_secret():
    secret = os.environ.get("LINK_SIGNING_SECRET")
    if secret: return secret
    if getattr(config, "BOT_TOKEN", None): return config.BOT_TOKEN
    logger.warning("LINK_SIGNING_SECRET not set, falling back to BOT_TOKEN ...")
    return "default-link-secret"
```
If neither `LINK_SIGNING_SECRET` nor `config.BOT_TOKEN` is configured, tokens are
signed with the publicly-known constant `"default-link-secret"`. `decode_stream_token`
verifies with the same key, so anyone who knows the constant can forge a valid token
for **any** `video_id` → unauthorized stream/download. Only a warning is logged.
Secondary: using `BOT_TOKEN` itself as the HMAC key couples a high-value secret into
an unrelated signing domain (key-reuse smell). Positives already present: constant-
time `hmac.compare_digest`, `hmac.new(..., sha256)`, base64url padding handled.
Note also tokens carry **no expiry/nonce** → replayable indefinitely (hardening).
**Minimal fix:** fail closed (raise) when no secret is configured; never sign with a
literal default; consider a dedicated key + an `exp` claim.

### 🟧 P2 — `migrate_database.py` destroys a source table even if its migration failed

> **Status: FIXED (§4.5): drop phase removed, originals always retained.**
**Proven. Class: data-loss (post-confirmation).**

`migrate_database.py` `main()`: after the interactive confirm, it runs the migrate
loop then unconditionally `drop_old_tables(...)` + `commit()` (`:327-334`). But
`migrate_table` swallows per-table errors: `except Exception as e: … return 0`
(`:236-238`). A table whose `INSERT … SELECT` failed (cast/type/constraint) is
reported as migrated-0 yet **still added to `tables_to_drop`** (`:297-301`) and thus
`DROP TABLE … CASCADE` + committed (`:333-334`). Result: the new table never got the
rows, and the old source table is destroyed. Mitigations present: destructive tool
by design, gated by typed confirm (`:315-319`), and idempotent-ish via `ON CONFLICT
DO NOTHING`. **Minimal fix:** track failed tables and exclude them from the drop
(or abort before the drop phase). (Also: the `if/else` at `:218-229` builds
identical SQL — dead branch; cosmetic.)

### 🟧 P2 — `scratch/check_counts.py` opens a DB connection at import

> **Status: FIXED (§4.7).**
**Proven. Class: import-time network / import-time crash footgun.**

`scratch/check_counts.py` has **no `if __name__ == "__main__"` guard**; the whole
body runs at import: `urlparse(DATABASE_URL)` (raises if `DATABASE_URL` unset,
`:6-7`) and `psycopg2.connect(...)` (`:8-14`). Any import of this module (e.g. a
test collector walking `scratch/`, or accidental import) attempts a live connect and
crashes when env is absent. The query itself is read-only (`GROUP BY content_type`,
`:16`). **Minimal fix:** wrap the body under `__main__`; guard the env var.

### 🟨 P3 — Maintenance counters over-report success when a DB write fails

> **Status: FIXED (§4.3).**
**Proven. Class: reporting correctness (masks failures).**

- `scripts/heal_archive.py:87,95`: `execute_query(update_sql, (…), commit=True)`
  return value is ignored, then `fixed_count += 1` runs unconditionally. Because
  `execute_query` swallows `psycopg2.Error` and returns `False`/`None` (does not
  raise), a failed DB write is counted as healed.
- `scripts/convert_docs_to_video.py:89,98`: `convert_single_video` returns
  `'success'` after `execute_query` regardless of its boolean result → same
  inflation.
Not data-loss (the write path is correct), but an operator relying on the summary
sees phantom successes. **Minimal fix:** gate the counter on the write result.

### 🟨 P3 — Unbounded 30-second retry loop in `fetch_history.py`

> **Status: RETIRED gracefully (§4.6); no network path remains.**
**Proven. Class: availability (legacy one-shot, but real).**

`fetch_history.py:73-99`: `while True:` where every exception path prints,
`time.sleep(30)` and loops again with **no attempt ceiling / backoff cap**, and
`offset` is not advanced on error. A persistent Telegram error (flood/auth/network)
spins forever. Self-described "used one time only"; also opens a **new** psycopg2
connection per row (`:55`) → connection churn; uses a stale schema (`category`
column absent from the current `video_archive`) so its inserts would no-op against
prod today. **Minimal fix:** bounded retries + max-attempts + connect once/reuse; or
archive as legacy.

### 🟨 P3 — `telegram_rate_limit.py`: no upper bound on `retry_after`

> **Status: DEFERRED (rejected by design; see §5). Official retry_after is preserved.**
**Design (documented "بلا سقف"). Class: availability.**
`retry_after_seconds` returns the Telegram-supplied value as-is (`:121`), and
`sleep_after_429` calls `sleeper(seconds)` once. A malicious/odd huge `retry_after`
would `time.sleep()` the maintenance worker (and, for synchronous admin jobs, its
bot thread) essentially indefinitely. Everything else in the module is exemplary
(strict `error_code==429`, bool/non-finite/`<=0` rejected, single sleep, no retry,
no payload logging). **Recommendation:** cap `retry_after` to a sane maximum.

### ⚪ P4 — Import-time Telegram-client construction / `exit` in CLI scripts

> **Status: FIXED for the assigned CLIs (§4.2, §4.5, §4.7); unused `check_file_ids` client removed.**
**Proven side effects; bounded impact.** `check_file_ids.py:24` (`TeleBot`, plus
`sys.exit(1)` at `:22`; the `bot` object is never used), `fetch_history.py:15`
(`TeleBot(BOT_TOKEN)` even when token is `None`), `fix_database_file_ids.py:40`,
`fix_videos_professional.py:41` (+ `admin_id=int(ADMIN_IDS[0])` at `:38`, can raise
at import on non-numeric), `update_thumbnails.py:29` (`int()` over `ADMIN_IDS` at
import), `extract_channel_thumbnails.py:43`. These fire **only when the module is
imported/run directly** (confirmed: none are imported by `webhook_bot`/`miniapp`), so
server boot is unaffected — but accidental import (or a test collector) hits network
/`exit`. `migrate_database.py:22-35` builds `DB_CONFIG` and calls `exit(1)` at
import too. **Minimal fix:** move these under `__main__` / into functions.

### ⚪ P4 — Operator-dangerous-by-design (correct, keep — informational)
- `reset_file_ids.py` bulk `UPDATE … SET file_id=NULL, thumbnail_file_id=NULL`
  for all rows — gated by `--confirm`, safe default prints-only; file_ids are
  re-fetchable via the fixers. Intentional.
- `db_optimizer.py` is a **production mutator**: `CREATE INDEX CONCURRENTLY`
  (correctly under `autocommit=True`, `:49-67`), `CREATE EXTENSION pg_trgm`,
  `ANALYZE`. Intended behavior; `optimization_lock` is a non-atomic global flag
  (minor race only under concurrent invocation). No credential leakage.

### ⚪ P4 — Data-quality / hardening notes (non-blocking)
- `check_file_ids.py` "suspicious" prefixes (`AgAC` image, `BQA` document) → NULL
  is a heuristic; treat as advisory. It writes `invalid_file_ids.txt` but stores
  only id/length/caption (not the raw `file_id`) — good.
- `extract_channel_thumbnails.py:76-80` forwards into the **same** chat
  (`chat_id==from_chat_id`) just to obtain a Message for `video.thumb`, then deletes;
  fallback comment concedes Bot API lacks `get_message`. Fragile but functional.
- `update_thumbnails.py:68` logs the first 20 chars of a `thumbnail_file_id`
  (minor sensitive-in-logs, not a credential).
- `db_audit.py` writes `database_audit_*.json` with row samples (≤50 chars of
  arbitrary columns, full integer ids). Do **not** commit it; DB password is never
  logged/persisted there. `pg_indexes`/catalog queries are valid & read-only.
- `legacy/bot.py`, `legacy/keep_alive.py`: inert reference stubs whose only side
  effect is a module-level `print`. Keep for reference (do not delete for "no import").
- `scripts/pytba_probe.py`, `scripts/__init__.py`, `bot_manager.py`,
  `handlers/maintenance_progress.py`, `handlers/maintenance_checklists.py`,
  `update_metadata.py`: read-only / correctly-gated, no defects found. The progress &
  checklist helpers are conservative (strict success acceptance, permanent fallback,
  type-only logging, env-gated checklist, non-zero unique draft ids).

---

## 3. `pg_backup.py` vs `docs/backup.sql` — restoreability verdict (read-only)
- `TABLE_COLUMNS` in `pg_backup.py:39-57` matches the `COPY <table> (<cols>) FROM
  stdin;` headings observed in `docs/backup.sql` (verified heading text for
  `bot_settings`, `bot_users`, `categories`, `user_favorites`, `user_history`,
  `user_states`, `video_archive`, `video_comment_messages`, `video_comments`,
  `video_ratings`). Explicit column lists guard against silent column drift.
- Row-count headers + per-100-row COPY batching are internally consistent with the
  writer loop, so `backup.sql` is a genuine single snapshot from this tool (not a
  manual concatenation). `\.` terminators are present and correct.
- **Verdict (unchanged by the fix):** the existing on-disk `docs/backup.sql` is
  **not safely restorable as-is** because of the tuple-form COPY payload (§P1). A
  tuple dump cannot be deterministically repaired back to field boundaries (a value
  containing `, ` or parentheses is ambiguous), so the file was **left untouched and
  is not auto-repaired**. It stays **unusable** until a newly generated dump from
  the fixed writer is validated by an actual load into a scratch database. **No
  restore was attempted; no live restore-tested claim is made.** The *generation*
  path is read-only-safe; the *restore* of this artifact is the hazard. Personal
  values in the dump were not reproduced in this report.

---

## 4. Implementation (scoped fixes; code written, nothing executed)

All edits are uncommitted working-tree changes. No script was run, no module was
imported in a way that connects, no DB/Telegram/Render/install/Git action occurred,
and `docs/backup.sql` was not modified. Other sessions' dirty files were preserved.

| # | Finding | Status | Files / ranges (current) |
|---|---|---|---|
| P1 | COPY tuple payload | **Fixed** (writer) / artifact left unusable | `scripts/pg_backup.py:75-212` |
| P1 | Missing `commit=True` in `fix_*` writes | **Fixed** | `fix_database_file_ids.py:112-157`, `fix_videos_professional.py:104-178` |
| P2 | `stream_utils` hardcoded fallback secret | **Fixed** | `stream_utils.py:23-87` |
| P2 | `migrate_database` drops source on failed migration | **Fixed** (drop phase removed) | `migrate_database.py:213-289,330-435` |
| P2 | `scratch/check_counts.py` import-time connect | **Fixed** | `scratch/check_counts.py:1-37` |
| P3 | Maintenance counters over-report success | **Fixed** | `scripts/heal_archive.py:55-115`, `scripts/convert_docs_to_video.py:44-118` |
| P3 | Unbounded `fetch_history` retry loop (`get_updates` cannot read channel history) | **Retired gracefully** | `fetch_history.py:1-44` |
| P3 | `retry_after` "no upper bound" | **Deliberately deferred (rejected)** | `handlers/telegram_rate_limit.py` unchanged |
| P4 | Import-time `TeleBot`/`exit` in CLIs | **Fixed** | `fix_database_file_ids.py:27-56,179-204`; `fix_videos_professional.py:25-52,193-218`; `update_thumbnails.py:27-55,165-207`; `extract_channel_thumbnails.py:30-48,146-171`; `check_file_ids.py:6-24`; `migrate_database.py:29-30,134-157` |
| — | Regressions | **Added, NOT RUN** | `tests/test_operations_audit.py` (new) |

### 4.1 `scripts/pg_backup.py` — real COPY text writer (P1)
- `_write_table` now emits `"\t".join(_literal(v) ...)` + `\n` per row, i.e. real
  COPY text: no `\t(` wrapper, no `", "` separators, and `\.` on the line directly
  after the last row (the old `f"...{values}\n\\."` produced an extra blank line).
  `_row_text` is a separate, unit-testable row formatter.
- `_literal` still produces `\N`, `\t`, `\n`, `\r`, `\\`, `t`/`f` and ISO datetimes;
  Unicode passes through as UTF-8 (file opened with `encoding="utf-8"`, `newline=""`).
- `data_only` still suppresses `TRUNCATE` only; `BEGIN;`/`COMMIT;`, batching
  (`BATCH` per COPY block) and `set_session(readonly=True, autocommit=False,
  isolation_level="REPEATABLE READ")` are unchanged.
- Catalog values are not treated as a whitelist: `_quote_identifier` doubles embedded
  `"` and rejects empty/NUL names; used for `SELECT`/`COUNT`/`TRUNCATE`/`COPY`
  identifiers. The `--` table comment is newline-sanitized (`_comment_text`) so a
  hostile catalog name cannot break out of the comment. No new dependency.
- `_columns` intersects `TABLE_COLUMNS` with the live catalog and skips
  missing tables/columns with a `SKIPPED` comment instead of emitting a COPY that
  would fail to restore.
- `dump_database(cur, out, data_only)` is now a testable function; `main` only opens
  the connection/segment/file.

### 4.2 `fix_database_file_ids.py` / `fix_videos_professional.py` (P1/P4)
- The `UPDATE` now carries explicit `commit=True` **and** `RETURNING id` with
  `fetch="all"`; `total_updated` advances only when a matching row is returned.
  `execute_query` returns `[]`/`False`/`None` on DB failure, so a failed or
  no-match write counts as `failed`, never as updated. No extra dependency; the
  existing `db_manager.execute_query` contract is used.
- Temporary Telegram messages (forwarded; and copied/forwarded in the professional
  script) are deleted in `finally`, so a DB failure does not leave them in the
  admin chat. Nothing is re-forwarded/re-copied when the DB outcome is uncertain.
- Import is side-effect-free: env validation, `int(ADMIN_IDS[0])` and `TeleBot(...)`
  moved into `_require_telegram_config()` called by `main()` / lazily by the worker.
  The worker accepts optional injected `telegram_bot`/`admin_id` for tests, and the
  CLI still validates before doing DB work (`sys.exit(1)` on missing config).

### 4.3 `scripts/heal_archive.py` / `scripts/convert_docs_to_video.py` (P3)
- Heal counts `fixed_count` only when `execute_query(...) is True`; `False`/`None`
  increments `failed_count` and logs "not confirmed" (no phantom success).
- Convert returns `'error'` (not `'success'`) when the update is not confirmed, so
  `run_convert_all_docs` reports it under `❌ فشل`. No retry/resend on an uncertain
  DB outcome.
- The forwarded/uploaded temp message is deleted in `finally` in both flows.
- Generic exception logs now record `type(e).__name__` where a payload could leak
  identifiers; official 429 sleeps (`sleep_after_429`) and the legacy `flood` 35s
  fallback are untouched, including their source-contract lines asserted by
  `tests/test_telegram_phase5.py` / `test_telegram_phase8.py`.

### 4.4 `stream_utils.py` (P2)
- The literal `"default-link-secret"` is removed. Order `LINK_SIGNING_SECRET` →
  `config.BOT_TOKEN` (a configured secret) is preserved; with neither configured,
  `encode_stream_token` raises `StreamTokenConfigError` (clear message) and
  `decode_stream_token` returns `None` **before** any signature comparison (fail
  closed), leaving normal invalid-token `ValueError`s unchanged. Token payload/expiry
  format was not changed. The module still has **zero runtime importers**, so this
  change does not alter a live auth path; no live-bypass call was added.

### 4.5 `migrate_database.py` (P2)
- The DROP phase is gone: no `DROP TABLE ... CASCADE`, no
  `DROP SEQUENCE ... CASCADE`, and no `drop_old_tables`/`cleanup_sequences`
  execution path at all. Source tables/sequences are retained **always**, including
  after a typed `yes` and a "successful" copy.
- `migrate_table` returns an explicit result (`copied`/`skipped`/`failed`,
  `copied`, `source_count`, `needs_review`) instead of swallowing errors as `0`.
  No mapped columns ⇒ `skipped`; exception ⇒ `failed` with the exception type only.
- Any failed/skipped table ⇒ `conn.rollback()` of all copied rows and exit code `1`;
  `conn.close()` is in `finally`; the general exception path also rolls back. No
  partial copy is left behind.
- On success it commits, prints per-table copied/source counts, explicitly states
  that data equivalence is **not** verified (ON CONFLICT can mask conflicting rows)
  and emits a **reviewed manual cleanup plan** (suggested `DROP ...` statements
  printed, never executed). The deceptive `ORDER BY`/dead `if/else` branch and
  unconditional drops are removed; table/column identifiers are quoted
  (`_quote_identifier`) because catalog values are not a whitelist.
- Import no longer calls `exit(1)`: `DATABASE_URL` parsing moved to `_db_config()`
  and `DB_CONFIG` starts as `None`. `main(connection=None, ask=None, out=print)` is
  injectable for offline tests; the CLI is unchanged (`python migrate_database.py`).

### 4.6 `fetch_history.py` (P3, retired)
- Actual API read: the script used `bot.get_updates(offset=...)`, which returns the
  bot's own pending updates (not channel history) and is inactive once a webhook is
  set; it also inserted `video_archive.category`, a column absent from the current
  schema, with the error swallowed. This workflow is obsolete/unsupported, so the
  module now prints clear migration guidance and returns `2` **before any network or
  DB call** instead of retrying forever. import is side-effect free (no `TeleBot`,
  no connect). Supported replacements are named in the module and here (§4.7).

### 4.7 `check_file_ids.py`, `update_thumbnails.py`, `extract_channel_thumbnails.py`, `scratch/check_counts.py` (P2/P4)
- `check_file_ids.py`: removed the unused `TeleBot` client/import and the
  import-time `BOT_TOKEN` `sys.exit`; the DB check/clean path is unchanged.
- `update_thumbnails.py`: lazy `_require_runtime()`/`_admin_ids()` (numeric parsing
  safe), injected bot/admin for the worker functions, `main()` validates then exits
  with `1`; no import-time client.
- `extract_channel_thumbnails.py`: same lazy pattern; `client` injected into
  `extract_thumbnails_from_channel`; generic error logs use the exception type.
- `scratch/check_counts.py`: body moved under `main()` + `__main__` guard, missing
  `DATABASE_URL` returns `1` with a clear message, connection closed in `finally`;
  importing it no longer reads env or connects.

### 4.8 Regressions added (NOT executed)
`tests/test_operations_audit.py` (offline; real functions + fake cursors/transport,
`support.OfflineTestCase`): COPY format fields/quantities/no-tuple/terminator,
escape+NULL round-trip through a tiny parser, special/injection identifiers, empty
table, missing columns, data-only and read-only-snapshot contract; `fix_*`
`commit=True` + `RETURNING id` + confirmed-row counting + temp-message cleanup + no
resend; heal/convert truthful counters and cleanup; migration failed/skipped/cancel
paths retain originals with no DROP execution, success still emits reviewed manual
cleanup; missing-secret fail-closed and configured-secret round-trip; import safety
for every touched CLI and `scratch/check_counts.py`.

---

## 5. Deferred / not-run / honest limits
- **NOT RUN** (deferred to the lead, one full pass after all final edits):
  `python -m unittest discover -s tests` and `git diff --check`. This tranche ran
  **no** test, syntax check, compile, or gate; claims above are code-level only.
- **No live verification at all**: no PostgreSQL connect, no `pg_restore`/`psql`
  load, no Telegram call, no Render deploy. The fixed backup writer is **not proven
  restorable** until a fresh dump is loaded into a scratch DB by the operator.
- `docs/backup.sql` is deliberately untouched and remains unusable (§3); it was not
  auto-repaired and no equivalence with any DB was inferred.
- `reset_file_ids.py` was left byte-for-byte unchanged to preserve its confirmed
  destructive behavior (still reports success without checking the write result —
  a known, unrepaired reporting nuance, not part of this batch).
- `db_optimizer.py`, `history_cleaner.py`, `db_audit.py`, `bot_manager.py`,
  `scripts/pytba_probe.py`, `legacy/*`, `handlers/maintenance_progress.py`,
  `handlers/maintenance_checklists.py`, `update_metadata.py`: unchanged; no defect
  was fixed there in this batch.
- `handlers/telegram_rate_limit.py` was **not** capped. Rationale: the Telegram
  `retry_after` is the server's explicit request; capping it below that value would
  cause an immediate retry/flood, and adding a repeated retry loop is explicitly out
  of contract. The helper's single official sleep and no-retry behavior are kept.
- Concurrency ownership: only the operations-scope files above (plus this report and
  the new test module) were written. Dirty files owned by other sessions
  (`db_manager.py`, `handlers/*`, `webhook_bot.py`, `miniapp.py`, other
  `tests/*`, other `docs/audit/*`) were not reverted or overwritten.

---

## 6. Audit-time verification limits (original audit, still true)
- **Static only.** No script executed, no import performed (import would itself
  trigger the P2 import-time connect and P4 TeleBot/`exit` side effects), no live
  DB/Telegram/Render, no `pg_restore`/`psql`. Claims marked "Proven" are
  deterministic from the code + the `docs/backup.sql` artifact; they are **not**
  runtime-reproduced here.
- **Core files read narrowly.** `db_manager.execute_query` and
  `db_pool.get_db_connection` were inspected only for the commit/session contract
  used by §P1/§P3; they are audited elsewhere.
- **`INTERVAL %s` retraction.** An earlier concern that `history_cleaner`'s
  `INTERVAL %s` with a bound parameter silently no-ops is **withdrawn**: with the
  DB driver's client-side `%s` literal quoting, `INTERVAL %s` renders a valid
  `INTERVAL '<n> days'`. Not reported as a bug; not runtime-reproduced.
- **Deferred final gate** (run once by the lead after ALL code changes, not now):
  `python -m unittest discover -s tests` and `git diff --check`.
- **Dirty tree preserved.** Working tree carries concurrent edits by others
  (`db_manager.py`, `group_cleanup.py`, several `handlers/*`, `update_metadata.py`,
  `webhook_bot.py`, `miniapp.py`, `state_manager.py`, and untracked `docs/audit/*`,
  `tests/test_db_audit_regressions.py`, etc.). Only this file
  (`docs/audit/operations-review.md`) was written; nothing was reverted.