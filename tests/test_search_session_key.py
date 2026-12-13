"""MCP client metadata in ``search_log`` (shiori#475, slice A).

Every search issued through MCP must record the protocol version it runs
under, the client's declared name/version, and (in the handshake era only) a
server-minted per-connection session key.  These tests drive the real server
object through an in-memory ``mcp.Client`` in both protocol eras and
monkeypatch the search candidate/log boundaries, so no PostgreSQL is
required.
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import contextmanager, nullcontext

import pytest
from mcp import Client
from mcp.types import Implementation
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

import shiori.mcp_server  # noqa: F401 -- side effect: registers every @mcp.tool
from shiori import schema
from shiori import search as search_module
from shiori.config import Settings
from shiori.tools import search as tools_search
from shiori.tools.registry import mcp

SEARCH_TOOL_NAMES = ("shiori_search", "shiori_keyword_search")
ENVELOPE_PROTOCOL_VERSION = "2026-07-28"


# ── search boundary fakes ───────────────────────────────────────────────────


def _chunk_row(rid: int = 1, content: str = "session content", score: float = 0.9):
    """A retrieved-row shape accepted by ``_row_to_hit`` / ``_snapshot_result``.

    Same 17-column layout used by tests/test_search.py's search-log fakes.
    """
    return (
        rid, "doc", "owner/repo", "docs/spec.md", None, None, None,
        "ja", "heading", content, None, "author", None,
        None, None, "https://example.com", score,
    )


class _FakeEmbedder:
    def embed_query(self, query):
        return [0.1, 0.2, 0.3]


class _LogRecorder:
    """Stand-in for ``search._log_search`` that records its keyword arguments."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, **kwargs) -> None:
        self.calls.append(kwargs)


class _FakeConn:
    """Only the semantic path's keyword-retriever transaction wrapper is used."""

    def transaction(self):
        return nullcontext()


@contextmanager
def _fake_conn():
    """The search body never touches the connection in these tests."""
    yield _FakeConn()


@pytest.fixture
def recorded_log(monkeypatch):
    """Record log calls and stub every DB/embedding dependency of both searches."""
    recorder = _LogRecorder()
    monkeypatch.setattr(search_module, "_log_search", recorder)

    # Transaction/ranking/candidate boundaries: no database.
    monkeypatch.setattr(search_module, "_protect_search_transaction", lambda conn: None)
    monkeypatch.setattr(search_module, "_validate_search_transaction", lambda conn: None)
    monkeypatch.setattr(search_module, "_acquire_search_lock", lambda conn: None)
    monkeypatch.setattr(
        search_module, "_keyword_candidates", lambda *args, **kwargs: [_chunk_row()]
    )
    monkeypatch.setattr(
        search_module, "_vector_candidates", lambda *args, **kwargs: [_chunk_row()]
    )
    monkeypatch.setattr(
        search_module, "_decision_comment_chunk_ids", lambda conn, rows: set()
    )

    # MCP tool dependencies.
    monkeypatch.setattr(tools_search, "_conn", _fake_conn)
    monkeypatch.setattr(tools_search, "_get_embedder", lambda: _FakeEmbedder())
    return recorder


# ── real in-memory clients, one per protocol era ────────────────────────────


def _handshake_client(client_info: Implementation | None = None) -> Client:
    """Client(mode='legacy'): the ``initialize`` handshake era."""
    kwargs = {"mode": "legacy"}
    if client_info is not None:
        kwargs["client_info"] = client_info
    return Client(mcp, **kwargs)


def _envelope_client(client_info: Implementation | None = None) -> Client:
    """Client pinned to a modern version: no ``initialize``, envelope per request."""
    kwargs = {"mode": ENVELOPE_PROTOCOL_VERSION}
    if client_info is not None:
        kwargs["client_info"] = client_info
    return Client(mcp, **kwargs)


async def _call_both_tools(client: Client) -> None:
    await client.call_tool("shiori_search", {"query": "vector query"})
    await client.call_tool("shiori_keyword_search", {"query": "keyword query"})


# ── criterion 2/5: protocol version and client identity reach the log ──────


def test_protocol_version_recorded_handshake_era(recorded_log):
    async def run():
        info = Implementation(name="probe-client", version="9.9.9")
        async with _handshake_client(client_info=info) as client:
            negotiated = client.session.protocol_version
            await client.call_tool("shiori_keyword_search", {"query": "q"})
        return negotiated

    negotiated = asyncio.run(run())

    assert negotiated not in MODERN_PROTOCOL_VERSIONS
    call = recorded_log.calls[0]
    assert call["protocol_version"] == negotiated
    assert call["client_name"] == "probe-client"
    assert call["client_version"] == "9.9.9"
    assert call["session_key"], "handshake era must still mint a session key"


def test_protocol_version_recorded_envelope_era(recorded_log):
    async def run():
        info = Implementation(name="claude-code", version="2.1.346")
        async with _envelope_client(client_info=info) as client:
            negotiated = client.session.protocol_version
            await client.call_tool("shiori_keyword_search", {"query": "q"})
        return negotiated

    negotiated = asyncio.run(run())

    assert negotiated in MODERN_PROTOCOL_VERSIONS
    assert negotiated == ENVELOPE_PROTOCOL_VERSION
    call = recorded_log.calls[0]
    assert call["protocol_version"] == negotiated
    assert call["client_name"] == "claude-code"
    assert call["client_version"] == "2.1.346"


