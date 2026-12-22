"""Postgres data access with a Supabase-style (PostgREST-like) query builder.

`PgClient().table("contacts").select("*").eq("user_id", uid).execute()`
behaves like the supabase-py client the routers were written against, but
talks to Postgres directly through `DATABASE_URL`.

A client created with `scope_user_id` enforces the same ownership rules the
Supabase row-level-security policies used to: every read/write is limited to
rows owned by that user (directly via `user_id`, or through the parent row
for child tables such as `messages` or `contact_tags`).
"""

from __future__ import annotations

import datetime as dt
import decimal
import logging
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

import psycopg2
import psycopg2.extras
from psycopg2 import pool as pg_pool
from psycopg2 import sql
from psycopg2.extras import Json, RealDictCursor

from config import get_settings

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Errors / responses
# ---------------------------------------------------------------------------


class PgError(Exception):
    """Database error with a PostgREST-like shape (code/message/details/hint)."""

    def __init__(
        self,
        message: str,
        code: Optional[str] = None,
        details: Optional[str] = None,
        hint: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.details = details
        self.hint = hint

    def __str__(self) -> str:
        return str(
            {"code": self.code, "message": self.message, "details": self.details, "hint": self.hint}
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "details": self.details,
            "hint": self.hint,
        }

    @classmethod
    def from_psycopg(cls, exc: psycopg2.Error) -> "PgError":
        diag = getattr(exc, "diag", None)
        message = (getattr(diag, "message_primary", None) or str(exc) or "Database error").strip()
        return cls(
            message,
            code=getattr(exc, "pgcode", None),
            details=getattr(diag, "message_detail", None),
            hint=getattr(diag, "message_hint", None),
        )


@dataclass
class APIResponse:
    data: Any
    count: Optional[int] = None


def _forbidden(table: str) -> PgError:
    return PgError(f"permission denied for table {table}", code="42501")


# ---------------------------------------------------------------------------
# Connection pool
# ---------------------------------------------------------------------------

_pool: Optional[pg_pool.ThreadedConnectionPool] = None
_pool_lock = threading.Lock()


def _get_pool() -> pg_pool.ThreadedConnectionPool:
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                dsn = get_settings().database_url
                if not dsn:
                    raise PgError("Missing DATABASE_URL", code="CONFIG")
                try:
                    _pool = pg_pool.ThreadedConnectionPool(1, 20, dsn, connect_timeout=10)
                except psycopg2.Error as exc:
                    raise PgError.from_psycopg(exc) from exc
    return _pool


def _clean_value(value: Any) -> Any:
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=dt.timezone.utc)
        return value.isoformat()
    if isinstance(value, (dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, memoryview):
        return value.tobytes().decode("utf-8", errors="replace")
    if isinstance(value, list):
        return [_clean_value(v) for v in value]
    if isinstance(value, dict):
        return {k: _clean_value(v) for k, v in value.items()}
    return value


def run_sql(query: Any, params: Optional[Iterable[Any]] = None) -> list[dict[str, Any]]:
    """Execute one statement (autocommit) and return rows as plain dicts."""
    attempts = 0
    while True:
        attempts += 1
        pool = _get_pool()
        conn = pool.getconn()
        broken = False
        try:
            conn.autocommit = True
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(query, params)
                rows = cur.fetchall() if cur.description else []
            return [{k: _clean_value(v) for k, v in row.items()} for row in rows]
        except (psycopg2.OperationalError, psycopg2.InterfaceError) as exc:
            broken = True
            if attempts < 2:
                logger.warning("[pg] connection error, retrying: %s", exc)
                continue
            raise PgError.from_psycopg(exc) from exc
        except psycopg2.Error as exc:
            raise PgError.from_psycopg(exc) from exc
        finally:
            try:
                pool.putconn(conn, close=broken or conn.closed != 0)
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Schema introspection (cached)
# ---------------------------------------------------------------------------


@dataclass
class _Schema:
    columns: dict[str, dict[str, str]]
    fks: list[tuple[str, str, str, str]]  # (table, column, ref_table, ref_column)
    loaded_at: float


_schema: Optional[_Schema] = None
_schema_lock = threading.Lock()
_SCHEMA_TTL_SECONDS = 300


def get_schema(force: bool = False) -> _Schema:
    global _schema
    now = time.time()
    if not force and _schema and now - _schema.loaded_at < _SCHEMA_TTL_SECONDS:
        return _schema
    with _schema_lock:
        if not force and _schema and now - _schema.loaded_at < _SCHEMA_TTL_SECONDS:
            return _schema
        col_rows = run_sql(
            """
            SELECT table_name, column_name, data_type, udt_name
            FROM information_schema.columns
            WHERE table_schema = 'public'
            """
        )
        columns: dict[str, dict[str, str]] = {}
        for r in col_rows:
            udt = r["udt_name"]
            if r["data_type"] == "ARRAY" and udt.startswith("_"):
                type_name = f"{udt[1:]}[]"
            else:
                type_name = udt
            columns.setdefault(r["table_name"], {})[r["column_name"]] = type_name

        fk_rows = run_sql(
            """
            SELECT cl.relname AS tbl, att.attname AS col,
                   rcl.relname AS ref_tbl, ratt.attname AS ref_col
            FROM pg_constraint con
            JOIN pg_class cl ON cl.oid = con.conrelid
            JOIN pg_namespace n ON n.oid = cl.relnamespace
            JOIN pg_class rcl ON rcl.oid = con.confrelid
            JOIN pg_namespace rn ON rn.oid = rcl.relnamespace
            JOIN pg_attribute att ON att.attrelid = con.conrelid AND att.attnum = con.conkey[1]
            JOIN pg_attribute ratt ON ratt.attrelid = con.confrelid AND ratt.attnum = con.confkey[1]
            WHERE con.contype = 'f'
              AND n.nspname = 'public'
              AND rn.nspname = 'public'
              AND array_length(con.conkey, 1) = 1
            """
        )
        fks = [(r["tbl"], r["col"], r["ref_tbl"], r["ref_col"]) for r in fk_rows]
        _schema = _Schema(columns=columns, fks=fks, loaded_at=now)
        return _schema


def _table_columns(table: str) -> dict[str, str]:
    cols = get_schema().columns.get(table)
    if cols is None:
        cols = get_schema(force=True).columns.get(table)
    if cols is None:
        raise PgError(f'relation "public.{table}" does not exist', code="42P01")
    return cols


# ---------------------------------------------------------------------------
# Ownership scoping (replaces Supabase RLS)
# ---------------------------------------------------------------------------

PARENT_SCOPED: dict[str, tuple[str, str]] = {
    "contact_tags": ("contact_id", "contacts"),
    "contact_custom_values": ("contact_id", "contacts"),
    "messages": ("conversation_id", "conversations"),
    "message_reactions": ("conversation_id", "conversations"),
    "pipeline_stages": ("pipeline_id", "pipelines"),
    "broadcast_recipients": ("broadcast_id", "broadcasts"),
    "flow_nodes": ("flow_id", "flows"),
    "flow_run_events": ("flow_run_id", "flow_runs"),
    "automation_steps": ("automation_id", "automations"),
}
OWNER_COLUMN: dict[str, str] = {"admin_message_logs": "admin_user_id"}
NEVER_SCOPED_ACCESS = {"app_users", "realtime_changes", "user_messages"}


def _scope_condition(table: str, alias: str, user_id: str) -> tuple[sql.Composable, list[Any]]:
    if table in NEVER_SCOPED_ACCESS:
        raise _forbidden(table)
    cols = _table_columns(table)
    owner_col = OWNER_COLUMN.get(table) or ("user_id" if "user_id" in cols else None)
    if owner_col:
        return (
            sql.SQL("{}.{} = %s::uuid").format(sql.Identifier(alias), sql.Identifier(owner_col)),
            [user_id],
        )
    if table in PARENT_SCOPED:
        fk, parent = PARENT_SCOPED[table]
        return (
            sql.SQL(
                "EXISTS (SELECT 1 FROM public.{parent} AS _p WHERE _p.id = {alias}.{fk} AND _p.user_id = %s::uuid)"
            ).format(parent=sql.Identifier(parent), alias=sql.Identifier(alias), fk=sql.Identifier(fk)),
            [user_id],
        )
    raise _forbidden(table)


def _assert_rows_owned(table: str, rows: list[dict[str, Any]], user_id: str, *, set_missing: bool) -> None:
    """Validate (and fill) ownership columns on rows being written."""
    if table in NEVER_SCOPED_ACCESS:
        raise _forbidden(table)
    cols = _table_columns(table)
    owner_col = OWNER_COLUMN.get(table) or ("user_id" if "user_id" in cols else None)
    if owner_col:
        for row in rows:
            current = row.get(owner_col)
            if current in (None, ""):
                if set_missing:
                    row[owner_col] = user_id
            elif str(current) != str(user_id):
                raise _forbidden(table)
        return
    if table in PARENT_SCOPED:
        fk, parent = PARENT_SCOPED[table]
        ids = {str(r[fk]) for r in rows if r.get(fk) not in (None, "")}
        if set_missing and any(r.get(fk) in (None, "") for r in rows):
            raise _forbidden(table)
        if not ids:
            return
        valid = [i for i in ids if _is_uuid(i)]
        if len(valid) != len(ids):
            raise _forbidden(table)
        owned = run_sql(
            sql.SQL("SELECT id FROM public.{} WHERE id = ANY(%s::uuid[]) AND user_id = %s::uuid").format(
                sql.Identifier(parent)
            ),
            [valid, user_id],
        )
        if len(owned) != len(ids):
            raise _forbidden(table)
        return
    raise _forbidden(table)


# ---------------------------------------------------------------------------
# Select-string parsing ("*, contact:contacts(id, name), broadcasts!inner(user_id)")
# ---------------------------------------------------------------------------

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _is_uuid(value: Any) -> bool:
    try:
        uuid.UUID(str(value))
        return True
    except (ValueError, TypeError, AttributeError):
        return False


@dataclass
class SelectSpec:
    star: bool = False
    columns: list[tuple[str, str]] = field(default_factory=list)  # (output_alias, column)
    embeds: list["Embed"] = field(default_factory=list)


@dataclass
class Embed:
    alias: str
    table: str
    inner: bool
    hint: Optional[str]
    spec: SelectSpec
    filters: list["Filter"] = field(default_factory=list)


def _split_top_level(text: str, sep: str = ",") -> list[str]:
    parts: list[str] = []
    depth = 0
    quote = False
    buf: list[str] = []
    for ch in text:
        if ch == '"':
            quote = not quote
        if not quote:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            elif ch == sep and depth == 0:
                parts.append("".join(buf))
                buf = []
                continue
        buf.append(ch)
    parts.append("".join(buf))
    return [p.strip() for p in parts if p.strip()]


def parse_select(text: Optional[str]) -> SelectSpec:
    spec = SelectSpec()
    raw = (text or "*").strip() or "*"
    for token in _split_top_level(raw):
        if "(" in token:
            head = token[: token.index("(")].strip()
            body = token[token.index("(") + 1 : token.rindex(")")]
            alias = None
            if ":" in head:
                alias, head = [p.strip() for p in head.split(":", 1)]
            name, *mods = [p.strip() for p in head.split("!")]
            inner = any(m == "inner" for m in mods)
            hint = next((m for m in mods if m not in ("inner", "left")), None)
            if not _IDENT.match(name) or (alias and not _IDENT.match(alias)):
                raise PgError(f"invalid select: {token}", code="PGRST100")
            spec.embeds.append(
                Embed(alias=alias or name, table=name, inner=inner, hint=hint, spec=parse_select(body))
            )
            continue
        if token == "*":
            spec.star = True
            continue
        alias = None
        col = token
        if ":" in token and "::" not in token.split(":", 1)[0] + ":":
            alias, col = [p.strip() for p in token.split(":", 1)]
        col = col.split("::", 1)[0].strip()
        if not _IDENT.match(col) or (alias and not _IDENT.match(alias)):
            raise PgError(f"invalid select column: {token}", code="PGRST100")
        spec.columns.append((alias or col, col))
    return spec


# ---------------------------------------------------------------------------
# Filters
# ---------------------------------------------------------------------------


@dataclass
class Filter:
    column: str
    op: str
    value: Any
    negate: bool = False


@dataclass
class OrGroup:
    filters: list[Filter]


_COMPARE = {"eq": "=", "neq": "<>", "gt": ">", "gte": ">=", "lt": "<", "lte": "<="}


def _parse_in_list(value: Any) -> list[Any]:
    if isinstance(value, (list, tuple, set)):
        return list(value)
    text = str(value).strip()
    if text.startswith("(") and text.endswith(")"):
        text = text[1:-1]
    return [v.strip().strip('"') for v in _split_top_level(text)] if text else []


def parse_or(expr: str) -> OrGroup:
    filters: list[Filter] = []
    for part in _split_top_level(expr):
        bits = part.split(".", 2)
        if len(bits) < 3:
            raise PgError(f"invalid or filter: {part}", code="PGRST100")
        col, op, rest = bits
        negate = False
        if op == "not":
            op, rest = rest.split(".", 1)
            negate = True
        value: Any = rest
        if op in ("like", "ilike"):
            value = rest.replace("*", "%")
        filters.append(Filter(column=col.strip(), op=op.strip(), value=value, negate=negate))
    return OrGroup(filters)


def _column_expr(alias: str, column: str, cols: dict[str, str]) -> tuple[sql.Composable, Optional[str]]:
    """Return (sql expression, postgres type) for a column or JSON path."""
    m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)(->>?)([A-Za-z0-9_]+)$", column)
    if m:
        base, arrow, key = m.groups()
        if base not in cols:
            raise PgError(f"column {base} does not exist", code="42703")
        expr = sql.SQL("{}.{} " + arrow + " %s").format(sql.Identifier(alias), sql.Identifier(base))
        return sql.Composed([expr]), ("text" if arrow == "->>" else "jsonb") + "#" + key
    if not _IDENT.match(column) or column not in cols:
        raise PgError(f"column {column} does not exist", code="42703")
    return sql.SQL("{}.{}").format(sql.Identifier(alias), sql.Identifier(column)), cols[column]


