"""ddiff: what changed between two data files, in your terminal.

ddiff old.parquet new.parquet            # explore the differences
ddiff old.csv new.csv -k id              # match rows on id
ddiff a.parquet b.parquet --summary      # print a summary; exit 1 if they differ
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys

from rich.console import Console
from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.widgets import Footer, Input, Static, TabbedContent, TabPane

from . import __version__
from .engine import STATUSES, Col, Diff, DiffError, Options, View
from .grid import Grid
from .screens import ColumnScreen, HelpScreen, PromptScreen, RowScreen, TextScreen
from .views import ColumnsSource, RowsSource, summary

TAB_FOCUS = {"tab-summary": "#summary-scroll", "tab-columns": "#cols", "tab-rows": "#rows"}


class DiffApp(App):
    TITLE = "ddiff"
    CSS = """
    Screen { layout: vertical; }
    #status { height: 1; background: $panel; color: $text; padding: 0 1; }
    #status #files { width: 1fr; }
    #status #pos { width: auto; color: $text-muted; }
    TabbedContent { height: 1fr; }
    TabPane { padding: 0; }
    #summary { padding: 1 2; }
    #filterbar { height: 1; background: $panel; padding: 0 1; }
    #cols-filter { dock: top; background: $panel; margin-bottom: 1; }
    """

    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("1", "tab('tab-summary')", "Summary", show=False),
        Binding("2", "tab('tab-columns')", "Columns", show=False),
        Binding("3", "tab('tab-rows')", "Rows", show=False),
        Binding("c", "column", "Column"),
        Binding("f", "filter_column", "Only this column"),
        Binding("d", "sort_delta", "Biggest Δ"),
        Binding("a,plus", "toggle_status('added')", "Added", show=False),
        Binding("r,minus", "toggle_status('removed')", "Removed", show=False),
        Binding("m,tilde", "toggle_status('changed')", "Modified", show=False),
        Binding("u", "toggle_unchanged", "Unchanged cols", show=False),
        Binding("x", "clear", "Clear", show=False),
        Binding("slash", "find_column", "Find column", show=False),
        Binding("w", "save", "Save"),
        Binding("D", "open_dx", "dx", show=False),
        Binding("S", "sql", "SQL"),
        Binding("question_mark", "help", "Help"),
    ]

    def __init__(self, old: str, new: str, options: Options | None = None):
        super().__init__()
        self.old, self.new, self.options = old, new, options or Options()
        self.diff: Diff | None = None
        self.view: View | None = None
        self.statuses = frozenset(STATUSES)
        self.col_filter: int | None = None
        self.sort: tuple | None = None  # (item, asc, delta)
        self.show_unchanged = False
        self.busy = True
        self.failed = False
        self._pending = False  # a filter / sort changed while a view was being built
        self.col_order: list[Col] = []
        self.col_sort: tuple[int, bool] | None = None

    @property
    def loaded(self) -> bool:
        """The diff is there (a view may still be building: filters and sorts queue up)."""
        return self.diff is not None and self.view is not None

    @property
    def ready(self) -> bool:
        return self.diff is not None and self.view is not None and not self.busy

    # ------------------------------------------------------------- layout

    def compose(self) -> ComposeResult:
        with Horizontal(id="status"):
            yield Static(
                f"ddiff · {os.path.basename(self.old)} → {os.path.basename(self.new)}", id="files", markup=False
            )
            yield Static("", id="pos", markup=False)
        with TabbedContent(initial="tab-summary"):
            with TabPane("Summary [dim]1[/]", id="tab-summary"):
                with VerticalScroll(id="summary-scroll"):
                    yield Static("", id="summary")
            with TabPane("Columns [dim]2[/]", id="tab-columns"):
                yield Input(
                    placeholder="filter columns by name…  (Enter: details · s: sort · f: show its rows)",
                    id="cols-filter",
                    compact=True,
                )
                yield Grid(id="cols")
            with TabPane("Rows [dim]3[/]", id="tab-rows"):
                yield Static("", id="filterbar")
                yield Grid(id="rows")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one(TabbedContent).loading = True
        self._compute()

    def on_unmount(self) -> None:
        if self.diff is not None:
            self.diff.close()

    # ----------------------------------------------------------- computing

    @work(thread=True, exclusive=True, group="diff")
    def _compute(self) -> None:
        diff = None
        try:
            diff = Diff(
                self.old, self.new, self.options, progress=lambda msg: self.call_from_thread(self._progress, msg)
            )
            diff.run()
        except Exception as e:  # noqa: BLE001
            if diff is not None:
                diff.close()
            msg = str(e) if isinstance(e, DiffError) else f"{type(e).__name__}: {e}"
            self.call_from_thread(self._failed, msg)
            return
        self.call_from_thread(self._diff_ready, diff)
        try:
            diff.column_stats()
        except Exception as e:  # noqa: BLE001
            self.call_from_thread(self.notify, f"Couldn't compute column stats: {e}", severity="warning", markup=False)
            return
        self.call_from_thread(self._stats_ready)

    def _progress(self, msg: str) -> None:
        self.query_one("#pos", Static).update(msg)

    def _failed(self, msg: str) -> None:
        self.busy = False
        self.failed = True
        self.query_one(TabbedContent).loading = False
        self.query_one("#summary", Static).update(Text(f"Couldn't compare the files:\n\n{msg}", style="red"))
        self.query_one("#pos", Static).update("failed")

    def _diff_ready(self, diff: Diff) -> None:
        d = self.diff = diff
        self.busy = False
        self.query_one(TabbedContent).loading = False
        how = "by row position" if d.positional else f"on {', '.join(d.keys)}"
        self.query_one("#files", Static).update(
            Text.assemble("ddiff · ", (d.a.name, "red"), " → ", (d.b.name, "green"), f" · {how}")
        )
        self.query_one("#summary", Static).update(summary(d))
        self.col_order = list(d.cols)
        self._set_cols()
        self.view = d.base
        self._set_rows()
        self._focus_tab()
        self._update_pos()

    def _stats_ready(self) -> None:
        self.query_one("#cols", Grid).refresh_cells()
        if self.col_sort:
            self._sort_cols(*self.col_sort)

    # ------------------------------------------------------------- Columns

    def _set_cols(self, keep: bool = False) -> None:
        text = self.query_one("#cols-filter", Input).value.strip().lower()
        cols = [c for c in self.col_order if text in c.name.lower()] if text else self.col_order
        self.query_one("#cols", Grid).set_source(ColumnsSource(self.diff, cols), keep_position=keep)

    @on(Input.Changed, "#cols-filter")
    def _cols_filter(self) -> None:
        if self.diff:
            self._set_cols()

    @on(Input.Submitted, "#cols-filter")
    def _cols_filter_done(self) -> None:
        self.query_one("#cols", Grid).focus()

    def _sort_cols(self, i: int, asc: bool) -> None:
        src = ColumnsSource(self.diff, self.diff.cols)

        def key(c):
            v = src.value(c, i)
            return (v is None, v if v is not None else 0) if not isinstance(v, str) else (False, v)

        try:
            ordered = sorted(self.diff.cols, key=key, reverse=not asc)
        except TypeError:  # mixed types (e.g. min of text and numbers): compare as text
            ordered = sorted(self.diff.cols, key=lambda c: str(src.value(c, i)), reverse=not asc)
        if not asc:  # keep missing values last
            ordered = [c for c in ordered if src.value(c, i) is not None] + [
                c for c in ordered if src.value(c, i) is None
            ]
        self.col_order = ordered
        self._set_cols(keep=True)
        self.query_one("#cols", Grid).show_sort(i, asc)

    def _cursor_col(self) -> Col | None:
        """The diff column under the cursor (Rows or Columns tab)."""
        tab = self.query_one(TabbedContent).active
        if tab == "tab-columns":
            g = self.query_one("#cols", Grid)
            if g.source and g.nrows:
                return g.source.cols[g.cursor_row]
        elif tab == "tab-rows":
            g = self.query_one("#rows", Grid)
            if g.source:
                it = g.source.item(g.cursor_col)
                return it if isinstance(it, Col) else None
        return None

    # ---------------------------------------------------------------- Rows

    def _set_rows(self, keep: bool = False) -> None:
        grid = self.query_one("#rows", Grid)
        grid.set_source(RowsSource(self.diff, self.view, self.show_unchanged), keep_position=keep)
        if self.sort:
            item, asc, delta = self.sort
            items = grid.source.items
            grid.show_sort(items.index(item) if item in items else None, asc, "Δ" if delta else None)
        else:
            grid.show_sort(None)
        self._update_filterbar()

    def _rebuild_view(self) -> None:
        d = self.diff
        if d is None or self.view is None:
            return
        if self.busy:
            self._pending = True
            return
        order = None
        if self.sort:
            item, asc, delta = self.sort
            order = d.sort_sql(item, asc, delta)
        self.busy = True
        self.query_one("#rows", Grid).loading = True
        self._make_view(self.statuses, self.col_filter, order)

    @work(thread=True, exclusive=True, group="view")
    def _make_view(self, statuses, column, order) -> None:
        try:
            view = self.diff.make_view(statuses, column, order)
        except Exception as e:  # noqa: BLE001
            self.call_from_thread(self._view_failed, str(e))
            return
        self.call_from_thread(self._view_ready, view)

    def _view_failed(self, msg: str) -> None:
        self.busy = False
        self._pending = False
        self.query_one("#rows", Grid).loading = False
        self.notify(msg, severity="error", markup=False)

    def _view_ready(self, view: View) -> None:
        self.busy = False
        old, self.view = self.view, view
        if old is not view:
            self.diff.drop_view(old)
        grid = self.query_one("#rows", Grid)
        grid.loading = False
        self._set_rows(keep=True)
        grid.move_to(row=0)
        grid.focus()
        self._update_pos()
        if self._pending:
            self._pending = False
            self._rebuild_view()

    def _update_filterbar(self) -> None:
        d = self.diff
        t = Text()
        t.append(f"{self.view.nrows:,} rows", style="bold")
        t.append(" of ", style="dim")
        t.append(f"{d.n_diff:,} differing  ")
        for st, label, sym, style in (
            ("added", "added", "+", "green"),
            ("removed", "removed", "−", "red"),
            ("changed", "modified", "~", "yellow"),
        ):
            on_ = st in self.statuses
            t.append(f" {sym} {label} {d.counts[st]:,} ", style=f"bold {style}" if on_ else "dim strike")
        if self.col_filter is not None:
            t.append("  · only where ", style="dim")
            t.append(d.compared(self.col_filter).name, style="bold yellow")
            t.append(" changed", style="dim")
        if self.sort:
            item, asc, delta = self.sort
            name = item if isinstance(item, str) else item.name
            t.append("  · sorted by ", style="dim")
            t.append(("|Δ| " if delta else "") + name + (" ↑" if asc else " ↓"), style="bold")
        hidden = sum(1 for c in d.cols if c.kind == "compared" and not c.changed)
        if hidden and not self.show_unchanged:
            t.append(f"  · {hidden:,} unchanged columns hidden (u)", style="dim")
        self.query_one("#filterbar", Static).update(t)

    # ------------------------------------------------------------- events

    @on(Grid.CursorMoved)
    def _moved(self) -> None:
        self._update_pos()

    @on(TabbedContent.TabActivated)
    def _tab_changed(self) -> None:
        self._focus_tab()
        self._update_pos()

    def _focus_tab(self) -> None:
        tab = self.query_one(TabbedContent).active
        if tab in TAB_FOCUS:
            self.query_one(TAB_FOCUS[tab]).focus()

    def _update_pos(self) -> None:
        if not self.ready:
            return
        tab = self.query_one(TabbedContent).active
        text = ""
        if tab == "tab-rows":
            g = self.query_one("#rows", Grid)
            if g.nrows:
                text = f"row {g.cursor_row + 1:,} of {g.nrows:,} · column {g.cursor_col + 1:,} of {g.ncols:,}"
            else:
                text = "no rows to show"
        elif tab == "tab-columns":
            g = self.query_one("#cols", Grid)
            text = f"column {g.cursor_row + 1:,} of {g.nrows:,}" if g.nrows else "no columns match"
        self.query_one("#pos", Static).update(text)

    @on(Grid.Selected, "#rows")
    def _row_selected(self, event: Grid.Selected) -> None:
        self.push_screen(RowScreen(self.diff, self.view, event.row))

    @on(Grid.Selected, "#cols")
    def _col_selected(self) -> None:
        self.action_column()

    @on(Grid.SortRequested, "#rows")
    def _sort_rows(self, event: Grid.SortRequested) -> None:
        item = event.grid.source.item(event.col)
        if self.sort and self.sort[0] == item and not self.sort[2]:
            self.sort = (item, False, False) if self.sort[1] else None
        else:
            self.sort = (item, True, False)
        self._rebuild_view()

    @on(Grid.SortRequested, "#cols")
    def _sort_cols_requested(self, event: Grid.SortRequested) -> None:
        if self.col_sort and self.col_sort[0] == event.col:
            if self.col_sort[1]:
                self.col_sort = (event.col, False)
            else:
                self.col_sort = None
                self.col_order = list(self.diff.cols)
                self._set_cols(keep=True)
                event.grid.show_sort(None)
                return
        else:
            self.col_sort = (event.col, event.col in (0, 2))  # names ascending, numbers biggest first
        self._sort_cols(*self.col_sort)

    # ------------------------------------------------------------- actions

    def action_tab(self, tab: str) -> None:
        self.query_one(TabbedContent).active = tab
        self._focus_tab()

    def _after_dialog(self, tab: str, then, *args) -> None:
        """Switch to ``tab`` once a dialog has closed, then run ``then(*args)``.

        TabbedContent follows focus, and when a dialog closes the main screen re-focuses
        whatever it had focused before, pulling that tab back to the front. So the main
        screen's focus moves to the new tab's widget first (the dialog may still be on top,
        so query the main screen, not the active one)."""
        main = self.screen_stack[0]
        main.set_focus(main.query_one(TAB_FOCUS[tab]))
        self.call_after_refresh(then, *args)

    def action_column(self) -> None:
        if not self.ready:
            return
        col = self._cursor_col()
        if col is None:
            self.notify("Put the cursor on a column first", severity="warning")
            return

        def done(result):
            if result == "filter":
                self._after_dialog("tab-rows", self._filter_on, col)

        self.push_screen(ColumnScreen(self.diff, col), done)

    def _filter_on(self, col: Col) -> None:
        self.col_filter = col.index
        self.action_tab("tab-rows")
        self._rebuild_view()

    def action_filter_column(self) -> None:
        if not self.loaded:
            return
        if self.col_filter is not None and self.query_one(TabbedContent).active == "tab-rows":
            self.col_filter = None
            self._rebuild_view()
            return
        col = self._cursor_col()
        if col is None or col.kind != "compared" or not col.changed:
            self.notify("No values changed in this column", severity="warning")
            return
        self._filter_on(col)

    def action_sort_delta(self) -> None:
        if not self.loaded or self.query_one(TabbedContent).active != "tab-rows":
            return
        col = self._cursor_col()
        if col is None or col.kind != "compared" or not col.numeric:
            self.notify("Sorting by the size of a change needs a numeric column", severity="warning")
            return
        if self.sort and self.sort[0] is col and self.sort[2]:
            self.sort = None
        else:
            self.sort = (col, False, True)
        self._rebuild_view()

    def action_toggle_status(self, status: str) -> None:
        if not self.loaded:
            return
        self.statuses = self.statuses ^ {status}
        self.action_tab("tab-rows")
        self._rebuild_view()

    def action_toggle_unchanged(self) -> None:
        if not self.ready:
            return
        self.show_unchanged = not self.show_unchanged
        self._set_rows(keep=True)

    def action_clear(self) -> None:
        if not self.loaded:
            return
        self.statuses, self.col_filter, self.sort = frozenset(STATUSES), None, None
        self._rebuild_view()

    def action_find_column(self) -> None:
        if not self.ready:
            return
        tab = self.query_one(TabbedContent).active
        if tab == "tab-columns":
            self.query_one("#cols-filter", Input).focus()
            return

        def done(text):
            if text:
                self._after_dialog("tab-rows", self._find_column, text)

        self.push_screen(PromptScreen("Find a column", placeholder="name or part of one"), done)

    def _find_column(self, text: str) -> None:
        self.action_tab("tab-rows")
        g = self.query_one("#rows", Grid)
        names = [c.name.lower() for c in g.source.columns]
        t = text.lower()
        hits = [i for i, n in enumerate(names) if n == t] or [i for i, n in enumerate(names) if t in n]
        if hits:
            g.move_to(col=hits[0])
            return
        hidden = [c for c in self.diff.cols if t in c.name.lower()]
        if hidden and not self.show_unchanged:
            self.show_unchanged = True
            self._set_rows(keep=True)
            self._find_column(text)
        else:
            self.notify(f"No column matches {text!r}", severity="warning", markup=False)

    def action_save(self) -> None:
        if not self.ready:
            return

        def done(path):
            if path:
                self._save(path, self.view)

        self.push_screen(
            PromptScreen(
                f"Save the {self.view.nrows:,} rows on show",
                "ddiff.parquet",
                hint="parquet, csv, tsv, json, jsonl or xlsx. Columns: status, key, row_old, row_new, then "
                "<column>_old and <column>_new for every changed column.",
            ),
            done,
        )

    @work(thread=True, group="save")
    def _save(self, path: str, view: View) -> None:
        try:
            n = self.diff.save(path, view)
        except Exception as e:  # noqa: BLE001
            self.call_from_thread(self.notify, f"Couldn't save: {e}", severity="error", markup=False)
            return
        self.call_from_thread(self.notify, f"Saved {n:,} rows to {path}", markup=False)

    def action_open_dx(self) -> None:
        if not self.ready:
            return
        dx = shutil.which("dx")
        if dx is None:
            self.notify(
                "dx isn't installed: uv tool install git+https://github.com/jimhendy/dx",
                severity="warning",
                markup=False,
                timeout=8,
            )
            return
        path = os.path.join(self.diff._dir, "view.parquet")
        try:
            self.diff.save(path, self.view)
        except Exception as e:  # noqa: BLE001
            self.notify(f"Couldn't export the rows: {e}", severity="error", markup=False)
            return
        with self.suspend():
            subprocess.run([dx, path, "-y"], check=False)

    def action_sql(self) -> None:
        if not self.ready:
            return
        self.push_screen(TextScreen("The SQL behind this diff (DuckDB)", self.diff.sql_script()))

    def action_help(self) -> None:
        self.push_screen(HelpScreen())


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _names(values: list[str] | None) -> list[str] | None:
    if not values:
        return None
    out = []
    for v in values:
        out += [n.strip() for n in v.split(",") if n.strip()]
    return out


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="ddiff",
        description="See what changed between two data files: parquet, CSV, TSV, JSON, JSON lines, Excel, "
        "Arrow. Any size: DuckDB does the comparing.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""examples:
  ddiff old.parquet new.parquet            explore the differences
  ddiff old.csv new.csv -k id              match rows on the id column
  ddiff a.parquet b.parquet -k date,ticker a key of two columns
  ddiff a.xlsx::Sheet1 b.xlsx::Sheet1      Excel sheets
  ddiff a.parquet b.parquet --atol 1e-9    numbers this close are equal
  ddiff a.parquet b.parquet -w "region = 'EU'"
  ddiff a.parquet b.parquet --summary      print a summary (exit 0 same, 1 different, 2 error)
  ddiff a.parquet b.parquet -o diff.parquet   save the differences and exit
""",
    )
    p.add_argument("old", help="the old file (FILE::SHEET for an Excel sheet)")
    p.add_argument("new", help="the new file")
    p.add_argument(
        "-k",
        "--key",
        action="append",
        metavar="COLS",
        help="column(s) that identify a row, comma separated (default: a column unique in both "
        "files, else row position)",
    )
    p.add_argument("-c", "--columns", action="append", metavar="COLS", help="compare only these columns")
    p.add_argument("-i", "--ignore", action="append", metavar="COLS", help="don't compare these columns")
    p.add_argument("-w", "--where", metavar="SQL", help="compare only rows matching this SQL filter (both files)")
    p.add_argument("--atol", type=float, default=0.0, help="absolute tolerance for numbers")
    p.add_argument("--rtol", type=float, default=0.0, help="relative tolerance for numbers")
    p.add_argument("-s", "--summary", action="store_true", help="print a summary instead of opening the app")
    p.add_argument("--json", action="store_true", help="print the summary as JSON")
    p.add_argument("-o", "--output", metavar="FILE", help="save the differing rows to FILE and exit")
    p.add_argument("--tmp", metavar="DIR", help="where to keep the working database (default: system temp)")
    p.add_argument("-V", "--version", action="version", version=f"ddiff {__version__}")
    return p


