"""What the app shows: grid sources for the Rows and Columns tabs, and the
summary (a Rich renderable, also printed by ``ddiff --summary``)."""

from __future__ import annotations

import os

from rich.console import Group
from rich.table import Table
from rich.text import Text

from .engine import NULL, Col, Diff, View, fmt, fmt_pair, human_bytes, short_number
from .grid import Cell, Column

STATUS_CELLS = {
    "removed": (("− removed", "removed"),),
    "added": (("+ added", "added"),),
    "changed": (("~ changed", "changed"),),
}
BLANK: Cell = (("", None),)


def _plain(v, style=None) -> Cell:
    return ((fmt(v), "null" if v is None else style),)


class RowsSource:
    """The differing rows: status, key (or row number), then the columns."""

    def __init__(self, diff: Diff, view: View, show_unchanged: bool = False):
        self.diff, self.view = diff, view
        self.nrows = view.nrows
        self.items: list = ["status"]
        if diff.positional:
            self.items.append("row")
        self.items += [c for c in diff.cols if c.kind == "key"]
        self.frozen = len(self.items)
        compared = [c for c in diff.cols if c.kind == "compared"]
        if not show_unchanged:
            compared = [c for c in compared if c.changed]
        self.items += compared
        self.items += [c for c in diff.cols if c.kind in ("removed", "added")]
        self.columns = [self._column(it) for it in self.items]
        self._sql: list[str] = []
        self._spans: list[tuple[int, int]] = []
        for it in self.items:
            cols = self._item_sql(it)
            self._spans.append((len(self._sql), len(self._sql) + len(cols)))
            self._sql += cols
        self._con = diff.con.cursor()

    @staticmethod
    def _column(it) -> Column:
        if it == "status":
            return Column("status", "")
        if it == "row":
            return Column("row", "position", right=True)
        sub = it.type_text
        if it.kind == "removed":
            return Column(it.name, f"old only · {sub}", it.numeric, "removed")
        if it.kind == "added":
            return Column(it.name, f"new only · {sub}", it.numeric, "added")
        if it.kind == "compared" and it.changed:
            sub = f"{sub} · {it.changed:,}Δ"
        return Column(it.name, sub, it.numeric, "key" if it.kind == "key" else None)

    @staticmethod
    def _item_sql(it) -> list[str]:
        if it == "status":
            return ["__st"]
        if it == "row":
            return ["coalesce(__row_a, __row_b)"]
        if it.kind == "key":
            return [f"__k{it.index}"]
        if it.kind == "compared":
            return [f"__a{it.index}", f"__b{it.index}", f"__ne{it.index}"]
        return [it.old_sql or it.new_sql]

    def item(self, col: int):
        return self.items[col]

    def block(self, lo: int, hi: int) -> list[list[Cell]]:
        rows = self.diff.fetch(self.view, lo, hi, self._sql, con=self._con)
        out = []
        for r in rows:
            st = r[0]
            cells = []
            for it, (s, e) in zip(self.items, self._spans):
                v = r[s:e]
                if it == "status":
                    cells.append(STATUS_CELLS[st])
                elif it == "row":
                    cells.append(_plain(v[0], "dim"))
                elif it.kind == "key":
                    cells.append(_plain(v[0], "key"))
                elif it.kind == "compared":
                    old, new, ne = v
                    if st == "added":
                        cells.append(_plain(new, "added"))
                    elif st == "removed":
                        cells.append(_plain(old, "removed"))
                    elif ne:
                        a, b = fmt_pair(old, new)
                        cells.append(((a, "old"), (" → ", "arrow"), (b, "new")))
                    else:
                        cells.append(_plain(new))
                elif it.kind == "removed":
                    cells.append(BLANK if st == "added" else _plain(v[0], "removed" if st == "removed" else "dim"))
                else:
                    cells.append(BLANK if st == "removed" else _plain(v[0], "added" if st == "added" else "dim"))
            out.append(cells)
        return out


STAT_COLUMNS = [
    ("column", ""),
    ("change", ""),
    ("type", "old → new"),
    ("% rows", "changed"),
    ("nulls", "old"),
    ("nulls", "new"),
    ("≈distinct", "old"),
    ("≈distinct", "new"),
    ("mean", "old"),
    ("mean", "new"),
    ("min", "old"),
    ("min", "new"),
    ("max", "old"),
    ("max", "new"),
]
STAT_KEYS = [
    None,
    None,
    None,
    None,
    "nulls",
    "nulls",
    "distinct",
    "distinct",
    "mean",
    "mean",
    "min",
    "min",
    "max",
    "max",
]


