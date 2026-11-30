"""Create a plain-SQL backup of the production database.

Equivalent intent to ``pg_dump -F p`` (schema columns + COPY data, UTF-8), written with
psycopg2 because this machine has no ``pg_dump`` binary. The dump is read-only against
the source database and streams rows straight to disk in ``pg_dump``-like format:

    -- table summary header
    BEGIN;
    TRUNCATE TABLE <table> RESTART IDENTITY;            -- a restore target, see README
    COPY <table> (<columns>) FROM stdin;
    <field><TAB><field><TAB>...                        -- real COPY text, one row/line
    \\.
    ...
    COMMIT;

Data rows are PostgreSQL COPY **text** format: TAB-separated fields, ``\\N`` for NULL,
and backslash escapes for backslash/tab/newline/CR (Unicode passes through as UTF-8).
Table and column identifiers are quoted (only names present in the catalog are dumped).

Usage:
    python scripts/pg_backup.py <output.sql>
    python scripts/pg_backup.py <output.sql> --data-only   # no TRUNCATE lines

The file contains every file_id and user row of the archive: never commit it.
"""

import sys
from datetime import datetime, timezone

import psycopg2

import config

SKIP_TABLES = {"playing_with_neon"}
BATCH = 100

# Explicit column lists so a schema change never silently shifts COPY data.
# Old Title column is intentionally not dumped because the bot never uses it.
TABLE_COLUMNS = {
    "bot_settings": "setting_key, setting_value",
    "bot_users": "user_id, username, first_name, join_date",
    "categories": "id, name, parent_id, full_path",
    "required_channels": "channel_id, channel_name",
    "user_favorites": "id, user_id, video_id, date_added",
    "user_history": "id, user_id, video_id, last_watched",
    "user_states": "user_id, state, context, last_update",
    "video_archive": (
        "id, message_id, caption, chat_id, file_name, file_id, category_id, metadata, "
        "view_count, grouping_key, upload_date, thumbnail_file_id, content_type, display_title"
    ),
    "video_comment_messages": "id, comment_id, author_role, author_id, body, origin, created_at",
    "video_comments": (
        "id, video_id, user_id, username, comment_text, admin_reply, is_read, replied_at, "
        "created_at, thread_updated_at, member_read_at, admin_read_at"
    ),
    "video_ratings": "id, video_id, user_id, rating",
}


def _connect():
    if not config.DB_CONFIG:
        raise SystemExit("DATABASE_URL is not set")
    conn = psycopg2.connect(
        connect_timeout=30,
        keepalives=1,
        keepalives_idle=30,
        keepalives_interval=10,
        keepalives_count=5,
        **config.DB_CONFIG,
    )
    conn.set_session(readonly=True, autocommit=False, isolation_level="REPEATABLE READ")
    return conn


def _quote_identifier(name):
    """Quote one catalog identifier exactly like ``psycopg2.sql.Identifier``.

    Names come from the catalog (``information_schema``), not from a whitelist, so they
    are quoted with embedded double quotes doubled. Empty names and NUL bytes are
    rejected instead of being emitted as unsafe SQL.
    """
    text = str(name)
    if not text:
        raise ValueError("empty identifier")
    if "\x00" in text:
        raise ValueError("NUL in identifier")
    return '"' + text.replace('"', '""') + '"'


def _column_names(cur, table):
    """Ordered column names that actually exist on ``table`` (``None`` when absent).

    ``None`` makes the caller skip the table instead of emitting a COPY header that
    cannot restore. The lookup is parameterized; only the table name is a catalog value.
    """
    cur.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = %s "
        "ORDER BY ordinal_position",
        (table,),
    )
    rows = cur.fetchall() or []
    names = []
    for row in rows:
        name = row.get("column_name") if isinstance(row, dict) else row[0]
        if name:
            names.append(name)
    return names or None


def _columns(cur, table):
    """Explicit dump columns, intersected with the catalog so a missing column or a
    renamed/absent table never produces an invalid COPY header."""
    existing = _column_names(cur, table)
    if existing is None:
        return None
    if table in TABLE_COLUMNS:
        wanted = [part.strip() for part in TABLE_COLUMNS[table].split(",") if part.strip()]
        return [name for name in wanted if name in existing]
    return existing