def _cast(type_name: str) -> sql.Composable:
    if type_name.endswith("[]"):
        return sql.SQL("{}[]").format(sql.Identifier(type_name[:-2]))
    return sql.Identifier(type_name)


def _filter_sql(alias: str, f: Filter, cols: dict[str, str]) -> tuple[sql.Composable, list[Any]]:
    expr, type_info = _column_expr(alias, f.column, cols)
    params: list[Any] = []
    json_key: Optional[str] = None
    col_type: Optional[str] = type_info
    if type_info and "#" in type_info:
        col_type, json_key = type_info.split("#", 1)
        params.append(json_key)

    op = f.op
    value = f.value

    def typed(placeholder: str = "%s") -> sql.Composable:
        if json_key is not None or not col_type:
            return sql.SQL(placeholder)
        return sql.SQL(placeholder + "::{}").format(_cast(col_type))

    cond: sql.Composable
    if op in _COMPARE:
        if col_type == "uuid" and json_key is None and not _is_uuid(value):
            cond = sql.SQL("FALSE") if op != "neq" else sql.SQL("TRUE")
            params = []
        else:
            if isinstance(value, (dict, list)) and col_type in ("json", "jsonb"):
                value = Json(value)
            cond = sql.SQL("{} {} {}").format(expr, sql.SQL(_COMPARE[op]), typed())
            params.append(value)
    elif op in ("like", "ilike"):
        cond = sql.SQL("{}::text {} %s").format(expr, sql.SQL("LIKE" if op == "like" else "ILIKE"))
        params.append(str(value).replace("*", "%"))
    elif op == "is":
        v = str(value).lower() if value is not None else "null"
        keyword = {"null": "NULL", "true": "TRUE", "false": "FALSE", "unknown": "UNKNOWN"}.get(v)
        if not keyword:
            raise PgError(f"invalid is value: {value}", code="PGRST100")
        cond = sql.SQL("{} IS " + keyword).format(expr)
    elif op == "in":
        items = _parse_in_list(value)
        if col_type == "uuid" and json_key is None:
            items = [i for i in items if _is_uuid(i)]
        if not items:
            cond = sql.SQL("FALSE")
            params = []
        elif json_key is not None or not col_type:
            cond = sql.SQL("{} = ANY(%s)").format(expr)
            params.append([str(i) for i in items])
        else:
            base_type = col_type[:-2] if col_type.endswith("[]") else col_type
            cond = sql.SQL("{} = ANY(%s::{}[])").format(expr, sql.Identifier(base_type))
            params.append(items)
    elif op in ("contains", "cs", "containedBy", "cd"):
        operator = "@>" if op in ("contains", "cs") else "<@"
        if col_type in ("json", "jsonb"):
            cond = sql.SQL("{} " + operator + " %s::jsonb").format(expr)
            params.append(Json(value))
        else:
            arr = value if isinstance(value, list) else _parse_in_list(str(value).replace("{", "(").replace("}", ")"))
            cond = sql.SQL("{} " + operator + " %s::{}").format(expr, _cast(col_type or "text[]"))
            params.append(arr)
    else:
        raise PgError(f"unsupported filter operator: {op}", code="PGRST100")

    if f.negate:
        cond = sql.SQL("NOT ({})").format(cond)
    return cond, params