class ColumnsSource:
    """One row per column: what changed and how its values moved."""

    frozen = 1

    def __init__(self, diff: Diff, cols: list[Col]):
        self.diff, self.cols = diff, cols
        self.nrows = len(cols)
        self.columns = [Column(n, s, right=i >= 3) for i, (n, s) in enumerate(STAT_COLUMNS)]
        self.columns[0].style = "key"

    def _stat(self, c: Col, i: int):
        st = (self.diff.stats or {}).get(c.name)
        if st is None:
            return None, False
        side = "a" if STAT_COLUMNS[i][1] == "old" else "b"
        other = "b" if side == "a" else "a"
        key = STAT_KEYS[i]
        v = st.get(side, {}).get(key)
        o = st.get(other, {}).get(key)
        differs = side == "b" and other in st and v != o
        if differs and key == "distinct" and v and o:  # approximate counts: ignore small wobbles
            differs = abs(v - o) > 0.03 * max(v, o)
        return v, differs

    def value(self, c: Col, i: int):
        """A sortable value for column ``i`` of the stats table."""
        if i == 0:
            return c.name.lower()
        if i == 1:
            return {"key": -1, "removed": 1e18, "added": 1e18}.get(c.kind, c.changed)
        if i == 2:
            return c.type_text
        if i == 3:
            return c.changed / self.diff.matched if self.diff.matched else 0
        return self._stat(c, i)[0]

    def block(self, lo: int, hi: int) -> list[list[Cell]]:
        out = []
        for c in self.cols[lo:hi]:
            if c.kind == "key":
                change = (("key", "key"),)
            elif c.kind in ("removed", "added"):
                change = ((c.kind, c.kind),)
            elif c.changed:
                change = ((f"{c.changed:,} changed", "changed"),)
            elif c.type_changed:
                change = (("type only", "changed"),)
            else:
                change = (("same", "dim"),)
            cells = [
                ((c.name, "key" if c.kind == "key" else None),),
                change,
                ((c.type_text, "changed" if c.type_changed else "dim"),),
            ]
            if c.kind == "compared" and self.diff.matched:
                pct = 100 * c.changed / self.diff.matched
                cells.append(((f"{pct:.2f}%" if pct else "0", "changed" if pct else "dim"),))
            else:
                cells.append(BLANK)
            for i in range(4, len(STAT_COLUMNS)):
                if self.diff.stats is None:
                    cells.append((("…", "dim"),))
                    continue
                v, differs = self._stat(c, i)
                side_missing = (STAT_COLUMNS[i][1] == "old" and c.kind == "added") or (
                    STAT_COLUMNS[i][1] == "new" and c.kind == "removed"
                )
                if side_missing:
                    cells.append(BLANK)
                elif v is None:
                    pointless = STAT_KEYS[i] == "mean" and not c.numeric
                    cells.append(
                        ((NULL, "null"),) if STAT_KEYS[i] in ("mean", "min", "max") and not pointless else BLANK
                    )
                else:
                    cells.append(((short_number(v), "new" if differs else None),))
            out.append(cells)
        return out


# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------


def _bar(n: int, total: int, width: int = 30) -> str:
    if not total or not n:
        return ""
    full = n / total * width
    return "█" * int(full) + ("▌" if full - int(full) >= 0.5 else "") or "▏"


def _tidy(path: str) -> str:
    home = os.path.expanduser("~")
    return "~" + path[len(home) :] if path.startswith(home + os.sep) else path