def options_from(args) -> Options:
    return Options(
        key=_names(args.key),
        columns=_names(args.columns),
        ignore=_names(args.ignore) or [],
        where=args.where,
        atol=args.atol,
        rtol=args.rtol,
        tmp_dir=args.tmp,
    )


def _safe_streams() -> None:
    """Never crash printing →, ✓, █… to a stream that can't encode them (a Windows pipe is cp1252)."""
    for stream in (sys.stdout, sys.stderr):
        encoding = (getattr(stream, "encoding", None) or "").lower().replace("-", "")
        if encoding != "utf8" and hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    opts = options_from(args)
    if args.summary or args.json or args.output:
        _safe_streams()
        err = Console(stderr=True)
        try:
            progress = (
                (lambda m: None)
                if args.json or not sys.stderr.isatty()
                else (lambda m: err.print(Text(m, style="dim")))
            )
            with Diff(args.old, args.new, opts, progress=progress) as d:
                d.run()
                if args.output:
                    n = d.save(args.output)
                    err.print(Text(f"Saved {n:,} differing rows to {args.output}"))
                if args.json:
                    import json

                    print(json.dumps(d.to_dict(), indent=2))
                elif args.summary:
                    Console().print(summary(d))
                code = 0 if d.identical else 1
        except DiffError as e:
            err.print(Text(f"ddiff: {e}", style="red"))
            code = 2
        sys.exit(code)
    for path in (args.old, args.new):
        from .engine import split_spec

        if not os.path.isfile(split_spec(path)[0]):
            print(f"ddiff: no such file: {path}", file=sys.stderr)
            sys.exit(2)
    DiffApp(args.old, args.new, opts).run()
    return 0


if __name__ == "__main__":
    main()