# ---------------------------------------------------------------------------
# Relationship resolution for embeds
# ---------------------------------------------------------------------------


def _singular(name: str) -> str:
    return name[:-1] if name.endswith("s") else name


def _resolve_relation(parent: str, embed: Embed) -> tuple[str, str, str]:
    """Return (kind, parent_key, target_key).

    kind "one": parent.parent_key -> target.target_key (object)
    kind "many": target.target_key -> parent.parent_key (array)
    """
    schema = get_schema()
    target = embed.table
    hint = embed.hint
    to_target = [fk for fk in schema.fks if fk[0] == parent and fk[2] == target]
    if hint:
        to_target = [fk for fk in to_target if fk[1] == hint] or to_target
    if to_target:
        return "one", to_target[0][1], to_target[0][3]
    from_target = [fk for fk in schema.fks if fk[0] == target and fk[2] == parent]
    if hint:
        from_target = [fk for fk in from_target if fk[1] == hint] or from_target
    if from_target:
        return "many", from_target[0][3], from_target[0][1]

    parent_cols = _table_columns(parent)
    target_cols = _table_columns(target)
    for cand in (f"{embed.alias}_id", f"{_singular(target)}_id"):
        if cand in parent_cols and "id" in target_cols:
            return "one", cand, "id"
    cand = f"{_singular(parent)}_id"
    if cand in target_cols and "id" in parent_cols:
        return "many", "id", cand
    raise PgError(
        f"Could not find a relationship between '{parent}' and '{target}'", code="PGRST200"
    )