def summary(diff: Diff, *, top: int = 15) -> Group:
    a, b = diff.a, diff.b
    parts = []
    title = Text()
    title.append(a.name, "bold red")
    title.append("  →  ", "dim")
    title.append(b.name, "bold green")
    parts.append(title)
    parts.append(Text(""))

    files = Table(box=None, show_header=True, header_style="bold", pad_edge=False, padding=(0, 2))
    files.add_column("")
    files.add_column("old", style="red", overflow="fold")
    files.add_column("new", style="green", overflow="fold")
    files.add_row("path", Text(_tidy(a.path)), Text(_tidy(b.path)))
    files.add_row("format", a.fmt, b.fmt)
    files.add_row("rows", f"{a.nrows:,}", f"{b.nrows:,}")
    files.add_row("columns", f"{len(a.columns):,}", f"{len(b.columns):,}")
    files.add_row("size", human_bytes(a.size), human_bytes(b.size))
    parts.append(files)
    parts.append(Text(""))

    if diff.identical:
        parts.append(Text("✓ No differences", style="bold green"))
        parts.append(Text(f"Every row matched {diff.match_description()} and every value is the same.", style="dim"))
        parts.append(Text(""))
    match = Text("Rows matched ", style="bold")
    match.append(diff.match_description(), style="not bold")
    parts.append(match)
    notes = []
    if diff.opts.where:
        notes.append(f"filtered with WHERE {diff.opts.where}")
    if diff.opts.atol or diff.opts.rtol:
        notes.append(f"numbers equal within atol={diff.opts.atol:g}, rtol={diff.opts.rtol:g}")
    if diff.opts.ignore:
        notes.append("ignoring " + ", ".join(diff.opts.ignore))
    if diff.opts.columns is not None:
        notes.append("comparing only " + ", ".join(diff.opts.columns))
    for n in notes:
        parts.append(Text("  " + n, style="dim"))

    rows = Table(box=None, show_header=False, pad_edge=False, padding=(0, 2))
    rows.add_column(style="bold")
    rows.add_column(justify="right")
    rows.add_column(justify="right", style="dim")
    rows.add_column()
    total = max(a.nrows, b.nrows, 1)
    for label, key, style in (
        ("unchanged", "same", "dim"),
        ("changed", "changed", "yellow"),
        ("added", "added", "green"),
        ("removed", "removed", "red"),
    ):
        n = diff.counts[key]
        base = b.nrows if key == "added" else a.nrows
        pct = f"{100 * n / base:.2f}%" if base else ""
        rows.add_row(Text(label, style=style), f"{n:,}", pct, Text(_bar(n, total), style=style))
    parts.append(rows)

    smallest = min(a.nrows, b.nrows)
    if not diff.positional and smallest and diff.matched < 0.5 * smallest:
        parts.append(
            Text(
                f"Only {diff.matched:,} rows matched on {', '.join(diff.keys)}. "
                "If that's the wrong key, choose one with --key.",
                style="yellow",
            )
        )
    parts.append(Text(""))

    removed = [c for c in diff.cols if c.kind == "removed"]
    added = [c for c in diff.cols if c.kind == "added"]
    retyped = [c for c in diff.cols if c.type_changed]
    parts.append(Text("Columns", style="bold"))
    if not (removed or added or retyped):
        parts.append(Text("  same columns, same types", style="dim"))
    for label, cols, style in (("removed", removed, "red"), ("added", added, "green")):
        if cols:
            t = Text(f"  {len(cols)} {label}: ", style=style)
            t.append(", ".join(c.name for c in cols[:40]) + (" …" if len(cols) > 40 else ""), style="not bold")
            parts.append(t)
    for c in retyped[:40]:
        t = Text("  type changed: ", style="yellow")
        t.append(c.name, style="bold")
        t.append(f"  {c.type_a} → {c.type_b}", style="dim")
        parts.append(t)

    changed = sorted((c for c in diff.cols if c.kind == "compared" and c.changed), key=lambda c: -c.changed)
    if changed:
        parts.append(Text(""))
        parts.append(Text("Changed values", style="bold"))
        tbl = Table(box=None, show_header=True, header_style="dim", pad_edge=False, padding=(0, 2))
        tbl.add_column("column")
        tbl.add_column("cells", justify="right")
        tbl.add_column("% rows", justify="right", style="dim")
        tbl.add_column("")
        most = changed[0].changed
        for c in changed[:top]:
            pct = 100 * c.changed / diff.matched if diff.matched else 0
            tbl.add_row(Text(c.name), f"{c.changed:,}", f"{pct:.2f}%", Text(_bar(c.changed, most, 24), style="yellow"))
        parts.append(tbl)
        if len(changed) > top:
            parts.append(Text(f"  … and {len(changed) - top} more columns (Columns tab)", style="dim"))

    t = diff.timings
    if t:
        parts.append(Text(""))
        parts.append(
            Text(
                f"Compared in {t['total']:.2f} s (read {t['read']:.2f} s · key {t['key']:.2f} s · "
                f"compare {t['compare']:.2f} s)",
                style="dim",
            )
        )
    return Group(*parts)


def row_table(diff: Diff, row: dict, only_changed: bool = False) -> Group:
    """The row detail: every field, old and new, side by side."""
    head = Text()
    head.append(
        *STATUS_CELLS[row["status"]][0][:1], style={"removed": "red", "added": "green"}.get(row["status"], "yellow")
    )
    if row["row_old"] is not None:
        head.append(f"   row {row['row_old']:,} of {diff.a.name}", style="dim")
    if row["row_new"] is not None:
        head.append(f"   row {row['row_new']:,} of {diff.b.name}", style="dim")
    tbl = Table(box=None, show_header=True, header_style="bold", pad_edge=False, padding=(0, 2), expand=True)
    tbl.add_column("column", ratio=1, overflow="fold")
    tbl.add_column("old", ratio=2, overflow="fold")
    tbl.add_column("new", ratio=2, overflow="fold")
    status = row["status"]
    for c, old, new, ne in row["fields"]:
        if only_changed and not ne and c.kind not in ("key",):
            continue
        name = Text(c.name, style="bold cyan" if c.kind == "key" else ("bold yellow" if ne else ""))
        if c.kind == "removed":
            name.append("  old only", style="dim red")
        elif c.kind == "added":
            name.append("  new only", style="dim green")
        if ne:
            a, b = fmt_pair(old, new)
            tbl.add_row(name, Text(a, style="red"), Text(b, style="bold green"))
            continue
        show_old = status != "added" and c.kind != "added"
        show_new = status != "removed" and c.kind != "removed"
        o = Text(fmt(old), style="red" if status == "removed" else "") if show_old else Text("")
        n = Text(fmt(new), style="green" if status == "added" else "") if show_new else Text("")
        if status == "changed" and c.kind == "compared":
            o.stylize("dim")
            n.stylize("dim")
        tbl.add_row(name, o, n)
    return Group(head, Text(""), tbl)
