"""Unit tests for ``read_log`` and the six item-read hooks (shiori#475, slice B).

The tools are driven through a real in-memory ``mcp.Client`` against the live
server object, with the GitHub/git layer underneath stubbed exactly like the
existing read/PR tests.  ``read_log.log_reads`` is replaced with a recorder so
the row shape and the four client fields (slice A's ``_session_log_context``)
can be asserted without a database.  The writer's own gating and failure
handling are tested against a fake connection.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, cast

import pytest
from mcp import Client
from mcp.types import Implementation
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

import shiori.mcp_server  # noqa: F401 -- side effect: registers every @mcp.tool
from shiori import read_log as read_log_module
from shiori import schema
from shiori.config import Settings
from shiori.tools import pr as tools_pr
from shiori.tools import read as tools_read
from shiori.tools.registry import mcp

SIX_READ_TOOLS = (
    "shiori_read_file",
    "shiori_read_issue",
    "shiori_read_pr_file",
    "shiori_pr_changes",
    "shiori_pr_diff",
    "shiori_pr_review_comments",
)
HANDSHAKE_MODE = "legacy"
ENVELOPE_MODE = "2026-07-28"
ENVELOPE_PROTOCOL_VERSION = "2026-07-28"


# ── helpers ─────────────────────────────────────────────────────────────────


class _ReadRecorder:
    """Stand-in for ``read_log.log_reads`` that records each call."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(
        self,
        records,
        *,
        protocol_version=None,
        client_name=None,
        client_version=None,
        session_key=None,
    ) -> None:
        self.calls.append({
            "records": list(records),
            "protocol_version": protocol_version,
            "client_name": client_name,
            "client_version": client_version,
            "session_key": session_key,
        })


@pytest.fixture
def reads(monkeypatch):
    """Record writes to the read log instead of opening a database."""
    recorder = _ReadRecorder()
    # ``tools.common._record_reads`` looks the writer up on the module, so
    # patching the module attribute intercepts every one of the six tools.
    monkeypatch.setattr(read_log_module, "log_reads", recorder)
    return recorder


def _only_call(reads: _ReadRecorder) -> dict:
    assert len(reads.calls) == 1, reads.calls
    return reads.calls[0]


def _call(
    name: str,
    arguments: dict,
    *,
    mode: str = HANDSHAKE_MODE,
    client_info: Implementation | None = None,
):
    async def run():
        kwargs: dict = {"mode": mode}
        if client_info is not None:
            kwargs["client_info"] = client_info
        async with Client(mcp, **kwargs) as client:
            return await client.call_tool(name, arguments)

    return asyncio.run(run())


def _payload(result) -> Any:
    assert result.is_error is False, result
    structured = getattr(result, "structured_content", None)
    if structured is not None:
        # A union return type (read_issue) is wrapped under "result"; a plain
        # dict return (the other five tools) is delivered as-is.
        if isinstance(structured, dict) and set(structured) == {"result"}:
            return structured["result"]
        return structured
    return json.loads(result.content[0].text)