# ---------------------------------------------------------------------------
# Query builder
# ---------------------------------------------------------------------------


def _adapt_value(value: Any, col_type: Optional[str]) -> Any:
    if col_type in ("json", "jsonb"):
        return Json(value)
    if isinstance(value, dict):
        return Json(value)
    return value


def _value_placeholder(value: Any, col_type: Optional[str]) -> sql.Composable:
    if col_type and col_type.endswith("[]") and isinstance(value, list) and not value:
        return sql.SQL("'{{}}'::{}").format(_cast(col_type))
    if not col_type:
        return sql.SQL("%s")
    return sql.SQL("%s::{}").format(_cast(col_type))


class Query:
    """Chainable query mirroring the supabase-py / supabase-js builder API."""

    def __init__(self, client: "PgClient", table: str) -> None:
        if not _IDENT.match(table):
            raise PgError(f"invalid table name: {table}", code="42P01")
        self._client = client
        self.table = table
        self.action = "select"
        self.select_text = "*"
        self.count_mode: Optional[str] = None
        self.head = False
        self.filters: list[Any] = []
        self.orders: list[tuple[str, bool, Optional[bool]]] = []
        self.limit_n: Optional[int] = None
        self.offset_n: Optional[int] = None
        self.single_mode: Optional[str] = None
        self.values: Any = None
        self.on_conflict: Optional[str] = None
        self.ignore_duplicates = False
        self.returning = True
        self._negate_next = False

    # -- actions ----------------------------------------------------------
    def select(self, columns: str = "*", count: Optional[str] = None, head: bool = False, **_: Any) -> "Query":
        if self.action == "select":
            self.select_text = columns or "*"
            self.count_mode = count
            self.head = head
        else:
            self.select_text = columns or "*"
            self.returning = True
        return self

    def insert(self, values: Any, *, count: Optional[str] = None, returning: str = "representation", upsert: bool = False, **_: Any) -> "Query":
        self.action = "upsert" if upsert else "insert"
        self.values = values
        self.count_mode = count
        self.returning = returning != "minimal"
        return self

    def upsert(
        self,
        values: Any,
        *,
        on_conflict: str = "",
        ignore_duplicates: bool = False,
        returning: str = "representation",
        count: Optional[str] = None,
        **_: Any,
    ) -> "Query":
        self.action = "upsert"
        self.values = values
        self.on_conflict = on_conflict or None
        self.ignore_duplicates = ignore_duplicates
        self.returning = returning != "minimal"
        self.count_mode = count
        return self

    def update(self, values: dict[str, Any], *, count: Optional[str] = None, returning: str = "representation", **_: Any) -> "Query":
        self.action = "update"
        self.values = values
        self.count_mode = count
        self.returning = returning != "minimal"
        return self

    def delete(self, *, count: Optional[str] = None, returning: str = "representation", **_: Any) -> "Query":
        self.action = "delete"
        self.count_mode = count
        self.returning = returning != "minimal"
        return self

    # -- filters ----------------------------------------------------------
    def _add(self, column: str, op: str, value: Any) -> "Query":
        self.filters.append(Filter(column=column, op=op, value=value, negate=self._negate_next))
        self._negate_next = False
        return self

    @property
    def not_(self) -> "Query":
        self._negate_next = True
        return self

    def eq(self, column: str, value: Any) -> "Query":
        return self._add(column, "eq", value)

    def neq(self, column: str, value: Any) -> "Query":
        return self._add(column, "neq", value)

    def gt(self, column: str, value: Any) -> "Query":
        return self._add(column, "gt", value)

    def gte(self, column: str, value: Any) -> "Query":
        return self._add(column, "gte", value)

    def lt(self, column: str, value: Any) -> "Query":
        return self._add(column, "lt", value)

    def lte(self, column: str, value: Any) -> "Query":
        return self._add(column, "lte", value)

    def like(self, column: str, pattern: str) -> "Query":
        return self._add(column, "like", pattern)

    def ilike(self, column: str, pattern: str) -> "Query":
        return self._add(column, "ilike", pattern)

    def is_(self, column: str, value: Any) -> "Query":
        return self._add(column, "is", value)

    def in_(self, column: str, values: Iterable[Any]) -> "Query":
        return self._add(column, "in", list(values))

    def contains(self, column: str, value: Any) -> "Query":
        return self._add(column, "contains", value)

    def contained_by(self, column: str, value: Any) -> "Query":
        return self._add(column, "containedBy", value)

    def match(self, query: dict[str, Any]) -> "Query":
        for k, v in query.items():
            self.eq(k, v)
        return self

    def filter(self, column: str, operator: str, criteria: Any) -> "Query":
        negate = False
        if operator.startswith("not."):
            operator = operator[4:]
            negate = True
        if operator == "in":
            criteria = _parse_in_list(criteria)
        self._negate_next = self._negate_next or negate
        return self._add(column, operator, criteria)

    def or_(self, filters: str, **_: Any) -> "Query":
        self.filters.append(parse_or(filters))
        return self

    # -- modifiers --------------------------------------------------------
    def order(
        self,
        column: str,
        desc: bool = False,
        nullsfirst: Optional[bool] = None,
        foreign_table: Optional[str] = None,
        **_: Any,
    ) -> "Query":
        if foreign_table:
            return self
        self.orders.append((column, not desc, nullsfirst))
        return self

    def limit(self, size: int, **_: Any) -> "Query":
        self.limit_n = int(size)
        return self

    def range(self, start: int, end: int, **_: Any) -> "Query":
        self.offset_n = int(start)
        self.limit_n = int(end) - int(start) + 1
        return self

    def single(self) -> "Query":
        self.single_mode = "single"
        return self

    def maybe_single(self) -> "Query":
        self.single_mode = "maybe"
        return self

    # -- execution --------------------------------------------------------
    def execute(self) -> APIResponse:
        return _execute(self)


