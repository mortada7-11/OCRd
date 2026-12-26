"""Lists that are read newest first, a page at a time.

A cursor names the last row of a page: its creation time in microseconds, then its ID.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Column, Connection, Row, Select, and_, or_

_CURSOR = re.compile(r"([0-9]{1,16})-([a-z]+_[0-9a-f]{32})")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def cursor_pattern(id_prefix: str) -> str:
    """The form of a cursor in a list of rows whose IDs start with ``id_prefix``."""
    return rf"^[0-9]{{1,16}}-{id_prefix}_[0-9a-f]{{32}}$"


def fetch_page(
    conn: Connection,
    query: Select[Any],
    created_at: Column[datetime],
    row_id: Column[str],
    *,
    limit: int,
    cursor: str | None,
) -> tuple[Sequence[Row[Any]], str | None]:
    """Up to ``limit`` rows of ``query``, and the cursor of the next page if there is one.

    ``created_at`` and ``row_id`` are the columns to order by, which the query must select.
    """
    if cursor is not None:
        match = _CURSOR.fullmatch(cursor)
        if match is None:
            raise ValueError("malformed list cursor")
        last_created_at = _EPOCH + timedelta(microseconds=int(match[1]))
        query = query.where(
            or_(
                created_at < last_created_at,
                and_(created_at == last_created_at, row_id < match[2]),
            )
        )
    query = query.order_by(created_at.desc(), row_id.desc()).limit(limit + 1)
    rows = conn.execute(query).all()
    if len(rows) <= limit:
        return rows, None
    last = rows[limit - 1]._mapping
    age = last[created_at] - _EPOCH
    return rows[:limit], f"{age // timedelta(microseconds=1)}-{last[row_id]}"