@pytest.fixture
def stubbed(monkeypatch, tmp_path):
    """Stub the clone/GitHub layers under the six tools (mirrors existing tests)."""
    (tmp_path / ".git").mkdir()
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text("line one\nline two\n", encoding="utf-8")

    monkeypatch.setattr(tools_read, "_resolve_repo", lambda repo=None: "owner/repo")
    monkeypatch.setattr(tools_pr, "_resolve_repo", lambda repo=None: "owner/repo")
    monkeypatch.setattr(
        tools_read,
        "_ensure_phase1",
        lambda target: SimpleNamespace(status="ok", error=None),
    )
    monkeypatch.setattr(tools_read.settings, "repo_dir", lambda repo: str(tmp_path))
    monkeypatch.setattr(tools_pr.settings, "repo_dir", lambda repo: str(tmp_path))

    def fake_read_issue_single(target, number, exclude_noise_bots):
        if number == 99:
            raise ValueError("#99 not found on GitHub")
        return {
            "repo": target,
            "number": number,
            "kind": "issue",
            "title": "Title",
            "state": "open",
            "url": "https://example.invalid/42",
            "labels": [],
            "items": [],
        }

    monkeypatch.setattr(tools_read, "_read_issue_single", fake_read_issue_single)

    # read_file / read_pr_file: real files, faked git.
    monkeypatch.setattr(tools_read, "build_token_provider", lambda settings: None)
    monkeypatch.setattr(
        tools_read, "_git_fetch_ref", lambda ref, cwd=None, provider=None: "refs/tmp"
    )
    monkeypatch.setattr(tools_read, "_git_delete_ref", lambda ref, cwd=None: None)
    monkeypatch.setattr(
        tools_read, "_git", lambda args, cwd=None: "line one\nline two"
    )

    # pr_changes / pr_diff / pr_review_comments.
    monkeypatch.setattr(tools_pr, "build_token_provider", lambda settings: None)
    monkeypatch.setattr(
        tools_pr, "_git_fetch_ref", lambda ref, cwd=None, provider=None: "ref"
    )
    monkeypatch.setattr(tools_pr, "_git_delete_ref", lambda ref, cwd=None: None)

    def fake_pr_git(args, cwd=None):
        if args[0] == "rev-parse":
            return "sha"
        if args[0] == "diff" and "--name-status" in args:
            return "M\tdocs/a.md"
        if args[0] == "diff" and "--numstat" in args:
            return "1\t0\tdocs/a.md"
        return ""

    monkeypatch.setattr(tools_pr, "_git", fake_pr_git)
    monkeypatch.setattr(
        tools_pr, "_compute_pr_diff", lambda *args, **kwargs: ("diff text", "stat text")
    )

    @contextmanager
    def fake_github_client():
        yield object()

    monkeypatch.setattr(tools_pr, "_github_client", fake_github_client)
    monkeypatch.setattr(tools_pr, "_api_pages", lambda *args, **kwargs: [])

    return tmp_path


# ── criterion 3: one exact row per successfully read item ───────────────────


def test_read_file_logs_repo_and_path(stubbed, reads):
    result = _call(
        "shiori_read_file",
        {"path": "docs/a.md"},
        client_info=Implementation(name="probe-client", version="1.2.3"),
    )
    data = _payload(result)
    assert data["repo"] == "owner/repo"
    assert data["path"] == "docs/a.md"
    assert "line one" in data["content"]

    call = _only_call(reads)
    assert call["records"] == [
        ("shiori_read_file", "owner/repo", None, "docs/a.md")
    ]
    assert call["client_name"] == "probe-client"
    assert call["client_version"] == "1.2.3"
    assert call["protocol_version"]
    assert call["session_key"], "handshake-era read should mint a session key"


def test_read_issue_single_logs_repo_and_issue_no(stubbed, reads):
    result = _call(
        "shiori_read_issue",
        {"number": 42},
        client_info=Implementation(name="probe-client", version="1.2.3"),
    )
    data = _payload(result)
    assert data["number"] == 42

    call = _only_call(reads)
    assert call["records"] == [("shiori_read_issue", "owner/repo", 42, None)]
    assert call["client_name"] == "probe-client"


def test_read_issue_batch_logs_only_ok_numbers(stubbed, reads):
    result = _call(
        "shiori_read_issue",
        {"numbers": [42, 99]},
        client_info=Implementation(name="probe-client", version="1.2.3"),
    )
    data = _payload(result)
    assert [item["status"] for item in data] == ["ok", "error"]

    call = _only_call(reads)
    assert call["records"] == [("shiori_read_issue", "owner/repo", 42, None)]


def test_read_pr_file_logs_repo_pr_and_path(stubbed, reads):
    result = _call(
        "shiori_read_pr_file",
        {"number": 7, "path": "docs/a.md"},
        client_info=Implementation(name="probe-client", version="1.2.3"),
    )
    data = _payload(result)
    assert data["number"] == 7
    assert data["path"] == "docs/a.md"

    call = _only_call(reads)
    assert call["records"] == [
        ("shiori_read_pr_file", "owner/repo", 7, "docs/a.md")
    ]