class RpcQuery:
    def __init__(self, client: "PgClient", fn: str, params: Optional[dict[str, Any]]) -> None:
        if not _IDENT.match(fn):
            raise PgError(f"invalid function name: {fn}", code="42883")
        self._client = client
        self.fn = fn
        self.params = params or {}

    def execute(self) -> APIResponse:
        if self._client.scope_user_id:
            raise PgError(f"permission denied for function {self.fn}", code="42501")
        args = []
        values = []
        for k, v in self.params.items():
            if not _IDENT.match(k):
                raise PgError(f"invalid parameter name: {k}", code="42883")
            args.append(sql.SQL("{} => %s").format(sql.Identifier(k)))
            values.append(Json(v) if isinstance(v, (dict, list)) else v)
        query = sql.SQL("SELECT public.{}({}) AS result").format(
            sql.Identifier(self.fn), sql.SQL(", ").join(args)
        )
        rows = run_sql(query, values)
        return APIResponse(data=rows[0]["result"] if rows else None)


class PgClient:
    """Drop-in replacement for the supabase-py `Client` used by the routers."""

    def __init__(self, scope_user_id: Optional[str] = None) -> None:
        self.scope_user_id = scope_user_id

    def table(self, name: str) -> Query:
        return Query(self, name)

    from_ = table

    def rpc(self, fn: str, params: Optional[dict[str, Any]] = None) -> RpcQuery:
        return RpcQuery(self, fn, params)

    @property
    def auth(self) -> Any:
        from services.auth_service import AuthNamespace

        return AuthNamespace()


