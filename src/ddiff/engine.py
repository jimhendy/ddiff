"""The diff engine: DuckDB does all the work, so files bigger than RAM are fine.

Both files are copied into a temporary on-disk DuckDB database (tables ``a``
and ``b``, each with its file row number), matched on a key with a FULL OUTER
JOIN, and only the rows that differ are kept, in table ``d``:

    __rid            position in key (or row) order
    __st             'removed' | 'added' | 'changed'
    __nchg           how many compared columns changed
    __row_a/__row_b  the row's number in each file (1-based, NULL if absent)
    __k{j}           key column j
    __a{i}/__b{i}    compared column i, old and new
    __ne{i}          compared column i changed
    __ao{i}/__bo{i}  columns only in the old / only in the new file

Positional names keep any column name (quotes, spaces, ``__rid``…) safe.
Unchanged rows are only counted, never stored.
"""

from __future__ import annotations

import datetime as dt
import decimal
import json
import math
import os
import re
import shutil
import tempfile
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field

import duckdb

ROW = "__ddiff_row__"
OCC = "__ddiff_occ__"
STATUSES = ("removed", "added", "changed")


class DiffError(Exception):
    """A problem to show the user as it is (bad file, unknown column, bad SQL)."""


def qi(name: str) -> str:
    """Quote an SQL identifier."""
    return '"' + str(name).replace('"', '""') + '"'


def ql(text: str) -> str:
    """Quote an SQL string literal."""
    return "'" + str(text).replace("'", "''") + "'"


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------

FORMATS = {
    ".parquet": "parquet",
    ".pq": "parquet",
    ".parq": "parquet",
    ".csv": "csv",
    ".txt": "csv",
    ".tsv": "tsv",
    ".tab": "tsv",
    ".json": "json",
    ".jsonl": "jsonl",
    ".ndjson": "jsonl",
    ".xlsx": "excel",
    ".xlsm": "excel",
    ".xls": "excel",
    ".feather": "arrow",
    ".arrow": "arrow",
    ".ipc": "arrow",
}


def detect_format(path: str) -> str:
    low = path.lower()
    for suffix in (".gz", ".zst"):
        if low.endswith(suffix):
            low = low[: -len(suffix)]
    ext = os.path.splitext(low)[1]
    if ext in FORMATS:
        return FORMATS[ext]
    with open(path, "rb") as f:
        head = f.read(4096)
    if head.startswith(b"PAR1"):
        return "parquet"
    if head.startswith(b"ARROW1"):
        return "arrow"
    stripped = head.lstrip()
    if stripped.startswith(b"["):
        return "json"
    if stripped.startswith(b"{"):
        return "jsonl"
    if b"\t" in head.split(b"\n", 1)[0]:
        return "tsv"
    return "csv"


def split_spec(spec: str) -> tuple[str, str | None]:
    """``book.xlsx::Sheet2`` → (path, sheet). A path that exists is never split."""
    if "::" in spec and not os.path.exists(spec):
        path, sheet = spec.rsplit("::", 1)
        return path, sheet or None
    return spec, None


def _pandas_frame(path: str, fmt: str, sheet: str | None):
    """Excel and Arrow files go through pandas / pyarrow, then DuckDB scans them."""
    if fmt == "arrow":
        import pyarrow.feather as feather

        return feather.read_table(path)
    import pandas as pd

    try:
        df = pd.read_excel(path, sheet_name=sheet if sheet is not None else 0)
    except ImportError as e:
        raise DiffError(f"Reading Excel needs openpyxl: {e}") from e
    except ValueError as e:
        raise DiffError(f"{os.path.basename(path)}: {e}") from e
    for c in df.columns[df.dtypes == "object"]:
        kinds = {type(v) for v in df[c].dropna()}
        if len(kinds) > 1:  # mixed types: DuckDB can't scan them as one column
            df[c] = df[c].map(lambda v: v if v is None or (isinstance(v, float) and math.isnan(v)) else str(v))
    df.columns = [str(c) for c in df.columns]
    return df


# ---------------------------------------------------------------------------
# Types
# ---------------------------------------------------------------------------

_INT = re.compile(r"^U?(TINYINT|SMALLINT|INTEGER|BIGINT|HUGEINT)$")
_FLOAT = re.compile(r"^(FLOAT|DOUBLE|REAL|DECIMAL.*)$")
_NESTED = re.compile(r"(\[\]$|^STRUCT|^MAP|^UNION|^LIST)")


def is_int(t: str | None) -> bool:
    return bool(t and _INT.match(t))