def _literal(value):
    """COPY text-format value: NULL, escaped tabs/newlines/backslashes."""
    if value is None:
        return "\\N"
    if isinstance(value, datetime):
        return value.isoformat(sep=" ", timespec="microseconds")
    if isinstance(value, bool):
        return "t" if value else "f"
    text = str(value).replace("\\", "\\\\").replace("\t", "\\t")
    return text.replace("\n", "\\n").replace("\r", "\\r")


def _row_text(row):
    """One COPY text-format data line (no line terminator): fields joined by TAB."""
    return "\t".join(_literal(v) for v in row)


def _comment_text(name):
    """One-line label for ``--`` comments (a catalog name may contain newlines)."""
    return str(name).replace("\r", " ").replace("\n", " ")


def _write_table(cur, out, table, data_only):
    columns = _columns(cur, table)
    name = _quote_identifier(table)
    label = _comment_text(table)
    if not columns:
        out.write(f"\n-- {label}: SKIPPED (table or its dump columns are missing)\n")
        print(f"{label}: skipped (missing table/columns)", flush=True)
        return 0

    select_list = ", ".join(_quote_identifier(column) for column in columns)
    cur.execute(f"SELECT count(*) FROM {name}")  # noqa: S608 - quoted identifier
    total = cur.fetchone()[0]
    out.write(f"\n-- {label}: {total} rows (one statement per {BATCH} rows)\n")
    if not data_only:
        out.write(f"TRUNCATE TABLE {name} RESTART IDENTITY;\n")
    if total == 0:
        print(f"{label}: 0 rows", flush=True)
        return 0

    # Columns are selected individually (quoted) so every value is a plain COPY-text
    # scalar; no `ORDER BY 1` (it fails on json/bytea and is not needed for a data load).
    cur.execute(f"SELECT {select_list} FROM {name}")  # noqa: S608 - quoted identifier
    written = 0
    while True:
        rows = cur.fetchmany(BATCH)
        if not rows:
            break
        header = f"COPY {name} ({select_list}) FROM stdin;\n"
        values = "".join(_row_text(row) + "\n" for row in rows)
        out.write(f"{header}{values}\\.\n")
        out.flush()
        written += len(rows)
    print(f"{label}: {written} rows", flush=True)
    return written


def _catalog_tables(cur):
    """Base-table names in the current schema (one REPEATABLE READ snapshot)."""
    cur.execute(
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_schema = current_schema() AND table_type = 'BASE TABLE' "
        "ORDER BY table_name"
    )
    return [row[0] for row in cur.fetchall() if row[0] not in SKIP_TABLES]


def dump_database(cur, out, data_only=False):
    """Write the whole snapshot to ``out`` from one REPEATABLE READ, read-only session.

    Data lines are COPY text: TAB-separated fields, ``\\N`` for NULL, escapes handled by
    ``_literal``; ``\\.`` follows the last row of every block with no extra blank line.
    """
    cur.execute("SELECT version(), current_database(), now()")
    server, database, started = cur.fetchone()
    out.write("-- video-bot-r database backup\n")
    out.write(f"-- created:  {datetime.now(timezone.utc).isoformat()}\n")
    out.write(f"-- snapshot: {started.isoformat()} (single REPEATABLE READ, read-only)\n")
    out.write(f"-- database: {database}\n")
    out.write(f"-- server:   {server}\n")
    out.write("-- tool:     scripts/pg_backup.py (psycopg2)\n")
    out.write("-- format:   COPY text (TAB-delimited, \\N for NULL, one block per batch)\n")
    out.write("-- RESTORE WARNING: TRUNCATE lines are a restore target; the file\n")
    out.write("-- replaces the tables it contains. Take a fresh backup before restoring.\n\n")
    out.write("BEGIN;\n")
    for table in _catalog_tables(cur):
        _write_table(cur, out, table, data_only)
    out.write("\nCOMMIT;\n")


def main(argv):
    if len(argv) < 2:
        raise SystemExit("usage: python scripts/pg_backup.py <output.sql> [--data-only]")
    out_path = argv[1]
    data_only = "--data-only" in argv

    conn = _connect()
    try:
        with conn.cursor() as cur:
            with open(out_path, "w", encoding="utf-8", newline="") as out:
                dump_database(cur, out, data_only=data_only)
        conn.rollback()
    finally:
        conn.close()


if __name__ == "__main__":
    main(sys.argv)