_admin_client: Optional[PgClient] = None


def get_admin_client() -> PgClient:
    global _admin_client
    if _admin_client is None:
        _admin_client = PgClient()
    return _admin_client


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


def _distribute_embed_filters(q: Query, spec: SelectSpec) -> None:
    """Move `rel.column` filters onto the matching embed (once per query)."""
    embed_by_name = {e.alias: e for e in spec.embeds}
    embed_by_name.update({e.table: e for e in spec.embeds})
    remaining: list[Any] = []
    for item in q.filters:
        if isinstance(item, Filter) and "." in item.column and "->" not in item.column:
            rel, sub_col = item.column.split(".", 1)
            embed = embed_by_name.get(rel)
            if embed is None:
                raise PgError(f"unknown embedded resource in filter: {item.column}", code="PGRST100")
            embed.filters.append(Filter(column=sub_col, op=item.op, value=item.value, negate=item.negate))
            continue
        remaining.append(item)
    q.filters = remaining


def _where_clause(q: Query, alias: str, embeds: list[Embed]) -> tuple[list[sql.Composable], list[Any]]:
    cols = _table_columns(q.table)
    conds: list[sql.Composable] = []
    params: list[Any] = []

    for item in q.filters:
        if isinstance(item, OrGroup):
            parts: list[sql.Composable] = []
            for f in item.filters:
                c, p = _filter_sql(alias, f, cols)
                parts.append(c)
                params.extend(p)
            if parts:
                conds.append(sql.SQL("({})").format(sql.SQL(" OR ").join(parts)))
            continue
        f: Filter = item
        c, p = _filter_sql(alias, f, cols)
        conds.append(c)
        params.extend(p)

    for embed in embeds:
        if not embed.inner:
            continue
        kind, parent_key, target_key = _resolve_relation(q.table, embed)
        target_cols = _table_columns(embed.table)
        sub_conds: list[sql.Composable] = [
            sql.SQL("_e.{} = {}.{}").format(sql.Identifier(target_key), sql.Identifier(alias), sql.Identifier(parent_key))
        ]
        sub_params: list[Any] = []
        for f in embed.filters:
            c, p = _filter_sql("_e", f, target_cols)
            sub_conds.append(c)
            sub_params.extend(p)
        if q._client.scope_user_id:
            c, p = _scope_condition(embed.table, "_e", q._client.scope_user_id)
            sub_conds.append(c)
            sub_params.extend(p)
        conds.append(
            sql.SQL("EXISTS (SELECT 1 FROM public.{} AS _e WHERE {})").format(
                sql.Identifier(embed.table), sql.SQL(" AND ").join(sub_conds)
            )
        )
        params.extend(sub_params)

    if q._client.scope_user_id:
        c, p = _scope_condition(q.table, alias, q._client.scope_user_id)
        conds.append(c)
        params.extend(p)
    return conds, params


def _order_sql(q: Query, alias: str) -> sql.Composable:
    if not q.orders:
        return sql.SQL("")
    cols = _table_columns(q.table)
    parts = []
    for column, ascending, nulls_first in q.orders:
        expr, _ = _column_expr(alias, column, cols)
        piece = sql.SQL("{} {}").format(expr, sql.SQL("ASC" if ascending else "DESC"))
        if nulls_first is not None:
            piece = sql.SQL("{} {}").format(piece, sql.SQL("NULLS FIRST" if nulls_first else "NULLS LAST"))
        parts.append(piece)
    return sql.SQL(" ORDER BY {}").format(sql.SQL(", ").join(parts))


def _json_key_params(q: Query) -> list[Any]:
    out = []
    for column, _a, _n in q.orders:
        m = re.match(r"^[A-Za-z_][A-Za-z0-9_]*->>?([A-Za-z0-9_]+)$", column)
        if m:
            out.append(m.group(1))
    return out


def _attach_embeds(client: PgClient, table: str, rows: list[dict[str, Any]], embeds: list[Embed]) -> None:
    for embed in embeds:
        kind, parent_key, target_key = _resolve_relation(table, embed)
        keys = list({str(r[parent_key]) for r in rows if r.get(parent_key) is not None})
        target_rows: list[dict[str, Any]] = []
        if keys:
            sub = Query(client, embed.table)
            sub.select_text = "*"
            sub.filters = [Filter(column=target_key, op="in", value=keys)] + list(embed.filters)
            target_rows = _select_raw(sub, embed.spec)
        if kind == "one":
            index = {str(t[target_key]): t for t in target_rows}
            for r in rows:
                key = r.get(parent_key)
                match = index.get(str(key)) if key is not None else None
                r[embed.alias] = _project(match, embed.spec) if match else None
        else:
            grouped: dict[str, list[dict[str, Any]]] = {}
            for t in target_rows:
                grouped.setdefault(str(t[target_key]), []).append(_project(t, embed.spec))
            for r in rows:
                key = r.get(parent_key)
                r[embed.alias] = grouped.get(str(key), []) if key is not None else []


