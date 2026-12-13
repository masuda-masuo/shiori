from __future__ import annotations

import contextlib
import logging
import subprocess
import threading
import uuid
import weakref
from typing import Any, Iterator

import httpx
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

from .. import read_log as read_log_module
from ..api_utils import _GitHubAuth
from ..github_auth import build_token_provider
from ..pipeline import settings

log = logging.getLogger(__name__)

#: Server-minted search-session keys, keyed by the object that identifies one
#: MCP connection.  A WeakKeyDictionary lets an entry die with its connection
#: instead of being held forever by this module.
_session_keys: "weakref.WeakKeyDictionary[Any, str]" = weakref.WeakKeyDictionary()
_session_keys_lock = threading.Lock()


def _session_anchor(session: Any) -> Any:
    """The object that identifies one MCP client session across requests.

    mcp 2.x builds a fresh ``ServerSession`` per inbound request.  On handshake
    transports (stateful streamable HTTP, stdio) the ``Connection`` underneath
    it persists for the whole client session, so that is what we key on.  On
    the 2026-07-28 (envelope) protocol there is no server-side session at all
    -- ``runner.py`` builds a ``Connection.from_envelope`` per request -- so
    that era never mints a key in the first place (see
    ``_session_log_context``).
    """
    connection = getattr(session, "_connection", None)
    return connection if connection is not None else session


def _mcp_session_key(session: Any) -> str | None:
    """Mint (once) and reuse the search-session key for *session*.

    The server mints the key -- it is never derived from a request header.
    Callers must only use this for handshake-era requests: an anchor that is
    rebuilt per request would silently produce a fresh key every call.
    """
    anchor = _session_anchor(session)
    with _session_keys_lock:
        key = _session_keys.get(anchor)
        if key is None:
            key = uuid.uuid4().hex
            try:
                _session_keys[anchor] = key
            except TypeError:
                # Not weak-referenceable: return the key without leaking a
                # strong reference.  Degrades to per-call keys, never fails.
                pass
        return key


def _mcp_client_info(session: Any) -> tuple[str | None, str | None]:
    """The client's declared name/version, or (None, None).

    ``ServerSession.client_params`` reads ``Connection.client_params``, which
    the SDK populates from ``initialize`` in the handshake era and synthesizes
    from the request envelope in the 2026-07-28 era.
    """
    params = getattr(session, "client_params", None)
    info = getattr(params, "client_info", None)
    if info is None:
        return None, None
    return getattr(info, "name", None), getattr(info, "version", None)


def _protocol_version(ctx: Any, session: Any) -> str | None:
    """The protocol version this request runs under, as the SDK knows it."""
    try:
        version = ctx.protocol_version
    except Exception:  # noqa: BLE001 - a search must never fail on metadata
        version = None
    if version:
        return version
    try:
        return getattr(session, "protocol_version", None)
    except Exception:  # noqa: BLE001 - a search must never fail on metadata
        return None


def _session_log_context(
    ctx: Any | None,
) -> tuple[str | None, str | None, str | None, str | None]:
    """(protocol_version, client_name, client_version, session_key) for one call.

    Never raises: a search must not fail because its session metadata could
    not be read.  ``ctx`` is None when a tool function is called directly
    (CLI, tests), in which case all four are None.  An envelope-era request
    (protocol version in ``MODERN_PROTOCOL_VERSIONS``) has no server-side
    session, so its key is always None; only handshake-era requests mint one.
    """
    if ctx is None:
        return None, None, None, None
    try:
        session = ctx.session
    except Exception:  # noqa: BLE001 - session metadata must never fail a search
        return None, None, None, None
    protocol_version = _protocol_version(ctx, session)
    try:
        client_name, client_version = _mcp_client_info(session)
    except Exception:  # noqa: BLE001 - session metadata must never fail a search
        client_name, client_version = None, None
    session_key = None
    if protocol_version and protocol_version not in MODERN_PROTOCOL_VERSIONS:
        try:
            session_key = _mcp_session_key(session)
        except Exception:  # noqa: BLE001 - session metadata must never fail a search
            session_key = None
    return protocol_version, client_name, client_version, session_key


def _record_reads(
    ctx: Any | None,
    records: list[tuple[str, str, int | None, str | None]],
) -> None:
    """Log successfully completed item reads to ``read_log`` (issue #475).

    ``records`` is one ``(tool, repo, issue_no, path)`` per item actually
    read.  The four client fields come from the same ``_session_log_context``
    slice A uses for searches.  Best-effort: even a writer that raises is
    logged and dropped, so logging can never change what the tool returns.
    """
    try:
        protocol_version, client_name, client_version, session_key = (
            _session_log_context(ctx)
        )
        read_log_module.log_reads(
            records,
            protocol_version=protocol_version,
            client_name=client_name,
            client_version=client_version,
            session_key=session_key,
        )
    except Exception as exc:  # logging must never fail a read
        log.warning("Failed to write read log: %s", exc, exc_info=True)


# Cached token provider (built once, reused across _github_client calls)
_token_provider: Any | None = None
_token_provider_lock = threading.Lock()


