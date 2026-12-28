"""PostgreSQL business queries. The outer transaction owns commit and pool return."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from decimal import Decimal
from typing import Any, Protocol, cast

import psycopg


class _BusinessCursor(Protocol):
    def fetchone(self) -> Any: ...

    def fetchall(self) -> list[Any]: ...

    @property
    def rowcount(self) -> int: ...


class IntegrityConstraintError(psycopg.IntegrityError):
    """Preserve SQLSTATE, constraint identity and the original error as __cause__."""

    def __init__(
        self,
        message: str,
        *,
        sqlstate: str | None = None,
        constraint_name: str | None = None,
    ) -> None:
        super().__init__(message)
        self.sqlstate = sqlstate
        self.constraint_name = constraint_name


def _map_integrity_error(exc: psycopg.Error) -> IntegrityConstraintError:
    """Carry the SQLSTATE and constraint name onto the portable error."""
    diag = getattr(exc, "diag", None)
    return IntegrityConstraintError(
        str(exc),
        sqlstate=getattr(exc, "sqlstate", None),
        constraint_name=getattr(diag, "constraint_name", None),
    )


def is_unique_conflict_on(exc: IntegrityConstraintError, *constraint_names: str) -> bool:
    """竞争兜底的鉴别闸：目标唯一约束的冲突才允许转 409/回放/重试。

    兜底处理器假定捕获的就是「目标互斥约束的冲突」，但
    ``IntegrityConstraintError`` 覆盖全部 235xx 完整性错误（CHECK / NOT NULL /
    外键 / 其他唯一约束）——不鉴别就映射会把真实数据错误误报成
    「处理中/冲突」，掩盖故障（2026-11-03 回评 r3 P1）。约束名缺失
    （异常未携带诊断载荷）时从严拒绝，交回通用异常路径，宁可 500 不可误报。
    """
    if exc.sqlstate != "23505":
        return False
    return exc.constraint_name is not None and exc.constraint_name in constraint_names


def _column_positions(names: tuple[str, ...]) -> dict[str, int]:
    # Repeated names, including case variants, resolve to the first column.
    positions: dict[str, int] = {}
    for i, name in enumerate(names):
        positions.setdefault(name.lower(), i)
    return positions


class _NamedRow:
    """Tuple access plus named lookup with one index per query result."""

    __slots__ = ("_values", "_names", "_positions")

    def __init__(
        self,
        values: tuple[object, ...],
        names: tuple[str, ...],
        positions: dict[str, int] | None = None,
    ) -> None:
        self._values = values
        self._names = names
        self._positions = positions if positions is not None else _column_positions(names)

    def __getitem__(self, key: object) -> Any:
        if isinstance(key, str):
            index = self._positions.get(key.lower())
            if index is None:
                raise IndexError("No item with that key")
            return self._values[index]
        try:
            return self._values[cast(Any, key)]
        except TypeError:
            raise IndexError("Index must be int or string") from None

    def __iter__(self) -> Iterator[object]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def keys(self) -> list[str]:
        # A fresh list, matching sqlite3.Row: a caller appending to it must not
        # corrupt the column names the next row of the same query reports.
        return list(self._names)


# 业务层类型提示使用的公共行类型（psycopg 行 + 按列名取值，
# 历史 sqlite3.Row 形状的镜像）；2026-11-01 起业务模块不再直接引用 sqlite3。
BusinessRow = _NamedRow


def _named_row_factory(cursor: psycopg.Cursor) -> Callable[[Sequence[object]], _NamedRow]:
    """psycopg3 row factory: called once with the cursor, returns the per-row
    maker bound to that query's column names."""
    names = tuple(col[0] for col in cursor.description) if cursor.description else ()

    positions = _column_positions(names)

    def maker(values: Sequence[object]) -> _NamedRow:
        return _NamedRow(tuple(values), names, positions)

    return maker