def _project(row: dict[str, Any], spec: SelectSpec) -> dict[str, Any]:
    if spec.star:
        out = dict(row)
    else:
        out = {alias: row.get(col) for alias, col in spec.columns}
    for embed in spec.embeds:
        out[embed.alias] = row.get(embed.alias)
    return out


def _validate_columns(table: str, spec: SelectSpec) -> None:
    cols = _table_columns(table)
    for _alias, col in spec.columns:
        if col not in cols:
            raise PgError(f"column {table}.{col} does not exist", code="42703")


def _select_raw(q: Query, spec: SelectSpec) -> list[dict[str, Any]]:
    """Fetch full rows (t.*) with embeds attached, filters/scope applied."""
    _validate_columns(q.table, spec)
    alias = "t"
    conds, params = _where_clause(q, alias, spec.embeds)
    where = sql.SQL(" WHERE {}").format(sql.SQL(" AND ").join(conds)) if conds else sql.SQL("")
    order = _order_sql(q, alias)
    params = params + _json_key_params(q)
    tail = sql.SQL("")
    if q.limit_n is not None:
        tail = sql.SQL(" LIMIT {}").format(sql.Literal(max(0, q.limit_n)))
    if q.offset_n:
        tail = sql.SQL("{} OFFSET {}").format(tail, sql.Literal(max(0, q.offset_n)))
    query = sql.SQL("SELECT {alias}.* FROM public.{table} AS {alias}{where}{order}{tail}").format(
        alias=sql.Identifier(alias), table=sql.Identifier(q.table), where=where, order=order, tail=tail
    )
    rows = run_sql(query, params)
    if spec.embeds and rows:
        _attach_embeds(q._client, q.table, rows, spec.embeds)
    return rows


def _count(q: Query, spec: SelectSpec) -> int:
    alias = "t"
    conds, params = _where_clause(q, alias, spec.embeds)
    where = sql.SQL(" WHERE {}").format(sql.SQL(" AND ").join(conds)) if conds else sql.SQL("")
    query = sql.SQL("SELECT count(*) AS n FROM public.{table} AS {alias}{where}").format(
        alias=sql.Identifier(alias), table=sql.Identifier(q.table), where=where
    )
    rows = run_sql(query, params)
    return int(rows[0]["n"]) if rows else 0


def _apply_single(q: Query, rows: list[dict[str, Any]]) -> Any:
    if q.single_mode == "single":
        if len(rows) != 1:
            raise PgError(
                "JSON object requested, multiple (or no) rows returned",
                code="PGRST116",
                details=f"The result contains {len(rows)} rows",
            )
        return rows[0]
    if q.single_mode == "maybe":
        if len(rows) > 1:
            raise PgError(
                "JSON object requested, multiple (or no) rows returned",
                code="PGRST116",
                details=f"The result contains {len(rows)} rows",
            )
        return rows[0] if rows else None
    return rows


def _normalize_rows(values: Any) -> list[dict[str, Any]]:
    if isinstance(values, dict):
        return [dict(values)]
    if isinstance(values, list):
        return [dict(v) for v in values]
    raise PgError("values must be an object or an array of objects", code="PGRST102")


def _insert(q: Query) -> list[dict[str, Any]]:
    rows = _normalize_rows(q.values)
    if not rows:
        return []
    cols = _table_columns(q.table)
    scope = q._client.scope_user_id
    if scope:
        _assert_rows_owned(q.table, rows, scope, set_missing=True)

    conflict_cols: list[str] = []
    if q.action == "upsert":
        conflict_cols = [c.strip() for c in (q.on_conflict or "id").split(",") if c.strip()]
        for c in conflict_cols:
            if c not in cols:
                raise PgError(f"column {c} does not exist", code="42703")

    groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for row in rows:
        for k in row:
            if k not in cols:
                raise PgError(f"Could not find the '{k}' column of '{q.table}'", code="PGRST204")
        groups.setdefault(tuple(sorted(row.keys())), []).append(row)

    out: list[dict[str, Any]] = []
    for keys, group in groups.items():
        if not keys:
            for _ in group:
                query = sql.SQL("INSERT INTO public.{} AS t DEFAULT VALUES RETURNING t.*").format(
                    sql.Identifier(q.table)
                )
                out.extend(run_sql(query))
            continue

        params = []
        value_rows = []
        for row in group:
            placeholders = []
            for k in keys:
                v = row[k]
                placeholders.append(_value_placeholder(v, cols.get(k)))
                if not (cols.get(k, "").endswith("[]") and isinstance(v, list) and not v):
                    params.append(_adapt_value(v, cols.get(k)))
            value_rows.append(sql.SQL("({})").format(sql.SQL(", ").join(placeholders)))

        query = sql.SQL("INSERT INTO public.{table} AS t ({cols}) VALUES {values}").format(
            table=sql.Identifier(q.table),
            cols=sql.SQL(", ").join(sql.Identifier(k) for k in keys),
            values=sql.SQL(", ").join(value_rows),
        )
        if q.action == "upsert":
            target = sql.SQL(", ").join(sql.Identifier(c) for c in conflict_cols)
            update_cols = [k for k in keys if k not in conflict_cols]
            if q.ignore_duplicates or not update_cols:
                query = sql.SQL("{} ON CONFLICT ({}) DO NOTHING").format(query, target)
            else:
                sets = sql.SQL(", ").join(
                    sql.SQL("{} = EXCLUDED.{}").format(sql.Identifier(k), sql.Identifier(k)) for k in update_cols
                )
                query = sql.SQL("{} ON CONFLICT ({}) DO UPDATE SET {}").format(query, target, sets)
                if scope:
                    c, p = _scope_condition(q.table, "t", scope)
                    query = sql.SQL("{} WHERE {}").format(query, c)
                    params.extend(p)
        query = sql.SQL("{} RETURNING t.*").format(query)
        out.extend(run_sql(query, params))
    return out