def _get_token_provider():
    global _token_provider
    with _token_provider_lock:
        if _token_provider is None:
            _token_provider = build_token_provider(settings)
    return _token_provider


@contextlib.contextmanager
def _github_client() -> Iterator[httpx.Client]:
    provider = _get_token_provider()
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    with httpx.Client(headers=headers, auth=_GitHubAuth(provider), timeout=30.0, follow_redirects=True) as client:
        yield client


def _infer_repo_from_cwd() -> str | None:
    """Infer repo from git remote of current working directory."""
    try:
        result = subprocess.run(
            ["git", "remote", "get-url", "origin"],  # noqa: S607
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode != 0:
            return None
        remote_url = result.stdout.strip()
        if "github.com" not in remote_url:
            return None
        path_part = remote_url.split("github.com")[-1].lstrip("/:")
        candidate = path_part.replace(".git", "").strip()
        if candidate.count("/") == 1:
            return candidate if candidate in settings.repos else None
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        pass
    return None


def _validate_repo_name(repo: str) -> str:
    """Validate/resolve an explicit ``repo`` argument (issue #189).

    Before this, any non-empty ``repo`` string was passed through
    unchanged, so an unresolvable repo name and a resolvable-but-not-yet-
    indexed repo both surfaced downstream as the *same* "not indexed"
    error -- which points the caller at a useless ``ingest`` retry when
    the real problem is the argument itself.  This separates the two:

    - Exact ``"owner/name"`` match in ``settings.repos`` -> returned as-is.
    - A short name (no ``/``) that uniquely matches one configured repo's
      ``name`` component -> resolved to the full ``"owner/name"`` form
      (e.g. ``"shiori"`` -> ``"masuda-masuo/shiori"``).
    - A short name matching more than one configured repo -> ``ValueError``
      listing the ambiguous candidates.
    - Anything else (unresolvable full name or short name) -> ``ValueError``
      with the full indexed-repo list, so callers can tell "unknown repo"
      apart from "known repo, not indexed yet".

    When ``SHIORI_REPOS`` is unset (``settings.repos`` empty) there is
    nothing configured to validate against, so *repo* is returned
    unchanged (matches pre-#189 behavior for that case).
    """
    if not settings.repos:
        return repo
    if repo in settings.repos:
        return repo
    if "/" not in repo:
        matches = [r for r in settings.repos if r.split("/", 1)[-1] == repo]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise ValueError(
                f'ambiguous repo "{repo}". Candidates: {", ".join(matches)}. '
                'Specify the full "owner/repo" form.'
            )
    raise ValueError(
        f'unknown repo "{repo}". Indexed repos: {", ".join(settings.repos)}'
    )


class AmbiguousRepoError(ToolError, ValueError):
    """Raised when an omitted repo cannot be unambiguously resolved."""


def _resolve_repo(repo: str | None, *, grep_hint: bool = False) -> str:
    if repo:
        return _validate_repo_name(repo)
    if not settings.repos:
        raise ValueError("SHIORI_REPOS not set")
    if len(settings.repos) == 1:
        return settings.repos[0]
    inferred = _infer_repo_from_cwd()
    if inferred:
        return inferred
    hint = (
        ', or repo="*" to search all configured repos'
        if grep_hint
        else ""
    )
    raise AmbiguousRepoError(
        f"repo is required: {len(settings.repos)} repos are configured and the "
        f"server's working directory (cwd) is not one of them. "
        f'Pass repo="owner/name" (or a unique short name){hint}.'
    )


def _resolve_repo_filter(repo: str | None) -> str | None:
    """Resolve an optional ``repo`` *search filter* (issue #189).

    Unlike :func:`_resolve_repo`, ``None`` here means "no filter -- search
    across every configured repo", not "fall back to the default repo",
    so ``None`` passes through unchanged.  A given value is still
    validated / short-name-resolved via :func:`_validate_repo_name`.
    """
    if repo is None:
        return None
    return _validate_repo_name(repo)


def _resolve_repos(repo: str | None) -> list[str]:
    """Resolve repo parameter to a list of target repos.

    repo="*" returns all configured repos (cross-repo search).
    repo="owner/name" returns that single repo.
    repo=None resolves via _resolve_repo: use sole configured repo, else configured cwd match, otherwise require explicit repo; repo="*" explicitly searches all configured repos.
    """
    if repo == "*":
        if not settings.repos:
            raise ValueError("SHIORI_REPOS not set")
        return list(settings.repos)
    return [_resolve_repo(repo, grep_hint=True)]


def _make_filters(
    source_type: str | None,
    language: str | None,
    state: str | None,
    repo: str | None,
    path_prefix: str | None,
    updated_after: str | None,
    prog_lang: str | None = None,
    kind: str | None = None,
    labels: list[str] | None = None,
) -> dict:
    return {
        "source_type": source_type,
        "language": language,
        "state": state,
        "repo": repo,
        "path_prefix": path_prefix,
        "updated_after": updated_after,
        "prog_lang": prog_lang,
        "kind": kind,
        "labels": labels,
    }
