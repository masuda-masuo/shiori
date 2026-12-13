from __future__ import annotations

import logging
from typing import Any

from mcp.server.mcpserver import Context

from .. import search
from ..pipeline import _conn, _get_embedder, settings
from .common import (  # noqa: F401 — re-export for tests
    _make_filters,
    _resolve_repo,
    _resolve_repo_filter,
    _resolve_repos,
    _session_log_context,
)
from .registry import mcp

log = logging.getLogger(__name__)



@mcp.tool(name="shiori_search")
def semantic_search(
    query: str,
    source_type: str | None = None,
    language: str | None = None,
    state: str | None = None,
    repo: str | None = None,
    path_prefix: str | None = None,
    updated_after: str | None = None,
    prog_lang: str | None = None,
    kind: str | None = None,
    labels: list[str] | None = None,
    top_k: int | None = None,
    sort_by: str = "score",
    sort_order: str = "desc",
    ctx: Context | None = None,
) -> list[dict[str, Any]]:
    """Semantic search (entry). Strong for paraphrasing, concept, cross-lingual queries.
    Hybrid with keyword search internally.
    Data sources: search index (embeddings, pgvector); needs ingest, stale if timers are off.
    labels: filter by GitHub issue labels (match-any semantics). Only affects
            issue/pr_review source_types; doc/code results are excluded when
            labels filter is active.
    kind: 'issue' | 'pr' — further filter source_type='issue'/'pr_review' results
          by thread type. No effect on doc/code results."""
    protocol_version, client_name, client_version, session_key = _session_log_context(ctx)
    with _conn() as conn:
        return search.semantic_search(
            settings, conn, _get_embedder(), query,
            _make_filters(source_type, language, state, _resolve_repo_filter(repo), path_prefix, updated_after, prog_lang, kind, labels=labels),
            top_k,
            sort_by,
            sort_order,
            caller="mcp",
            protocol_version=protocol_version,
            client_name=client_name,
            client_version=client_version,
            session_key=session_key,
        )


@mcp.tool(name="shiori_keyword_search")
def keyword_search(
    query: str,
    source_type: str | None = None,
    language: str | None = None,
    state: str | None = None,
    repo: str | None = None,
    path_prefix: str | None = None,
    updated_after: str | None = None,
    prog_lang: str | None = None,
    kind: str | None = None,
    labels: list[str] | None = None,
    top_k: int | None = None,
    sort_by: str = "score",
    sort_order: str = "desc",
    match_all: bool = False,
    ctx: Context | None = None,
) -> list[dict[str, Any]]:
    """Keyword search (Japanese tokenize). Strong for exact matches: function names, API names, error codes, config keys.
    Multi-token queries use OR matching by default (any token can match); tokens that match more/strongly rank higher.
    Pass match_all=True for AND behavior (all tokens must match the same chunk).
    Data sources: search index (chunks, full-text); needs ingest, stale if timers are off.
    labels: filter by GitHub issue labels (match-any semantics). Only affects
            issue/pr_review source_types; doc/code results are excluded when
            labels filter is active.
    kind: 'issue' | 'pr' — further filter source_type='issue'/'pr_review' results
          by thread type. No effect on doc/code results."""
    protocol_version, client_name, client_version, session_key = _session_log_context(ctx)
    with _conn() as conn:
        return search.keyword_search(
            settings, conn, query,
            _make_filters(source_type, language, state, _resolve_repo_filter(repo), path_prefix, updated_after, prog_lang, kind, labels=labels),
            top_k,
            sort_by,
            sort_order,
            match_all=match_all,
            caller="mcp",
            protocol_version=protocol_version,
            client_name=client_name,
            client_version=client_version,
            session_key=session_key,
        )