def _pg_literal(value: object) -> str:
    """Render a Python value as a SQL literal for the iterdump output (CW-054).

    psycopg3 hands JSONB back as a ``dict``/``list`` and NUMERIC as a
    ``Decimal``. Routing those through ``str()`` would emit a Python repr
    (``{'k': 'v'}``) that is neither valid JSON nor valid SQL, so the dump
    would not faithfully show what is actually stored — which is the whole
    point of the sensitive-data check.
    """
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        # Before int: bool is an int subclass and must not render as 1/0.
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float, Decimal)):
        # Numeric literals stay unquoted so the dump replays into a
        # BIGINT/NUMERIC column instead of a quoted string.
        return str(value)
    if isinstance(value, bytes):
        return f"'\\x{value.hex()}'"
    if isinstance(value, (dict, list)):
        # JSONB: emit real JSON. sort_keys keeps the dump deterministic across
        # runs (the CW-007 repeatability contract); default=str covers a
        # Decimal/datetime nested inside the document.
        text = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    else:
        # Everything else (str, datetime) is quoted text.
        text = str(value)
    escaped = text.replace("'", "''")
    return f"'{escaped}'"


class BusinessConnection:
    """Execute and trace PG statements without claiming transaction ownership."""

    def __init__(self, conn: psycopg.Connection) -> None:
        self._conn = conn
        conn.row_factory = cast(Any, _named_row_factory)
        self.ctx: object | None = None  # CustomerSessionContext (T21 fencing)
        self.api_key_id: str | None = None  # Authenticated credential, never client input.
        self.auth_source: str = "internal"
        self._trace_callback: Callable[[str], object] | None = None  # CW-054

    def execute(
        self, sql: str, params: Sequence[object] = (), *, prepare: bool | None = None
    ) -> _BusinessCursor:
        if self._trace_callback is not None:
            self._trace_callback(sql)
        try:
            return self._conn.execute(sql, params, prepare=prepare)
        except psycopg.IntegrityError as exc:
            raise _map_integrity_error(exc) from exc

    def executemany(self, sql: str, seq: Sequence[Sequence[object]]) -> _BusinessCursor:
        if self._trace_callback is not None:
            self._trace_callback(sql)
        cur = self._conn.cursor()
        try:
            cur.executemany(sql, seq)
        except psycopg.IntegrityError as exc:
            raise _map_integrity_error(exc) from exc
        return cur

    def commit(self) -> None:
        """Only pg_transaction may commit, after checking the session fence."""

    def rollback(self) -> None:
        """The outer transaction rolls back on error."""

    @property
    def is_postgres(self) -> bool:
        return True

    @property
    def in_transaction(self) -> bool:
        return bool(self._conn.info.transaction_status)

    def close(self) -> None:
        """Pool return belongs to pg_transaction."""

    def set_trace_callback(self, callback: Callable[[str], object] | None) -> None:
        self._trace_callback = callback

    def iterdump(self) -> Iterator[str]:
        """Yield real INSERTs for sensitive-data checks, excluding migration state."""
        conn = self._conn
        # Enumerate user tables in the public schema, excluding alembic's.
        tables = conn.execute(
            "SELECT tablename FROM pg_tables "
            "WHERE schemaname = 'public' AND tablename <> 'alembic_version' "
            "ORDER BY tablename"
        ).fetchall()
        for (table_name,) in tables:
            # Quote the table name for the INSERT header.
            quoted_table = f'"{table_name}"'
            rows = conn.execute(f"SELECT * FROM {quoted_table}").fetchall()
            if not rows:
                continue
            # Column names from the first row's keys() (the PG lane uses
            # _named_row_factory so every row is a _NamedRow).
            first_row = cast(_NamedRow, rows[0])
            columns = first_row.keys()
            col_list = ", ".join(f'"{c}"' for c in columns)
            for row in rows:
                values = ", ".join(_pg_literal(v) for v in row)
                yield f"INSERT INTO {quoted_table} ({col_list}) VALUES ({values});"

    def __enter__(self) -> BusinessConnection:
        return self

    def __exit__(self, exc_type: object, _exc: object, _tb: object) -> None:
        """No-op by design: on the (now only) PostgreSQL lane the fenced
        pg_transaction() context owns commit/rollback; the retired SQLite
        lane was the only caller-owned ``with conn:`` transaction lane."""

    @contextmanager
    def transaction(self, isolation: str | None = None) -> Iterator[BusinessConnection]:
        """Explicit write transaction. PG: no-op — the outer
        ``fenced_pg_transaction`` owns the transaction, and ``isolation`` is
        forwarded there by the wiring (T21)."""
        yield self

    @property
    def raw(self) -> psycopg.Connection:
        return self._conn

    @classmethod
    def postgres(cls, conn: psycopg.Connection) -> BusinessConnection:
        return cls(conn)