# ── criterion 3/5: session key, handshake era only ────────────────────────


def test_handshake_era_session_key_shared_per_connection(recorded_log):
    async def run():
        async with _handshake_client() as client:
            await _call_both_tools(client)
        async with _handshake_client() as client:
            await _call_both_tools(client)

    asyncio.run(run())

    keys = [call["session_key"] for call in recorded_log.calls]
    assert len(keys) == 4
    assert keys[0], "no session_key reached the log call"
    assert keys[0] == keys[1]
    assert keys[2] == keys[3]
    assert keys[0] != keys[2]
    # Server-minted uuid4 hex, not a header or request id.
    assert isinstance(uuid.UUID(keys[0]), uuid.UUID)


def test_envelope_era_session_key_is_null(recorded_log):
    async def run():
        async with _envelope_client() as client:
            await _call_both_tools(client)

    asyncio.run(run())

    assert len(recorded_log.calls) == 2
    for call in recorded_log.calls:
        assert call["protocol_version"] in MODERN_PROTOCOL_VERSIONS
        assert call["session_key"] is None


# ── criterion 4/5: Context is injected but not part of the wire schema ─────


def test_search_tool_schemas_have_no_context_parameter():
    async def run():
        async with _envelope_client() as client:
            return await client.list_tools()

    tools = {tool.name: tool for tool in asyncio.run(run()).tools}
    for name in SEARCH_TOOL_NAMES:
        properties = tools[name].input_schema.get("properties", {})
        assert "ctx" not in properties, f"{name} leaks its Context into the input schema"
        assert not any("context" in prop.lower() for prop in properties)


# ── criterion 4/5: non-MCP callers keep logging NULL ──────────────────────


def test_direct_keyword_search_without_session_logs_none(recorded_log):
    hits = search_module.keyword_search(Settings(), object(), "direct query")

    assert len(hits) == 1
    call = recorded_log.calls[0]
    assert call["protocol_version"] is None
    assert call["client_name"] is None
    assert call["client_version"] is None
    assert call["session_key"] is None


# ── criterion 1/6: INSERT plumbing and old non-MCP shape ──────────────────


class _RecordingCursor:
    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple | None]] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql_text, params=None) -> None:
        self.executed.append((str(sql_text), params))


class _RecordingConn:
    """No ``transaction`` attribute -> exercises the plain-cursor INSERT branch."""

    def __init__(self) -> None:
        self._cursor = _RecordingCursor()

    def cursor(self):
        return self._cursor


def test_log_search_writes_session_columns_when_present():
    conn = _RecordingConn()
    search_module._log_search(
        Settings(), conn, "q", "keyword", None, 3, [], caller="mcp",
        protocol_version="2025-11-25", client_name="probe-client",
        client_version="9.9.9", session_key="abc123",
    )

    insert_sql, params = conn._cursor.executed[0]
    for column in ("protocol_version", "client_name", "client_version", "session_key"):
        assert column in insert_sql
    assert params[-4:] == (
        "2025-11-25", "probe-client", "9.9.9", "abc123",
    )


def test_log_search_keeps_legacy_insert_shape_without_session():
    conn = _RecordingConn()
    search_module._log_search(
        Settings(), conn, "q", "keyword", None, 3, [], caller="mcp",
    )

    insert_sql, params = conn._cursor.executed[0]
    assert "session_key" not in insert_sql
    assert "protocol_version" not in insert_sql
    assert len(params) == 7  # existing non-MCP row shape is unchanged


# ── criterion 1/5: schema + idempotent migration ─────────────────────────


def test_schema_sql_declares_nullable_client_columns():
    for column in (
        "protocol_version", "client_name", "client_version", "session_key",
    ):
        assert f"{column} TEXT" in schema.SCHEMA_SQL


class _MigrateCursor:
    """Answers the pg_attribute catalog probe from a mutable column set."""

    def __init__(self, columns: set[str]) -> None:
        self.columns = columns
        self.executed: list[str] = []
        self._last_sql = ""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql_text, params=None) -> None:
        self._last_sql = repr(sql_text)
        self.executed.append(self._last_sql)

    def fetchall(self):
        assert "pg_attribute" in self._last_sql
        return [(name, False) for name in self.columns]


class _MigrateConn:
    def __init__(self, cursor: _MigrateCursor) -> None:
        self._cursor = cursor

    def cursor(self):
        return self._cursor


def test_client_column_migration_adds_columns_once():
    cursor = _MigrateCursor({"query"})
    conn = _MigrateConn(cursor)

    schema._migrate_search_log_client_columns(conn)
    first_pass = [sql for sql in cursor.executed if "ADD COLUMN" in sql]
    assert len(first_pass) == 4
    for column in (
        "protocol_version", "client_name", "client_version", "session_key",
    ):
        assert any(column in sql for sql in first_pass)

    # Second run on the migrated table: no DDL at all.
    cursor.columns.update({
        "protocol_version", "client_name", "client_version", "session_key",
    })
    cursor.executed.clear()
    schema._migrate_search_log_client_columns(conn)
    assert [sql for sql in cursor.executed if "ADD COLUMN" in sql] == []
