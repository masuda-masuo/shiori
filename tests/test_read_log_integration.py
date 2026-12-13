"""Real PostgreSQL acceptance checks for ``read_log`` (shiori#475, slice B).

These run only where ``SHIORI_TEST_DATABASE_URL`` points at a PostgreSQL test
server (CI); the unit sandbox has no server, so this module is collected but
not executed there.  Each run gets a disposable schema, like
``tests/test_search_log_snapshot_integration.py``.
"""
from __future__ import annotations

import os
import uuid
from pathlib import Path
from urllib.parse import quote

import psycopg
import pytest
from psycopg import sql
from psycopg.types.json import Jsonb

from shiori.config import Settings
from shiori.read_log import log_reads
from shiori.schema import forget_repo, migrate_light, truncate_all_repos
from shiori.search import prune_search_log

_QUERY_FILE = (
    Path(__file__).resolve().parents[1] / "docs" / "queries" / "read_after_search.sql"
)
# Dedicated test-only lock key; the search snapshot module uses (472, 1).
_EXTENSION_BOOTSTRAP_LOCK = (473, 1)

READ_LOG_COLUMNS = {
    "id",
    "created_at",
    "tool",
    "repo",
    "issue_no",
    "path",
    "protocol_version",
    "client_name",
    "client_version",
    "session_key",
}


def _dsn() -> str:
    return os.environ.get(
        "SHIORI_TEST_DATABASE_URL",
        "postgresql://shiori_test:shiori_test@127.0.0.1:55432/shiori_test",
    )


def _bootstrap_extensions(dsn: str) -> None:
    """Install test prerequisites in public once, outside disposable schemas."""
    with psycopg.connect(dsn) as admin:
        admin.execute("SELECT pg_advisory_xact_lock(%s, %s)", _EXTENSION_BOOTSTRAP_LOCK)
        for extension in ("vector", "pgroonga"):
            admin.execute(
                sql.SQL("CREATE EXTENSION IF NOT EXISTS {} WITH SCHEMA public").format(
                    sql.Identifier(extension)
                )
            )


def _new_schema(dsn: str, prefix: str) -> str:
    schema_name = prefix + uuid.uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema_name)))
    return schema_name


def _drop_schema(dsn: str, schema_name: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(
            sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(
                sql.Identifier(schema_name)
            )
        )


@pytest.fixture(scope="module")
def migrated():
    dsn = _dsn()
    _bootstrap_extensions(dsn)
    schema_name = _new_schema(dsn, "shiori_475b_")
    options = f"-c search_path={schema_name},public"
    try:
        with psycopg.connect(dsn, options=options) as conn:
            migrate_light(conn, Settings())
        yield dsn, options
    finally:
        _drop_schema(dsn, schema_name)


@pytest.fixture
def db(migrated):
    dsn, options = migrated
    with psycopg.connect(dsn, options=options) as conn:
        conn.execute("TRUNCATE search_log, read_log, chunks RESTART IDENTITY CASCADE")
        conn.commit()
        yield conn
        conn.rollback()


@pytest.fixture
def bare_schema():
    dsn = _dsn()
    _bootstrap_extensions(dsn)
    schema_name = _new_schema(dsn, "shiori_475b_bare_")
    options = f"-c search_path={schema_name},public"
    try:
        yield dsn, options
    finally:
        _drop_schema(dsn, schema_name)


def _settings_for(dsn: str, options: str) -> Settings:
    """Settings whose connection lands in the disposable test schema."""
    settings = Settings()
    separator = "&" if "?" in dsn else "?"
    settings.database_url = f"{dsn}{separator}options={quote(options, safe='')}"
    settings.search_logging_enabled = True
    return settings


# ── migration ───────────────────────────────────────────────────────────────


def test_migrate_light_creates_read_log_on_a_database_that_lacks_it(bare_schema):
    dsn, options = bare_schema
    with psycopg.connect(dsn, options=options) as conn:
        before = conn.execute("SELECT to_regclass('read_log')").fetchone()
        assert before is not None and before[0] is None

        migrate_light(conn, Settings())

        after = conn.execute("SELECT to_regclass('read_log')").fetchone()
        assert after is not None and after[0] is not None
        columns = {
            row[0]
            for row in conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = 'read_log'"
            ).fetchall()
        }
    assert columns == READ_LOG_COLUMNS


# ── writer ──────────────────────────────────────────────────────────────────


def test_writer_inserts_a_row(db, migrated):
    dsn, options = migrated

    log_reads(
        [("shiori_read_file", "owner/repo", None, "docs/a.md")],
        protocol_version="2025-11-25",
        client_name="probe-client",
        client_version="1.2.3",
        session_key="session-1",
        settings=_settings_for(dsn, options),
    )

    row = db.execute(
        "SELECT tool, repo, issue_no, path, protocol_version, client_name, "
        "       client_version, session_key FROM read_log"
    ).fetchone()
    assert row == (
        "shiori_read_file", "owner/repo", None, "docs/a.md",
        "2025-11-25", "probe-client", "1.2.3", "session-1",
    )


# ── forget keeps others, rebuild keeps reads ────────────────────────────────


def _insert_read(
    conn,
    repo: str,
    *,
    tool: str = "shiori_read_issue",
    issue_no: int | None = 42,
    path: str | None = None,
    client: str = "probe-client",
    session_key: str | None = None,
    minutes_ago: int = 5,
) -> None:
    conn.execute(
        """INSERT INTO read_log
             (tool, repo, issue_no, path, created_at, client_name, session_key)
           VALUES (%s, %s, %s, %s,
                   NOW() - (%s * INTERVAL '1 minute'), %s, %s)""",
        (tool, repo, issue_no, path, minutes_ago, client, session_key),
    )