def _update(q: Query) -> list[dict[str, Any]]:
    values = dict(q.values or {})
    if not values:
        raise PgError("update requires values", code="PGRST102")
    if not q.filters:
        raise PgError("UPDATE requires a WHERE clause", code="21000")
    cols = _table_columns(q.table)
    scope = q._client.scope_user_id
    if scope:
        _assert_rows_owned(q.table, [values], scope, set_missing=False)
    sets = []
    params: list[Any] = []
    for k, v in values.items():
        if k not in cols:
            raise PgError(f"Could not find the '{k}' column of '{q.table}'", code="PGRST204")
        sets.append(sql.SQL("{} = {}").format(sql.Identifier(k), _value_placeholder(v, cols.get(k))))
        if not (cols.get(k, "").endswith("[]") and isinstance(v, list) and not v):
            params.append(_adapt_value(v, cols.get(k)))
    conds, where_params = _where_clause(q, "t", [])
    query = sql.SQL("UPDATE public.{table} AS t SET {sets} WHERE {where} RETURNING t.*").format(
        table=sql.Identifier(q.table),
        sets=sql.SQL(", ").join(sets),
        where=sql.SQL(" AND ").join(conds),
    )
    return run_sql(query, params + where_params)


def _delete(q: Query) -> list[dict[str, Any]]:
    if not q.filters:
        raise PgError("DELETE requires a WHERE clause", code="21000")
    conds, params = _where_clause(q, "t", [])
    query = sql.SQL("DELETE FROM public.{table} AS t WHERE {where} RETURNING t.*").format(
        table=sql.Identifier(q.table), where=sql.SQL(" AND ").join(conds)
    )
    return run_sql(query, params)


def _execute(q: Query) -> APIResponse:
    spec = parse_select(q.select_text)
    _distribute_embed_filters(q, spec)
    if q.action == "select":
        count = _count(q, spec) if q.count_mode else None
        if q.head:
            return APIResponse(data=None, count=count)
        rows = _select_raw(q, spec)
        projected = [_project(r, spec) for r in rows]
        return APIResponse(data=_apply_single(q, projected), count=count)

    if q.action in ("insert", "upsert"):
        rows = _insert(q)
    elif q.action == "update":
        rows = _update(q)
    elif q.action == "delete":
        rows = _delete(q)
    else:
        raise PgError(f"unsupported action {q.action}", code="PGRST100")

    count = len(rows) if q.count_mode else None
    if not q.returning:
        return APIResponse(data=None, count=count)
    if spec.embeds and rows:
        _attach_embeds(q._client, q.table, rows, spec.embeds)
    projected = [_project(r, spec) for r in rows]
    return APIResponse(data=_apply_single(q, projected), count=count)


# ---------------------------------------------------------------------------
# JSON wire format (used by POST /api/db/query from the browser shim)
# ---------------------------------------------------------------------------


def query_from_payload(client: PgClient, payload: dict[str, Any]) -> Query:
    q = client.table(str(payload.get("table") or ""))
    action = payload.get("action") or "select"
    if action not in ("select", "insert", "upsert", "update", "delete"):
        raise PgError(f"unsupported action {action}", code="PGRST100")
    q.action = action
    q.select_text = payload.get("select") or "*"
    q.count_mode = payload.get("count")
    q.head = bool(payload.get("head"))
    q.values = payload.get("values")
    q.on_conflict = payload.get("onConflict") or None
    q.ignore_duplicates = bool(payload.get("ignoreDuplicates"))
    q.returning = bool(payload.get("returning", action == "select"))

    for f in payload.get("filters") or []:
        if f.get("or") is not None:
            q.filters.append(parse_or(str(f["or"])))
            continue
        op = str(f.get("op") or "eq")
        value = f.get("value")
        if op == "in":
            value = _parse_in_list(value)
        q.filters.append(
            Filter(column=str(f.get("column") or ""), op=op, value=value, negate=bool(f.get("negate")))
        )
    for o in payload.get("order") or []:
        if o.get("foreignTable"):
            continue
        q.orders.append((str(o.get("column") or ""), bool(o.get("ascending", True)), o.get("nullsFirst")))
    if payload.get("limit") is not None:
        q.limit_n = int(payload["limit"])
    if payload.get("offset") is not None:
        q.offset_n = int(payload["offset"])
    single = payload.get("single")
    if single in ("single", "maybe"):
        q.single_mode = single
    return q