def test_pr_changes_logs_repo_and_issue_no(stubbed, reads):
    result = _call(
        "shiori_pr_changes",
        {"number": 7},
        client_info=Implementation(name="probe-client", version="1.2.3"),
    )
    assert _payload(result)["number"] == 7

    call = _only_call(reads)
    assert call["records"] == [("shiori_pr_changes", "owner/repo", 7, None)]


@pytest.mark.parametrize(
    ("arguments", "expected_path"),
    [
        ({"number": 7}, None),
        ({"number": 7, "path": "docs/a.md"}, "docs/a.md"),
    ],
)
def test_pr_diff_logs_path_only_when_given(stubbed, reads, arguments, expected_path):
    result = _call(
        "shiori_pr_diff",
        arguments,
        client_info=Implementation(name="probe-client", version="1.2.3"),
    )
    assert _payload(result)["number"] == 7

    call = _only_call(reads)
    assert call["records"] == [
        ("shiori_pr_diff", "owner/repo", 7, expected_path)
    ]


def test_pr_review_comments_logs_repo_and_issue_no(stubbed, reads):
    result = _call(
        "shiori_pr_review_comments",
        {"number": 7},
        client_info=Implementation(name="probe-client", version="1.2.3"),
    )
    assert _payload(result)["count"] == 0

    call = _only_call(reads)
    assert call["records"] == [
        ("shiori_pr_review_comments", "owner/repo", 7, None)
    ]


# ── criterion 3: client + session key in both protocol eras ─────────────────


def test_envelope_era_read_has_null_session_key(stubbed, reads):
    result = _call(
        "shiori_read_file",
        {"path": "docs/a.md"},
        mode=ENVELOPE_MODE,
        client_info=Implementation(name="claude-code", version="2.1.346"),
    )
    assert result.is_error is False

    call = _only_call(reads)
    assert call["protocol_version"] in MODERN_PROTOCOL_VERSIONS
    assert call["protocol_version"] == ENVELOPE_PROTOCOL_VERSION
    assert call["client_name"] == "claude-code"
    assert call["client_version"] == "2.1.346"
    assert call["session_key"] is None


def test_handshake_era_reads_share_one_session_key(stubbed, reads):
    async def run():
        async with Client(
            mcp,
            mode=HANDSHAKE_MODE,
            client_info=Implementation(name="probe-client", version="1.2.3"),
        ) as client:
            await client.call_tool("shiori_read_file", {"path": "docs/a.md"})
            await client.call_tool("shiori_read_file", {"path": "docs/a.md"})

    asyncio.run(run())

    assert len(reads.calls) == 2
    first = reads.calls[0]["session_key"]
    second = reads.calls[1]["session_key"]
    assert first, "no session_key reached the read log"
    assert first == second
    # Server-minted uuid4 hex, not a request id or a header value.
    assert isinstance(uuid.UUID(first), uuid.UUID)


# ── criterion 6: failures, gating, non-MCP callers ──────────────────────────


def test_tool_that_raises_writes_no_row(stubbed, reads, monkeypatch):
    def boom(target, number, exclude_noise_bots):
        raise ValueError("no such issue")

    monkeypatch.setattr(tools_read, "_read_issue_single", boom)

    result = _call("shiori_read_issue", {"number": 42})

    assert result.is_error is True
    assert reads.calls == []