def is_numeric(t: str | None) -> bool:
    return bool(t and (_INT.match(t) or _FLOAT.match(t)))


_TEMPORAL = re.compile(r"^(DATE|TIMESTAMP.*)$")


def compare_as(ta: str, tb: str) -> str | None:
    """The type to cast both sides to before comparing, or None to compare as they are.

    Numbers compare as numbers (1 = 1.0), dates and timestamps as moments
    (2020-01-01 = 2020-01-01 00:00:00), anything else that differs as text."""
    if ta == tb or (is_numeric(ta) and is_numeric(tb)):
        return None
    if _TEMPORAL.match(ta) and _TEMPORAL.match(tb):
        return "TIMESTAMPTZ" if "TIME ZONE" in ta + tb else "TIMESTAMP"
    return "VARCHAR"


def is_nested(t: str | None) -> bool:
    return bool(t and _NESTED.search(t))


_IDLIKE = re.compile(r"(^|[_\s.-])(id|key|uuid|guid|code|ref|pk)$|^(id|key|uuid|guid|pk)", re.I)


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------


@dataclass
class Side:
    label: str  # "old" / "new"
    table: str  # "a" / "b"
    path: str
    fmt: str
    sheet: str | None
    columns: list[str] = field(default_factory=list)
    types: dict[str, str] = field(default_factory=dict)
    nrows: int = 0
    size: int = 0

    @property
    def name(self) -> str:
        return os.path.basename(self.path) + (f"::{self.sheet}" if self.sheet else "")


@dataclass
class Col:
    """A column of either file, as the diff sees it."""

    name: str
    kind: str  # key | compared | removed (old only) | added (new only)
    index: int  # j for __k{j}, i for __a{i}, __ao{i}, __bo{i}
    type_a: str | None
    type_b: str | None
    changed: int = 0  # cells changed (compared columns)

    @property
    def type_changed(self) -> bool:
        return self.type_a is not None and self.type_b is not None and self.type_a != self.type_b

    @property
    def numeric(self) -> bool:
        return (
            is_numeric(self.type_a) and is_numeric(self.type_b)
            if self.kind == "compared"
            else is_numeric(self.type_a or self.type_b)
        )

    @property
    def type_text(self) -> str:
        if self.type_changed:
            return f"{self.type_a}→{self.type_b}"
        return self.type_a or self.type_b or ""

    @property
    def old_sql(self) -> str | None:
        return {"key": f"__k{self.index}", "compared": f"__a{self.index}", "removed": f"__ao{self.index}"}.get(
            self.kind
        )

    @property
    def new_sql(self) -> str | None:
        return {"key": f"__k{self.index}", "compared": f"__b{self.index}", "added": f"__bo{self.index}"}.get(self.kind)


@dataclass
class Options:
    key: list[str] | None = None
    columns: list[str] | None = None  # compare only these
    ignore: list[str] = field(default_factory=list)
    where: str | None = None  # SQL filter applied to both files
    atol: float = 0.0
    rtol: float = 0.0
    tmp_dir: str | None = None


@dataclass
class View:
    """The rows on show: ``table`` has ``__pos`` 0..nrows-1 in display order."""

    table: str
    nrows: int
    statuses: frozenset
    column: int | None = None  # only rows where compared column i changed
    sort: str | None = None  # description, for the status bar


# ---------------------------------------------------------------------------
# The diff
# ---------------------------------------------------------------------------


