"""Shared small helpers for the HTTP route modules."""
from __future__ import annotations

# Route converters (``<int:item_id>``) accept arbitrary-precision integers, but
# SQLite binds 64-bit ints only: anything larger raises OverflowError inside the
# query and Flask turns it into an HTML 500, which no API client can parse.
# Reject out-of-range ids before they reach the database.
_SQLITE_INT_MAX = 2 ** 63 - 1


def _valid_item_id(item_id: int) -> bool:
    return 0 <= item_id <= _SQLITE_INT_MAX
