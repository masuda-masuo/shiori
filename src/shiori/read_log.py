"""Best-effort logging of item reads (shiori#475, slice B).

The six item-read tools record which repo item a client opened, carrying the
same four client fields as ``search_log`` (slice A), so #451 can join a read
back to the search results that surfaced the item.  Reads are a log like
``search_log``: item content is never stored, ``forget`` purges them per repo,
and rebuild keeps them.

The writer opens its own short-lived connection and never raises into the
calling tool: a missing database or a failed INSERT is logged and dropped,
exactly like ``search._log_search``.
"""
from __future__ import annotations

import contextlib
import logging
from collections.abc import Iterable
from typing import TYPE_CHECKING

from . import db
from .pipeline import settings as _default_settings

if TYPE_CHECKING:
    from .config import Settings

log = logging.getLogger(__name__)

READ_LOG_INSERT_SQL = """
INSERT INTO read_log (tool, repo, issue_no, path,
                      protocol_version, client_name, client_version, session_key)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
"""

#: One ``(tool, repo, issue_no, path)`` tuple per successfully read item.
ReadRecord = tuple[str, str, int | None, str | None]


def log_reads(
    records: Iterable[ReadRecord],
    *,
    protocol_version: str | None = None,
    client_name: str | None = None,
    client_version: str | None = None,
    session_key: str | None = None,
    settings: Settings | None = None,
) -> None:
    """Insert one ``read_log`` row per record on its own connection.

    Honours ``settings.search_logging_enabled`` (disabled -> writes nothing).
    Any failure -- no database, a SQL error -- is caught and logged at warning
    level; it never propagates into the tool that performed the read.
    """
    rows = list(records)
    if not rows:
        return
    effective = settings if settings is not None else _default_settings
    if not effective.search_logging_enabled:
        return
    client_fields = (protocol_version, client_name, client_version, session_key)
    try:
        conn = db.connect(effective)
    except Exception as exc:  # logging must never fail a read
        log.warning("Failed to write read log: %s", exc, exc_info=True)
        return
    try:
        with conn:
            with conn.cursor() as cur:
                for tool, repo, issue_no, path in rows:
                    cur.execute(
                        READ_LOG_INSERT_SQL,
                        (tool, repo, issue_no, path, *client_fields),
                    )
    except Exception as exc:  # logging must never fail a read
        log.warning("Failed to write read log: %s", exc, exc_info=True)
    finally:
        with contextlib.suppress(Exception):
            conn.close()