class Diff:
    def __init__(
        self, old: str, new: str, options: Options | None = None, progress: Callable[[str], None] | None = None
    ):
        self.opts = options or Options()
        self.progress = progress or (lambda msg: None)
        pa, sa = split_spec(old)
        pb, sb = split_spec(new)
        self.a = Side("old", "a", os.path.abspath(os.path.expanduser(pa)), "", sa)
        self.b = Side("new", "b", os.path.abspath(os.path.expanduser(pb)), "", sb)
        for side in (self.a, self.b):
            if not os.path.isfile(side.path):
                raise DiffError(f"No such file: {side.path}")
            side.fmt = detect_format(side.path)
            side.size = os.path.getsize(side.path)
        self.keys: list[str] = []
        self.key_reason = ""
        self.positional = False
        self.duplicates = (0, 0)
        self.cols: list[Col] = []
        self.counts = {s: 0 for s in STATUSES} | {"same": 0}
        self.script: list[str] = []
        self.timings: dict[str, float] = {}
        self.stats: dict[str, dict] | None = None
        self._dir = tempfile.mkdtemp(prefix="ddiff-", dir=self.opts.tmp_dir)
        self.con = duckdb.connect(os.path.join(self._dir, "diff.duckdb"))
        self.con.execute(f"SET temp_directory = {ql(os.path.join(self._dir, 'spill'))}")
        self._views = 0
        self.base: View | None = None

    # -- lifecycle --------------------------------------------------------

    def close(self) -> None:
        try:
            self.con.close()
        finally:
            shutil.rmtree(self._dir, ignore_errors=True)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _sql(self, sql: str, params=None, *, record: bool = False, con=None):
        if record:
            self.script.append(sql.strip() + ";")
        try:
            return (con or self.con).execute(sql, params)
        except duckdb.Error as e:
            raise DiffError(str(e).split("\n\nLINE")[0]) from e

    def run(self) -> Diff:
        t0 = time.time()
        for side in (self.a, self.b):
            self.progress(f"Reading {side.name}…")
            self._open(side)
        self.timings["read"] = time.time() - t0
        self._columns()
        t1 = time.time()
        self.progress("Choosing a key…")
        self._choose_key()
        self.timings["key"] = time.time() - t1
        t2 = time.time()
        self.progress("Comparing rows…")
        self._build()
        self.timings["compare"] = time.time() - t2
        self.timings["total"] = time.time() - t0
        self.base = View("d", self.n_diff, frozenset(STATUSES))
        return self

    # -- reading ----------------------------------------------------------

    def _source(self, side: Side) -> str:
        lit = ql(side.path)
        match side.fmt:
            case "parquet":
                return f"read_parquet({lit})"
            case "csv":
                return f"read_csv({lit}, header = true)"
            case "tsv":
                return f"read_csv({lit}, header = true, delim = '\\t')"
            case "json":
                return f"read_json({lit}, format = 'auto')"
            case "jsonl":
                return f"read_json({lit}, format = 'newline_delimited')"
        name = f"{side.table}_src"
        try:
            frame = _pandas_frame(side.path, side.fmt, side.sheet)
        except DiffError:
            raise
        except Exception as e:  # noqa: BLE001
            raise DiffError(f"Can't read {side.name}: {type(e).__name__}: {e}") from e
        self.con.register(name, frame)
        return name

    def _open(self, side: Side) -> None:
        """Load the file into table ``{a,b}_data`` (a parallel read that keeps file order), and
        make ``a`` / ``b`` a view adding the file row number (``rowid + 1``) and the filter."""
        src = self._source(side)
        cols = "*"
        if self.opts.columns is not None or self.opts.ignore:
            try:
                have = [r[0] for r in self._sql(f"DESCRIBE SELECT * FROM {src}").fetchall()]
            except DiffError as e:
                raise DiffError(f"Can't read {side.name}: {e}") from e
            if self.opts.columns is not None:
                want = [
                    c for c in dict.fromkeys([*(self.opts.key or []), *self.opts.columns]) if c not in self.opts.ignore
                ]
                missing = [c for c in want if c not in have]
                if missing:
                    raise DiffError(f"{side.name} has no column {', '.join(map(repr, missing))}")
                cols = ", ".join(qi(c) for c in want)
            else:
                drop = [c for c in self.opts.ignore if c in have]
                if drop:
                    cols = "* EXCLUDE (" + ", ".join(qi(c) for c in drop) + ")"
        data = f"{side.table}_data"
        try:
            self._sql(f"CREATE TABLE {data} AS SELECT {cols} FROM {src}", record=True)
        except DiffError as e:
            raise DiffError(f"Can't read {side.name}: {e}") from e
        where = f" WHERE {self.opts.where}" if self.opts.where else ""
        try:
            self._sql(f"CREATE VIEW {side.table} AS SELECT rowid + 1 AS {ROW}, * FROM {data}{where}", record=True)
        except DiffError as e:
            raise DiffError(f"Bad --where for {side.name}: {e}") from e
        desc = self._sql(f"DESCRIBE {side.table}").fetchall()
        side.columns = [r[0] for r in desc if r[0] != ROW]
        side.types = {r[0]: r[1] for r in desc if r[0] != ROW}
        side.nrows = self._sql(f"SELECT count(*) FROM {side.table}").fetchone()[0]

    def _columns(self) -> None:
        a, b = self.a, self.b
        self.common = [c for c in a.columns if c in b.types]
        self.only_a = [c for c in a.columns if c not in b.types]
        self.only_b = [c for c in b.columns if c not in a.types]

    # -- matching ---------------------------------------------------------

    def _distinct(self, table: str, keys: list[str]) -> int:
        cols = ", ".join(qi(k) for k in keys)
        return self._sql(f"SELECT count(*) FROM (SELECT DISTINCT {cols} FROM {table})").fetchone()[0]

    def _choose_key(self) -> None:
        a, b = self.a, self.b
        if self.opts.key:
            for k in self.opts.key:
                for side in (a, b):
                    if k not in side.types:
                        raise DiffError(f"Key column {k!r} isn't in {side.name}")
            self.keys = list(self.opts.key)
            self.duplicates = (a.nrows - self._distinct("a", self.keys), b.nrows - self._distinct("b", self.keys))
            self.key_reason = "given"
            return
        if not a.nrows or not b.nrows:
            self.positional, self.key_reason = True, "a file is empty"
            return
        cands = [
            c
            for c in self.common
            if not is_nested(a.types[c])
            and not is_nested(b.types[c])
            and not _FLOAT.match(a.types[c])
            and not _FLOAT.match(b.types[c])
            and a.types[c] != "BOOLEAN"
        ]
        cands.sort(key=lambda c: not _IDLIKE.search(c))  # id-like names first, else file order
        cands = cands[:24]
        if cands:

            def approx(side):
                exprs = ", ".join(f"approx_count_distinct({qi(c)}), count({qi(c)})" for c in cands)
                row = self._sql(f"SELECT {exprs} FROM {side.table}").fetchone()
                return {c: (row[2 * i], row[2 * i + 1]) for i, c in enumerate(cands)}

            ea, eb = approx(a), approx(b)
            survivors = [
                c
                for c in cands
                if ea[c][1] == a.nrows
                and eb[c][1] == b.nrows
                and ea[c][0] >= 0.75 * a.nrows
                and eb[c][0] >= 0.75 * b.nrows
            ]  # approx: ~10% low
            for c in survivors[:6]:
                if self._distinct("a", [c]) == a.nrows and self._distinct("b", [c]) == b.nrows:
                    self.keys, self.key_reason = [c], "unique in both files"
                    return
        self.positional = True
        self.key_reason = "no column is unique in both files"

    # -- comparing --------------------------------------------------------

    def _ne(self, c: str) -> str:
        """SQL that's true when column ``c`` differs between a and b."""
        ta, tb = self.a.types[c], self.b.types[c]
        A, B = f"a.{qi(c)}", f"b.{qi(c)}"
        numeric = is_numeric(ta) and is_numeric(tb)
        cast = compare_as(ta, tb)
        if cast:
            A, B = f"CAST({A} AS {cast})", f"CAST({B} AS {cast})"
        ne = f"{A} IS DISTINCT FROM {B}"
        if numeric and (self.opts.atol or self.opts.rtol) and not (is_int(ta) and is_int(tb)):
            tol = f"{float(self.opts.atol)!r} + {float(self.opts.rtol)!r} * abs({B}::DOUBLE)"
            ne = f"({ne} AND NOT coalesce(abs({A}::DOUBLE - {B}::DOUBLE) <= {tol}, false))"
        return ne

    def _build(self) -> None:
        a, b = self.a, self.b
        keys = self.keys
        compared = [c for c in self.common if c not in keys]
        self.cols = [Col(k, "key", j, a.types[k], b.types[k]) for j, k in enumerate(keys)]
        self.cols += [Col(c, "compared", i, a.types[c], b.types[c]) for i, c in enumerate(compared)]
        self.cols += [Col(c, "removed", i, a.types[c], None) for i, c in enumerate(self.only_a)]
        self.cols += [Col(c, "added", i, None, b.types[c]) for i, c in enumerate(self.only_b)]

        if self.positional:
            cond = f"a.{ROW} = b.{ROW}"
            ta, tb = "a", "b"
            order = "coalesce(__row_a, __row_b), __row_a NULLS FIRST"
        else:

            def key_sql(side, k):
                cast = compare_as(a.types[k], b.types[k])
                return f"CAST({side}.{qi(k)} AS {cast})" if cast else f"{side}.{qi(k)}"

            cond = " AND ".join(f"{key_sql('a', k)} IS NOT DISTINCT FROM {key_sql('b', k)}" for k in keys)
            ta, tb = "a", "b"
            if any(self.duplicates):  # match the n-th copy of a key with the n-th copy
                part = ", ".join(qi(k) for k in keys)
                occ = f"row_number() OVER (PARTITION BY {part} ORDER BY {ROW}) AS {OCC}"
                ta, tb = f"(SELECT *, {occ} FROM a)", f"(SELECT *, {occ} FROM b)"
                cond += f" AND a.{OCC} = b.{OCC}"
            order = ", ".join(f"__k{j}" for j in range(len(keys))) + ", __row_a NULLS FIRST"

        both = f"a.{ROW} IS NOT NULL AND b.{ROW} IS NOT NULL"
        sel = [f"a.{ROW} AS __row_a", f"b.{ROW} AS __row_b"]
        for j, k in enumerate(keys):
            ka, kb = f"a.{qi(k)}", f"b.{qi(k)}"
            cast = compare_as(a.types[k], b.types[k])
            if cast:
                ka, kb = f"CAST({ka} AS {cast})", f"CAST({kb} AS {cast})"
            sel.append(f"coalesce({ka}, {kb}) AS __k{j}")
        for i, c in enumerate(compared):
            sel += [f"a.{qi(c)} AS __a{i}", f"b.{qi(c)} AS __b{i}", f"({both} AND {self._ne(c)}) AS __ne{i}"]
        sel += [f"a.{qi(c)} AS __ao{i}" for i, c in enumerate(self.only_a)]
        sel += [f"b.{qi(c)} AS __bo{i}" for i, c in enumerate(self.only_b)]
        nchg = " + ".join(f"__ne{i}::INTEGER" for i in range(len(compared))) or "0"
        joined = (
            f"SELECT *, {nchg} AS __nchg FROM (\n  SELECT {', '.join(sel)}\n"
            f"  FROM {ta} AS a FULL OUTER JOIN {tb} AS b ON {cond}\n)"
        )
        self._sql(
            f"""CREATE TABLE d AS
SELECT row_number() OVER (ORDER BY {order}) - 1 AS __rid,
       CASE WHEN __row_b IS NULL THEN 'removed' WHEN __row_a IS NULL THEN 'added' ELSE 'changed' END AS __st,
       *
FROM ({joined})
WHERE __row_a IS NULL OR __row_b IS NULL OR __nchg > 0
ORDER BY __rid""",
            record=True,
        )

        sums = ", ".join(f"sum(__ne{i}::INTEGER)" for i in range(len(compared)))
        row = self._sql(
            "SELECT count(*) FILTER (__st = 'removed'), count(*) FILTER (__st = 'added'), "
            f"count(*) FILTER (__st = 'changed'){', ' + sums if sums else ''} FROM d"
        ).fetchone()
        self.counts = {"removed": row[0], "added": row[1], "changed": row[2]}
        self.counts["same"] = a.nrows - self.counts["removed"] - self.counts["changed"]
        by_index = {c.index: c for c in self.cols if c.kind == "compared"}
        for i in range(len(compared)):
            by_index[i].changed = int(row[3 + i] or 0)

    # -- facts --------------------------------------------------------------

    @property
    def n_diff(self) -> int:
        return self.counts["removed"] + self.counts["added"] + self.counts["changed"]

    @property
    def matched(self) -> int:
        return self.counts["same"] + self.counts["changed"]

    @property
    def schema_changed(self) -> bool:
        return any(c.kind in ("removed", "added") or c.type_changed for c in self.cols)

    @property
    def identical(self) -> bool:
        return self.n_diff == 0 and not self.schema_changed

    def col(self, name: str) -> Col:
        for c in self.cols:
            if c.name == name:
                return c
        raise KeyError(name)

    def compared(self, index: int) -> Col:
        return next(c for c in self.cols if c.kind == "compared" and c.index == index)

    def match_description(self) -> str:
        if self.positional:
            return f"by row position ({self.key_reason})"
        keys = ", ".join(self.keys)
        dup = ""
        if any(self.duplicates):
            dup = f"; duplicate keys: {self.duplicates[0]:,} old, {self.duplicates[1]:,} new, matched in file order"
        return f"on {keys} ({self.key_reason}{dup})"

    def to_dict(self) -> dict:
        def side(s):
            return {"path": s.path, "format": s.fmt, "rows": s.nrows, "columns": len(s.columns), "bytes": s.size}

        return {
            "identical": self.identical,
            "old": side(self.a),
            "new": side(self.b),
            "match": {
                "keys": self.keys,
                "positional": self.positional,
                "reason": self.key_reason,
                "duplicates": {"old": self.duplicates[0], "new": self.duplicates[1]},
            },
            "rows": dict(self.counts),
            "columns": {
                "removed": [c.name for c in self.cols if c.kind == "removed"],
                "added": [c.name for c in self.cols if c.kind == "added"],
                "type_changed": {c.name: [c.type_a, c.type_b] for c in self.cols if c.type_changed},
                "changed_cells": {c.name: c.changed for c in self.cols if c.kind == "compared" and c.changed},
            },
            "seconds": round(self.timings.get("total", 0), 3),
        }

    # -- views ----------------------------------------------------------------

    def sort_sql(self, col: Col | str, asc: bool = True, delta: bool = False) -> str:
        """ORDER BY text for a display column (``"status"``, ``"row"`` or a Col)."""
        d = "ASC" if asc else "DESC"
        if col == "status":
            return f"__st {d}, __rid"
        if col == "row":
            return f"coalesce(__row_a, __row_b) {d}, __rid"
        if col == "changes":
            return f"__nchg {d}, __rid"
        if delta and col.kind == "compared" and col.numeric:
            return f"abs(__b{col.index}::DOUBLE - __a{col.index}::DOUBLE) {d} NULLS LAST, __rid"
        expr = col.new_sql if col.kind != "compared" else f"coalesce(__b{col.index}, __a{col.index})"
        if col.kind == "removed":
            expr = col.old_sql
        return f"{expr} {d} NULLS LAST, __rid"

    def make_view(
        self, statuses=frozenset(STATUSES), column: int | None = None, order: str | None = None, sort: str | None = None
    ) -> View:
        """A filtered / sorted copy of ``d`` (or ``d`` itself when nothing's asked)."""
        statuses = frozenset(statuses)
        if statuses == frozenset(STATUSES) and column is None and order is None:
            return self.base
        conds = []
        if statuses != frozenset(STATUSES):
            conds.append("__st IN (" + ", ".join(ql(s) for s in sorted(statuses)) + ")" if statuses else "false")
        if column is not None:
            conds.append(f"__ne{column}")
        where = f"WHERE {' AND '.join(conds)}" if conds else ""
        con = self.con.cursor()
        try:
            self._views += 1
            name = f"v{self._views}_{uuid.uuid4().hex[:6]}"
            self._sql(
                f"CREATE TABLE {name} AS SELECT row_number() OVER (ORDER BY {order or '__rid'}) - 1 "
                f"AS __pos, * EXCLUDE (__rid) FROM d {where} ORDER BY __pos",
                con=con,
            )
            n = self._sql(f"SELECT count(*) FROM {name}", con=con).fetchone()[0]
        finally:
            con.close()
        return View(name, n, statuses, column, sort)

    def drop_view(self, view: View | None) -> None:
        if view is not None and view.table != "d":
            try:
                self.con.execute(f"DROP TABLE IF EXISTS {view.table}")
            except duckdb.Error:
                pass

    def fetch(self, view: View, lo: int, hi: int, columns: list[str], con=None) -> list[tuple]:
        pos = "__rid" if view.table == "d" else "__pos"
        cols = ", ".join(columns)
        return (
            (con or self.con)
            .execute(f"SELECT {cols} FROM {view.table} WHERE {pos} >= ? AND {pos} < ? ORDER BY {pos}", [lo, hi])
            .fetchall()
        )

    def row(self, view: View, pos: int) -> dict:
        """Everything about one diff row, for the row detail screen."""
        names = ["__st", "__row_a", "__row_b"]
        for c in self.cols:
            names += [c.old_sql or "NULL", c.new_sql or "NULL"]
            names.append(f"__ne{c.index}" if c.kind == "compared" else "false")
        vals = self.fetch(view, pos, pos + 1, names)
        if not vals:
            raise IndexError(pos)
        v = vals[0]
        out = {"status": v[0], "row_old": v[1], "row_new": v[2], "fields": []}
        for n, c in enumerate(self.cols):
            old, new, ne = v[3 + 3 * n : 6 + 3 * n]
            out["fields"].append((c, old, new, bool(ne)))
        return out

    # -- column statistics ----------------------------------------------------

    def column_stats(self) -> dict[str, dict]:
        """Nulls, distinct values, min, max and mean of every column on both sides."""
        out: dict[str, dict] = {}
        con = self.con.cursor()
        try:
            for side in (self.a, self.b):
                cols = side.columns
                for start in range(0, len(cols), 150):
                    chunk = cols[start : start + 150]
                    exprs = []
                    for c in chunk:
                        t = side.types[c]
                        q = qi(c)
                        exprs += [f"count({q})", f"approx_count_distinct({q})" if not is_nested(t) else "NULL"]
                        if is_nested(t):
                            exprs += ["NULL", "NULL"]
                        else:
                            exprs += [f"min({q})", f"max({q})"]
                        exprs.append(f"avg({q}::DOUBLE)" if is_numeric(t) else "NULL")
                    row = self._sql(f"SELECT {', '.join(exprs)} FROM {side.table}", con=con).fetchone()
                    for n, c in enumerate(chunk):
                        cnt, distinct, lo, hi, mean = row[5 * n : 5 * n + 5]
                        out.setdefault(c, {})[side.table] = {
                            "nulls": side.nrows - cnt,
                            "distinct": distinct,
                            "min": lo,
                            "max": hi,
                            "mean": mean,
                        }
        finally:
            con.close()
        self.stats = out
        return out

    def column_detail(self, col: Col, top: int = 30, bins: int = 16) -> dict:
        """What happened to one column: top old → new changes, change sizes, distributions."""
        con = self.con.cursor()
        try:
            detail: dict = {"col": col}
            if col.kind == "compared" and col.changed:
                i = col.index
                detail["changes"] = self._sql(
                    f"SELECT __a{i}, __b{i}, count(*) AS n FROM d WHERE __ne{i} GROUP BY ALL "
                    f"ORDER BY n DESC, 1 NULLS FIRST LIMIT {int(top)}",
                    con=con,
                ).fetchall()
                if col.numeric:
                    delta = f"(__b{i}::DOUBLE - __a{i}::DOUBLE)"
                    detail["delta"] = dict(
                        zip(
                            ("count", "min", "mean", "median", "max", "abs_mean"),
                            self._sql(
                                f"SELECT count({delta}), min({delta}), avg({delta}), median({delta}), "
                                f"max({delta}), avg(abs({delta})) FROM d WHERE __ne{i}",
                                con=con,
                            ).fetchone(),
                        )
                    )
            sides = [s for s in (self.a, self.b) if col.name in s.types]
            if col.numeric:
                lo_hi = [
                    self._sql(
                        f"SELECT min({qi(col.name)}::DOUBLE), max({qi(col.name)}::DOUBLE) "
                        f"FROM {s.table} WHERE isfinite({qi(col.name)}::DOUBLE)",
                        con=con,
                    ).fetchone()
                    for s in sides
                ]
                los = [r[0] for r in lo_hi if r[0] is not None]
                his = [r[1] for r in lo_hi if r[1] is not None]
                if los:
                    lo, hi = min(los), max(his)
                    width = (hi - lo) / bins or 1.0
                    hist = {}
                    for s in sides:
                        v = f"{qi(col.name)}::DOUBLE"
                        rows = self._sql(
                            f"SELECT least(floor(({v} - ?) / ?)::BIGINT, {bins - 1}) AS bin, count(*) "
                            f"FROM {s.table} WHERE isfinite({v}) GROUP BY ALL",
                            [lo, width],
                            con=con,
                        ).fetchall()
                        counts = [0] * bins
                        for bn, n in rows:
                            counts[int(bn)] += n
                        hist[s.table] = counts
                    detail["hist"] = {"lo": lo, "hi": hi, "counts": hist}
            elif not is_nested(col.type_a or col.type_b):
                q = qi(col.name)
                parts = [f"SELECT {q}::VARCHAR AS v, '{s.table}' AS side FROM {s.table}" for s in sides]
                rows = self._sql(
                    f"SELECT v, count(*) FILTER (side = 'a'), count(*) FILTER (side = 'b') "
                    f"FROM ({' UNION ALL '.join(parts)}) GROUP BY v ORDER BY count(*) DESC, v NULLS FIRST "
                    f"LIMIT 15",
                    con=con,
                ).fetchall()
                detail["values"] = rows
        finally:
            con.close()
        return detail

    # -- output -----------------------------------------------------------------

    def export_sql(self, view: View | None = None, all_columns: bool = False) -> str:
        """A SELECT giving the diff with readable column names (what ``w`` saves)."""
        view = view or self.base
        used: set[str] = set()

        def name(n):
            n2, k = n, 2
            while n2 in used:
                n2, k = f"{n}_{k}", k + 1
            used.add(n2)
            return qi(n2)

        sel = [f"__st AS {name('status')}"]
        for c in self.cols:
            if c.kind == "key":
                sel.append(f"__k{c.index} AS {name(c.name)}")
        sel += [f"__row_a AS {name('row_old')}", f"__row_b AS {name('row_new')}"]
        for c in self.cols:
            if c.kind == "compared" and (c.changed or all_columns):
                sel += [f"__a{c.index} AS {name(c.name + '_old')}", f"__b{c.index} AS {name(c.name + '_new')}"]
            elif c.kind == "removed":
                sel.append(f"__ao{c.index} AS {name(c.name + '_old')}")
            elif c.kind == "added":
                sel.append(f"__bo{c.index} AS {name(c.name + '_new')}")
        pos = "__rid" if view.table == "d" else "__pos"
        return f"SELECT {', '.join(sel)} FROM {view.table} ORDER BY {pos}"

    def save(self, path: str, view: View | None = None) -> int:
        path = os.path.abspath(os.path.expanduser(path))
        fmt = detect_format(path) if os.path.exists(path) else FORMATS.get(os.path.splitext(path.lower())[1])
        sql = self.export_sql(view)
        con = self.con.cursor()
        try:
            if fmt == "excel":
                df = self._sql(sql, con=con).df()
                for c in df.columns:  # Excel can't hold timezones
                    if hasattr(df[c].dtype, "tz") and df[c].dtype.tz is not None:
                        df[c] = df[c].dt.tz_localize(None)
                df.to_excel(path, index=False)
                return len(df)
            opts = {
                "parquet": "FORMAT parquet",
                "csv": "FORMAT csv, HEADER",
                "tsv": "FORMAT csv, HEADER, DELIM '\\t'",
                "json": "FORMAT json, ARRAY true",
                "jsonl": "FORMAT json",
            }.get(fmt)
            if opts is None:
                raise DiffError("Save as .parquet, .csv, .tsv, .json, .jsonl or .xlsx")
            self._sql(f"COPY ({sql}) TO {ql(path)} ({opts})", con=con)
            return (view or self.base).nrows
        finally:
            con.close()

    def sql_script(self) -> str:
        head = [
            "-- ddiff: the SQL behind this diff. Run it with the duckdb CLI.",
            f"-- old: {self.a.path}",
            f"-- new: {self.b.path}",
            f"-- matched {self.match_description()}",
            "",
        ]
        tail = ["", "-- The differences, with readable column names:", self.export_sql() + ";"]
        return "\n".join(head) + "\n\n".join(self.script) + "\n" + "\n".join(tail) + "\n"


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------

