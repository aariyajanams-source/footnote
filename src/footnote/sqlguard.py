"""Read-only SQL execution for agent-supplied queries.

Defence in depth, because the SQL comes from a model:
  1. the database is opened read-only (SQLite URI mode=ro),
  2. a SQLite authorizer allows only SELECT-family operations, so writes, PRAGMA, ATTACH and DDL fail
     inside the engine rather than by string matching,
  3. only one statement can run (the sqlite3 driver refuses more),
  4. a progress handler aborts queries that run too long,
  5. rows are capped,
  6. optionally a column policy (governance.py): denied columns fail the query, masked columns read as NULL.
"""

from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .governance import Policy

MAX_SQL_CHARS = 8000
_ALLOWED_ACTIONS = {
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_FUNCTION,
    sqlite3.SQLITE_RECURSIVE,
}
_COMMENTS = re.compile(r"(--[^\n]*|/\*.*?\*/)", re.S)


class GuardError(Exception):
    """A query was refused or failed. category is stable and meant for agents to branch on."""

    def __init__(self, category: str, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.category, self.message, self.hint = category, message, hint


@dataclass
class QueryResult:
    columns: list[str]
    rows: list[dict[str, Any]]
    truncated: bool
    elapsed_ms: float
    masked_columns: list[str] | None = None  # table.column names that were read as NULL under the policy


class _Hits:
    def __init__(self) -> None:
        self.denied: set[tuple[str, str]] = set()
        self.masked: set[tuple[str, str]] = set()


def _make_authorizer(policy: Policy | None, hits: _Hits):
    deny = policy.deny if policy else frozenset()
    mask = policy.mask if policy else frozenset()

    def authorizer(action: int, arg1: Any = None, arg2: Any = None, *_: Any) -> int:
        if action == sqlite3.SQLITE_READ and (deny or mask):
            key = (str(arg1).lower(), str(arg2).lower())
            if key in deny:
                hits.denied.add(key)
                return sqlite3.SQLITE_DENY
            if key in mask:
                hits.masked.add(key)
                return sqlite3.SQLITE_IGNORE  # the engine substitutes NULL for the column
        return sqlite3.SQLITE_OK if action in _ALLOWED_ACTIONS else sqlite3.SQLITE_DENY

    return authorizer


def run_readonly(
    db_path: str | Path,
    sql: str,
    params: dict[str, Any] | None = None,
    max_rows: int = 100,
    timeout_s: float = 5.0,
    policy: Policy | None = None,
) -> QueryResult:
    if not isinstance(sql, str) or not sql.strip():
        raise GuardError("ValidationError", "sql must be a non-empty string")
    if len(sql) > MAX_SQL_CHARS:
        raise GuardError("ValidationError", f"sql is longer than {MAX_SQL_CHARS} characters")
    stripped = _COMMENTS.sub(" ", sql).strip()
    if not re.match(r"(?i)^(select|with)\b", stripped):
        raise GuardError(
            "ReadOnlyViolation",
            "only SELECT or WITH ... SELECT queries are allowed",
            "Rewrite the query as a SELECT. This server never writes to the warehouse.",
        )
    max_rows = max(1, min(int(max_rows), 1000))
    uri = f"file:{Path(db_path).as_posix()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as e:  # pragma: no cover - environment problem
        raise GuardError("SourceUnavailable", f"cannot open warehouse: {e}") from e
    conn.row_factory = sqlite3.Row
    hits = _Hits()
    conn.set_authorizer(_make_authorizer(policy, hits))
    started = time.monotonic()
    conn.set_progress_handler(lambda: 1 if time.monotonic() - started > timeout_s else 0, 5000)
    try:
        cur = conn.execute(sql, params or {})
        fetched = cur.fetchmany(max_rows + 1)
        columns = [d[0] for d in (cur.description or [])]
    except sqlite3.ProgrammingError as e:
        raise GuardError(
            "ValidationError",
            str(e),
            "Send exactly one statement, and bind every :name parameter.",
        ) from e
    except sqlite3.DatabaseError as e:
        msg = str(e)
        if hits.denied:
            cols = sorted(f"{t}.{c}" for t, c in hits.denied)
            raise GuardError(
                "PolicyViolation",
                f"this query reads restricted column(s): {', '.join(cols)}",
                "Remove them from the query (SELECT * counts). Call describe_table to see which columns are restricted.",
            ) from e
        if "not authorized" in msg:
            raise GuardError(
                "ReadOnlyViolation",
                "query uses an operation that is not allowed",
                "Only reading data is permitted.",
            ) from e
        if "interrupted" in msg:
            raise GuardError(
                "TimeoutError",
                f"query exceeded {timeout_s:g}s",
                "Add filters or aggregate before joining large tables.",
            ) from e
        if "no such table" in msg or "no such column" in msg:
            raise GuardError(
                "SchemaMismatch",
                msg,
                "Call list_tables or describe_table for exact names.",
            ) from e
        raise GuardError("SqlError", msg, "Fix the SQL syntax; SQLite dialect.") from e
    finally:
        conn.close()
    truncated = len(fetched) > max_rows
    rows = [dict(r) for r in fetched[:max_rows]]
    masked = sorted(f"{t}.{c}" for t, c in hits.masked)
    return QueryResult(
        columns,
        rows,
        truncated,
        round((time.monotonic() - started) * 1000, 2),
        masked or None,
    )
