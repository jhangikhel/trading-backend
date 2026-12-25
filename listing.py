"""
Server-side paging, sorting and filtering for the dashboard's data grids
==========================================================================
Every table in the dashboard (MUI DataGrid in server mode) sends the same
query parameters:

    page        0-based page index                    (default 0)
    page_size   rows per page, 1..100                 (default 25)
    sort        field name to sort by                 (optional)
    order       "asc" | "desc"                        (default "desc")
    q           free-text search over the table's text fields
    filters     JSON object of {field: value} from the filter bar, e.g.
                {"symbol": "BTCUSD", "from": "2026-12-01T00:00:00+05:30"}
    filter_field / filter_op / filter_value
                the grid's own single column filter (free DataGrid allows
                one at a time): ops contains, equals, startsWith, endsWith,
                isEmpty, isNotEmpty, =, !=, >, >=, <, <=, is, not, after,
                onOrAfter, before, onOrBefore

Each endpoint declares which fields may be sorted/filtered (a whitelist -
unknown fields are rejected with 400, never passed into SQL), and gets back
{"items": [...], "total": N, "page": p, "page_size": s}.

Two backends: `query_table()` for SQLAlchemy tables (filter/sort/count in
the database) and `query_list()` for small computed lists (open positions
with live P&L, per-symbol backtest stats) that aren't a single table.
"""
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable

from fastapi import HTTPException, Query
from sqlalchemy import Text, and_, cast, func, or_, select

import db

IST = timezone(timedelta(hours=5, minutes=30))
MAX_PAGE_SIZE = 100


@dataclass
class GridParams:
    page: int = 0
    page_size: int = 25
    sort: str | None = None
    order: str = "desc"
    q: str | None = None
    filters: dict = field(default_factory=dict)
    filter_field: str | None = None
    filter_op: str | None = None
    filter_value: str | None = None


def grid_params(
    page: int = Query(0, ge=0),
    page_size: int = Query(25, ge=1, le=MAX_PAGE_SIZE),
    sort: str | None = Query(None),
    order: str = Query("desc", pattern="^(asc|desc)$"),
    q: str | None = Query(None, max_length=200),
    filters: str | None = Query(None, description='JSON object, e.g. {"symbol":"BTCUSD"}'),
    filter_field: str | None = Query(None),
    filter_op: str | None = Query(None),
    filter_value: str | None = Query(None, max_length=200),
) -> GridParams:
    """FastAPI dependency: `params: GridParams = Depends(grid_params)`."""
    try:
        parsed = json.loads(filters) if filters else {}
    except ValueError:
        raise HTTPException(400, "filters must be a JSON object")
    if not isinstance(parsed, dict):
        raise HTTPException(400, "filters must be a JSON object")
    parsed = {k: v for k, v in parsed.items() if v not in (None, "", "ALL")}
    return GridParams(page, page_size, sort, order, q, parsed, filter_field, filter_op, filter_value)