def test_raising_writer_does_not_change_the_tool_result(stubbed, reads, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("read-log backend down")

    monkeypatch.setattr(read_log_module, "log_reads", boom)

    result = _call("shiori_read_file", {"path": "docs/a.md"})

    data = _payload(result)
    assert data["repo"] == "owner/repo"
    assert "line one" in data["content"]


def test_direct_call_without_ctx_logs_null_client_fields(stubbed, reads):
    result = tools_read.read_file(path="docs/a.md")

    assert result["path"] == "docs/a.md"
    call = _only_call(reads)
    assert call["records"] == [
        ("shiori_read_file", "owner/repo", None, "docs/a.md")
    ]
    assert call["protocol_version"] is None
    assert call["client_name"] is None
    assert call["client_version"] is None
    assert call["session_key"] is None


class _FakeCursor:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.executed: list[tuple[str, tuple | None]] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql_text, params=None) -> None:
        if self.fail:
            raise RuntimeError("insert failed")
        self.executed.append((str(sql_text), params))


class _FakeConn:
    def __init__(self, fail: bool = False) -> None:
        self.cursor_obj = _FakeCursor(fail=fail)
        self.committed = False
        self.rolled_back = False
        self.closed = False

    def cursor(self):
        return self.cursor_obj

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.committed = True
        else:
            self.rolled_back = True
        return False

    def close(self) -> None:
        self.closed = True


def _enabled_settings() -> Settings:
    settings = Settings()
    settings.search_logging_enabled = True
    return settings


def test_writer_inserts_one_row_per_record(monkeypatch):
    conn = _FakeConn()
    monkeypatch.setattr(read_log_module.db, "connect", lambda settings: conn)

    read_log_module.log_reads(
        [
            ("shiori_read_file", "owner/repo", None, "docs/a.md"),
            ("shiori_read_issue", "owner/repo", 7, None),
        ],
        protocol_version="2025-11-25",
        client_name="probe-client",
        client_version="1.2.3",
        session_key="abc123",
        settings=_enabled_settings(),
    )

    assert [sql for sql, _ in conn.cursor_obj.executed] == [
        read_log_module.READ_LOG_INSERT_SQL,
        read_log_module.READ_LOG_INSERT_SQL,
    ]
    assert conn.cursor_obj.executed[0][1] == (
        "shiori_read_file", "owner/repo", None, "docs/a.md",
        "2025-11-25", "probe-client", "1.2.3", "abc123",
    )
    assert conn.cursor_obj.executed[1][1] == (
        "shiori_read_issue", "owner/repo", 7, None,
        "2025-11-25", "probe-client", "1.2.3", "abc123",
    )
    assert conn.committed is True
    assert conn.closed is True


def test_writer_disabled_writes_nothing(monkeypatch):
    connects: list[Settings] = []
    monkeypatch.setattr(
        read_log_module.db, "connect", lambda settings: connects.append(settings)
    )
    settings = Settings()
    settings.search_logging_enabled = False

    read_log_module.log_reads(
        [("shiori_read_file", "owner/repo", None, "docs/a.md")],
        settings=settings,
    )

    assert connects == []


def test_writer_swallows_connect_failure(monkeypatch):
    def no_database(settings):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(read_log_module.db, "connect", no_database)

    # Must not raise into the reading tool.
    read_log_module.log_reads(
        [("shiori_read_file", "owner/repo", None, "docs/a.md")],
        settings=_enabled_settings(),
    )


def test_writer_swallows_insert_failure(monkeypatch):
    conn = _FakeConn(fail=True)
    monkeypatch.setattr(read_log_module.db, "connect", lambda settings: conn)

    read_log_module.log_reads(
        [("shiori_read_file", "owner/repo", None, "docs/a.md")],
        settings=_enabled_settings(),
    )

    assert conn.rolled_back is True
    assert conn.closed is True


# ── criterion 3: Context stays out of the wire schema ───────────────────────


def test_six_read_tools_have_no_context_in_input_schema():
    async def run():
        async with Client(mcp) as client:
            return await client.list_tools()

    tools = {tool.name: tool for tool in asyncio.run(run()).tools}
    for name in SIX_READ_TOOLS:
        properties = tools[name].input_schema.get("properties", {})
        assert "ctx" not in properties, f"{name} leaks its Context into the schema"
        assert not any("context" in prop.lower() for prop in properties)


# ── criterion 1/4: schema, rebuild and reindex do not treat reads as index ──