def test_forget_repo_removes_only_that_repos_read_rows(db):
    _insert_read(db, "gone/repo", issue_no=1)
    _insert_read(db, "gone/repo", issue_no=None, tool="shiori_read_file", path="docs/a.md")
    _insert_read(db, "keep/repo", issue_no=3)
    db.commit()

    deleted = forget_repo(db, "gone/repo")
    db.commit()

    remaining = [row[0] for row in db.execute("SELECT repo FROM read_log").fetchall()]
    assert remaining == ["keep/repo"]
    assert deleted["read_log"] == 2


def test_rebuild_truncate_keeps_read_log(db):
    db.execute(
        "INSERT INTO chunks (chunk_key, chunk_index, source_type, repo, path, content) "
        "VALUES ('k', 0, 'doc', 'owner/repo', 'docs/a.md', 'body')"
    )
    _insert_read(db, "owner/repo")
    db.commit()

    truncate_all_repos(db)
    db.commit()

    assert db.execute("SELECT count(*) FROM chunks").fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM read_log").fetchone()[0] == 1



def test_retention_prunes_old_read_rows_and_keeps_recent_ones(db):
    _insert_read(db, "owner/repo", issue_no=1, minutes_ago=31 * 24 * 60)
    _insert_read(db, "owner/repo", issue_no=2, minutes_ago=29 * 24 * 60)
    db.commit()

    prune_search_log(db, retention_days=30)

    remaining = [row[0] for row in db.execute("SELECT issue_no FROM read_log").fetchall()]
    assert remaining == [2]


def test_retention_zero_keeps_every_read_row(db):
    _insert_read(db, "owner/repo", issue_no=1, minutes_ago=365 * 24 * 60)
    db.commit()

    assert prune_search_log(db, retention_days=0) == 0

    assert db.execute("SELECT count(*) FROM read_log").fetchone()[0] == 1

# ── the documented query ────────────────────────────────────────────────────


def _insert_search(
    conn,
    results: list[dict],
    *,
    query: str = "needle",
    client: str = "probe-client",
    session_key: str | None = None,
    minutes_ago: int = 10,
) -> int:
    row = conn.execute(
        """INSERT INTO search_log
             (query, search_type, top_k, results, created_at, client_name, session_key)
           VALUES (%s, 'keyword', 10, %s,
                   NOW() - (%s * INTERVAL '1 minute'), %s, %s)
           RETURNING id""",
        (query, Jsonb(results), minutes_ago, client, session_key),
    ).fetchone()
    assert row is not None
    return row[0]


def _run_documented_query(conn):
    return conn.execute(_QUERY_FILE.read_text(encoding="utf-8")).fetchall()


def test_documented_query_returns_the_expected_match(db):
    search_id = _insert_search(
        db,
        [
            {"id": 1, "repo": "owner/repo", "issue_no": 42},
            {"id": 2, "repo": "owner/repo", "path": "docs/a.md"},
        ],
        session_key="session-1",
        minutes_ago=10,
    )
    _insert_read(
        db, "owner/repo", tool="shiori_read_issue", issue_no=42,
        session_key="session-1", minutes_ago=5,
    )
    db.commit()

    rows = _run_documented_query(db)

    assert len(rows) == 1
    (
        sid, _search_time, client_name, query, _read_time,
        tool, repo, issue_no, path, rank,
    ) = rows[0]
    assert sid == search_id
    assert client_name == "probe-client"
    assert query == "needle"
    assert tool == "shiori_read_issue"
    assert repo == "owner/repo"
    assert issue_no == 42
    assert path is None
    assert rank == 1


def test_documented_query_matches_a_path_read(db):
    _insert_search(
        db,
        [
            {"id": 1, "repo": "owner/repo", "issue_no": 42},
            {"id": 2, "repo": "owner/repo", "path": "docs/a.md"},
        ],
        minutes_ago=10,
    )
    _insert_read(
        db, "owner/repo", tool="shiori_read_file", issue_no=None,
        path="docs/a.md", minutes_ago=5,
    )
    db.commit()

    rows = _run_documented_query(db)

    assert len(rows) == 1
    assert rows[0][5] == "shiori_read_file"
    assert rows[0][7] is None
    assert rows[0][8] == "docs/a.md"
    assert rows[0][9] == 2  # second result element


def test_documented_query_excludes_a_read_outside_the_window(db):
    _insert_search(
        db, [{"id": 1, "repo": "owner/repo", "issue_no": 42}], minutes_ago=60
    )
    # 55 minutes after the search: past the documented 30-minute window.
    _insert_read(db, "owner/repo", issue_no=42, minutes_ago=5)
    db.commit()

    assert _run_documented_query(db) == []


def test_documented_query_excludes_a_different_client(db):
    _insert_search(
        db, [{"id": 1, "repo": "owner/repo", "issue_no": 42}], client="probe-client"
    )
    _insert_read(db, "owner/repo", issue_no=42, client="other-client")
    db.commit()

    assert _run_documented_query(db) == []


def test_documented_query_excludes_mismatched_non_null_session_keys(db):
    _insert_search(
        db,
        [{"id": 1, "repo": "owner/repo", "issue_no": 42}],
        session_key="search-session",
    )
    _insert_read(db, "owner/repo", issue_no=42, session_key="read-session")
    db.commit()

    assert _run_documented_query(db) == []