# ---------------------------------------------------------------- values
def parse_time(value):
    """ISO string (any offset; date-only = IST midnight) -> aware datetime."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=IST)
    s = str(value).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        raise HTTPException(400, f"Invalid date/time: {value!r}")
    return dt if dt.tzinfo else dt.replace(tzinfo=IST)


def _coerce(kind, value):
    if kind == "number":
        try:
            return float(value)
        except (TypeError, ValueError):
            raise HTTPException(400, f"Not a number: {value!r}")
    if kind == "time":
        return parse_time(value)
    if kind == "bool":
        return str(value).lower() in ("1", "true", "yes", "paper")
    return str(value)


# ---------------------------------------------------------------- SQL tables
@dataclass
class Col:
    """A sortable/filterable column: `expr` is the SQLAlchemy column (or
    expression); kind is text | number | time | bool."""
    expr: object
    kind: str = "text"


def _sql_condition(col, op, value):
    e, kind = col.expr, col.kind
    if op in ("isEmpty", "isNotEmpty"):
        empty = or_(e.is_(None), cast(e, Text) == "") if kind == "text" else e.is_(None)
        return empty if op == "isEmpty" else ~empty
    if value is None or value == "":
        return None
    if kind == "text":
        text = func.lower(cast(e, Text))
        v = str(value).lower()
        return {
            "contains": text.like(f"%{v}%"),
            "equals": text == v, "is": text == v, "=": text == v,
            "not": text != v, "!=": text != v,
            "startsWith": text.like(f"{v}%"),
            "endsWith": text.like(f"%{v}"),
        }.get(op)
    v = _coerce(kind, value)
    return {
        "=": e == v, "equals": e == v, "is": e == v,
        "!=": e != v, "not": e != v,
        ">": e > v, "after": e > v,
        ">=": e >= v, "onOrAfter": e >= v,
        "<": e < v, "before": e < v,
        "<=": e <= v, "onOrBefore": e <= v,
    }.get(op)


def query_table(table, params: GridParams, columns: dict, *, search=(), bar=None, default_sort="id",
                base_where=None, row: Callable = None, aggregates: dict = None, sums=()):
    """Runs one page of `table`.

    columns      {field: Col} - the only fields that may be sorted or used
                 by the grid's column filter.
    search       field names matched (case-insensitive contains) by `q`.
    bar          {filter-bar key: callable(value) -> SQL condition}; keys not
                 listed are rejected.
    base_where   extra fixed condition (e.g. run_id for backtest trades).
    row          converts a result row to the JSON dict.
    aggregates   {name: SQL aggregate expression} computed over ALL filtered
                 rows (not just the page), returned as "aggregates".
    sums         column fields to total over ALL filtered rows, returned as
                 "totals" {field: sum} (the grids' footer totals).
    """
    conds = [base_where] if base_where is not None else []

    for key, value in params.filters.items():
        if not bar or key not in bar:
            raise HTTPException(400, f"Unknown filter: {key}")
        cond = bar[key](value)
        if cond is not None:
            conds.append(cond)

    if params.q:
        v = f"%{params.q.lower()}%"
        conds.append(or_(*[func.lower(cast(columns[f].expr, Text)).like(v) for f in search]))

    if params.filter_field and params.filter_op:
        col = columns.get(params.filter_field)
        if col is None:
            raise HTTPException(400, f"Can't filter on {params.filter_field}")
        cond = _sql_condition(col, params.filter_op, params.filter_value)
        if cond is not None:
            conds.append(cond)

    where = and_(*conds) if conds else None
    sort_field = params.sort or default_sort
    if sort_field not in columns:
        raise HTTPException(400, f"Can't sort on {sort_field}")
    sort_expr = columns[sort_field].expr
    order_by = [sort_expr.asc() if params.order == "asc" else sort_expr.desc()]
    if sort_field != default_sort and default_sort in columns:  # stable paging
        order_by.append(columns[default_sort].expr.desc())

    count_q = select(func.count()).select_from(table)
    page_q = select(table).order_by(*order_by).offset(params.page * params.page_size).limit(params.page_size)
    if where is not None:
        count_q, page_q = count_q.where(where), page_q.where(where)
    agg_q = None
    all_aggs = dict(aggregates or {})
    for f in sums:
        all_aggs[f"__sum_{f}"] = func.sum(columns[f].expr)  # NULL when no row has a value
    if all_aggs:
        agg_q = select(*[expr.label(name) for name, expr in all_aggs.items()]).select_from(table)
        if where is not None:
            agg_q = agg_q.where(where)
    with db.begin() as conn:
        total = conn.execute(count_q).scalar_one()
        rows = conn.execute(page_q).all()
        agg = dict(conn.execute(agg_q).first()._mapping) if agg_q is not None else None
    convert = row or (lambda r: dict(r._mapping))
    out = {"items": [convert(r) for r in rows], "total": total, "page": params.page, "page_size": params.page_size}
    if agg is not None:
        if aggregates:
            out["aggregates"] = {k: (agg[k] if agg[k] is not None else 0) for k in aggregates}
        # None (not 0) when no matching row has a value, so a footer shows "-" rather than a false 0.00
        out["totals"] = {f: (None if agg[f"__sum_{f}"] is None else float(agg[f"__sum_{f}"])) for f in sums}
    else:
        out["totals"] = {}
    return out


# ---------------------------------------------------------------- in-memory lists
def _sum_known(values):
    """Sum of the numbers among values; None when there are none (a footer then shows "-")."""
    nums = []
    for v in values:
        if v is None or v == "" or isinstance(v, bool):
            continue
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if f == f:  # skip NaN
            nums.append(f)
    return sum(nums) if nums else None


def _py_condition(kind, op, value):
    if op == "isEmpty":
        return lambda x: x is None or x == ""
    if op == "isNotEmpty":
        return lambda x: x is not None and x != ""
    if value is None or value == "":
        return None
    if kind == "text":
        v = str(value).lower()
        t = lambda x: "" if x is None else str(x).lower()  # noqa: E731
        return {
            "contains": lambda x: v in t(x), "equals": lambda x: t(x) == v, "is": lambda x: t(x) == v,
            "=": lambda x: t(x) == v, "not": lambda x: t(x) != v, "!=": lambda x: t(x) != v,
            "startsWith": lambda x: t(x).startswith(v), "endsWith": lambda x: t(x).endswith(v),
        }.get(op)
    v = _coerce(kind, value)
    conv = (lambda x: parse_time(x) if x is not None else None) if kind == "time" else (lambda x: x)
    ops = {
        "=": lambda a: a == v, "equals": lambda a: a == v, "is": lambda a: a == v,
        "!=": lambda a: a != v, "not": lambda a: a != v,
        ">": lambda a: a > v, "after": lambda a: a > v, ">=": lambda a: a >= v, "onOrAfter": lambda a: a >= v,
        "<": lambda a: a < v, "before": lambda a: a < v, "<=": lambda a: a <= v, "onOrBefore": lambda a: a <= v,
    }
    f = ops.get(op)
    return (lambda x: x is not None and f(conv(x))) if f else None


def query_list(items, params: GridParams, kinds: dict, *, search=(), bar=None, default_sort=None, sums=()):
    """Same contract as query_table() for an in-memory list of dicts.
    kinds = {field: "text" | "number" | "time" | "bool"} (the whitelist)."""
    out = list(items)
    for key, value in params.filters.items():
        if not bar or key not in bar:
            raise HTTPException(400, f"Unknown filter: {key}")
        out = [i for i in out if bar[key](i, value)]
    if params.q:
        v = params.q.lower()
        out = [i for i in out if any(v in str(i.get(f) or "").lower() for f in search)]
    if params.filter_field and params.filter_op:
        if params.filter_field not in kinds:
            raise HTTPException(400, f"Can't filter on {params.filter_field}")
        pred = _py_condition(kinds[params.filter_field], params.filter_op, params.filter_value)
        if pred:
            out = [i for i in out if pred(i.get(params.filter_field))]
    sort_field = params.sort or default_sort
    if sort_field:
        if sort_field not in kinds:
            raise HTTPException(400, f"Can't sort on {sort_field}")
        present = [i for i in out if i.get(sort_field) is not None]
        missing = [i for i in out if i.get(sort_field) is None]
        key = (lambda i: parse_time(i[sort_field])) if kinds[sort_field] == "time" else (lambda i: i[sort_field])
        present.sort(key=key, reverse=params.order == "desc")
        out = present + missing
    total = len(out)
    start = params.page * params.page_size
    totals = {f: _sum_known(i.get(f) for i in out) for f in sums}  # over ALL filtered rows
    return {"items": out[start:start + params.page_size], "total": total, "page": params.page,
            "page_size": params.page_size, "totals": totals}


# ---------------------------------------------------------------- common filter-bar pieces
def time_range_bar(expr):
    """{"from": ..., "to": ...} filter-bar entries for a timestamp column."""
    return {
        "from": lambda v: expr >= parse_time(v),
        "to": lambda v: expr <= parse_time(v),
    }


def ist_day_start(dt=None):
    """Midnight IST of the given (or current) instant, as an aware datetime."""
    now = (dt or datetime.now(timezone.utc)).astimezone(IST)
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


# The Live trades Period chips (Daily premium, Iron condor, Gold condor): India days before today's midnight IST.
# today = since midnight IST; 7d = today and the 6 days before it (7 days, today included).
PERIOD_DAYS = {"today": 0, "7d": 6, "15d": 15, "1m": 30, "3m": 91, "6m": 182, "1y": 365}


def period_start(period, now=None):
    """UTC start of a Period chip: midnight IST, PERIOD_DAYS[period] days before today. 400 for an unknown one."""
    if period not in PERIOD_DAYS:
        raise HTTPException(400, f"period must be one of {list(PERIOD_DAYS)}")
    return (ist_day_start(now) - timedelta(days=PERIOD_DAYS[period])).astimezone(timezone.utc)