def test_schema_declares_read_log_and_keeps_it_out_of_repo_scoped_tables():
    assert "CREATE TABLE IF NOT EXISTS read_log" in schema.SCHEMA_SQL
    for fragment in (
        "id BIGSERIAL PRIMARY KEY",
        "created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()",
        "tool TEXT NOT NULL",
        "repo TEXT NOT NULL",
        "issue_no INTEGER",
        "path TEXT",
        "protocol_version TEXT",
        "client_name TEXT",
        "client_version TEXT",
        "session_key TEXT",
        "read_log_created_at_idx",
    ):
        assert fragment in schema.SCHEMA_SQL
    assert "read_log" not in schema.REPO_SCOPED_TABLES


class _SqlRecordingCursor:
    def __init__(self) -> None:
        self.sqls: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=None) -> None:
        text = query.as_string(None) if hasattr(query, "as_string") else str(query)
        self.sqls.append(text)


class _SqlRecordingConn:
    def __init__(self) -> None:
        self.cur = _SqlRecordingCursor()

    def cursor(self):
        return self.cur


def test_truncate_and_reindex_issue_no_sql_naming_read_log():
    trunc_conn = _SqlRecordingConn()
    schema.truncate_all_repos(cast(Any, trunc_conn))

    reindex_conn = _SqlRecordingConn()
    schema.reindex_prepare(cast(Any, reindex_conn), None)
    schema.reindex_prepare(cast(Any, reindex_conn), ["owner/repo"])

    executed = trunc_conn.cur.sqls + reindex_conn.cur.sqls
    assert executed, "the fake cursor recorded nothing"
    assert not [sql for sql in executed if "read_log" in sql], (
        "rebuild/reindex must keep read_log (it is a log like search_log)"
    )


# -- retention (review on #476) ---------------------------------------------


class _PruneCursor:
    """Records SQL; ``to_regclass`` answers whether read_log exists."""

    def __init__(self, read_log_exists: bool):
        self.read_log_exists = read_log_exists
        self.executed: list[tuple[str, Any]] = []
        self.rowcount = 0
        self._last = ""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self._last = str(sql)
        self.executed.append((self._last, params))
        if "DELETE FROM search_log" in self._last:
            self.rowcount = 4
        elif "DELETE FROM read_log" in self._last:
            self.rowcount = 2

    def fetchone(self):
        if "to_regclass" in self._last:
            return ("read_log" if self.read_log_exists else None,)
        return None


class _PruneConn:
    def __init__(self, cursor: _PruneCursor):
        self._cursor = cursor
        self.commits = 0

    def cursor(self):
        return self._cursor

    def commit(self):
        self.commits += 1


def _deletes(cursor: _PruneCursor, table: str) -> list[tuple[str, Any]]:
    return [(s, p) for s, p in cursor.executed if f"DELETE FROM {table}" in s]  # noqa: S608 - assertion on recorded SQL; table is a test literal


def test_prune_search_log_also_prunes_read_log_with_the_same_retention():
    from shiori.search import prune_search_log

    cursor = _PruneCursor(read_log_exists=True)
    conn = _PruneConn(cursor)

    deleted = prune_search_log(cast(Any, conn), retention_days=30)

    assert deleted == 4  # still the search_log count
    [(read_sql, read_params)] = _deletes(cursor, "read_log")
    assert "created_at < NOW() -" in read_sql
    assert read_params == (30,)
    assert conn.commits == 1


def test_prune_skips_read_log_on_a_database_without_the_table():
    from shiori.search import prune_search_log

    cursor = _PruneCursor(read_log_exists=False)

    deleted = prune_search_log(cast(Any, _PruneConn(cursor)), retention_days=30)

    assert deleted == 4
    assert _deletes(cursor, "read_log") == []


def test_prune_with_zero_retention_deletes_nothing():
    from shiori.search import prune_search_log

    cursor = _PruneCursor(read_log_exists=True)

    assert prune_search_log(cast(Any, _PruneConn(cursor)), retention_days=0) == 0
    assert cursor.executed == []