NULL = "∅"


def fmt(v) -> str:
    """One value as text: exact (floats round-trip), one line, NULL distinct from ''."""
    if v is None:
        return NULL
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float):
        if math.isnan(v):
            return "NaN"
        return repr(v)
    if isinstance(v, (int, decimal.Decimal)):
        return str(v)
    if isinstance(v, dt.datetime):
        return v.isoformat(sep=" ")
    if isinstance(v, (dt.date, dt.time)):
        return v.isoformat()
    if isinstance(v, dt.timedelta):
        return str(v)
    if isinstance(v, str):
        if v == "":
            return '""'
        return v.replace("\r\n", "⏎").replace("\n", "⏎").replace("\r", "⏎").replace("\t", "→")
    if isinstance(v, (bytes, bytearray, memoryview)):
        b = bytes(v)
        return "0x" + b[:32].hex() + ("…" if len(b) > 32 else "")
    try:
        return json.dumps(v, default=str, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(v)


def fmt_pair(old, new) -> tuple[str, str]:
    """Old and new as text, made visibly different (e.g. trailing spaces) if they'd look the same."""
    a, b = fmt(old), fmt(new)
    if a.strip() == b.strip():
        a, b = repr(old), repr(new)
        if a == b:
            a, b = f"{a} ({type(old).__name__})", f"{b} ({type(new).__name__})"
    return a, b


def human_bytes(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


def short_number(v) -> str:
    """Stats-table numbers: compact but not misleading."""
    if v is None:
        return ""
    if isinstance(v, float):
        if math.isnan(v) or math.isinf(v):
            return fmt(v)
        if v == int(v) and abs(v) < 1e15:
            return f"{int(v):,}"
        if 1 <= abs(v) < 1e15:  # 6 significant digits, never 5e+06
            digits = len(str(int(abs(v))))
            text = f"{v:,.{max(0, 6 - digits)}f}"
            return text.rstrip("0").rstrip(".") if "." in text else text
        return f"{v:,.6g}" if abs(v) >= 1e-4 else f"{v:.4g}"
    if isinstance(v, int) and not isinstance(v, bool):
        return f"{v:,}"
    return fmt(v)
