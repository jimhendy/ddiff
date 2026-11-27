"""Dialogs: row detail, column detail, the SQL, prompts and help."""

from __future__ import annotations

from rich.console import Group
from rich.table import Table
from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Input, Static

from .engine import Col, Diff, View, fmt, fmt_pair, short_number
from .views import row_table

DIALOG_CSS = """
{name} {{ align: center middle; }}
{name} > Vertical {{
    width: 90%; height: 90%; border: round $accent; background: $surface; padding: 0 1;
}}
{name} .title {{ text-style: bold; height: 1; margin-bottom: 1; }}
{name} .hint {{ color: $text-muted; height: 1; dock: bottom; }}
{name} VerticalScroll {{ height: 1fr; }}
"""


class _Dialog(ModalScreen):
    BINDINGS = [Binding("escape,q", "dismiss", "Close")]

    def action_dismiss(self, result=None) -> None:
        self.dismiss(result)


class RowScreen(_Dialog):
    """Every field of one differing row, old beside new."""

    DEFAULT_CSS = DIALOG_CSS.format(name="RowScreen")
    BINDINGS = [
        Binding("u", "toggle", "Only changed fields"),
        Binding("up,k", "step(-1)", "Previous row", show=False),
        Binding("down,j", "step(1)", "Next row", show=False),
    ]

    def __init__(self, diff: Diff, view: View, pos: int):
        super().__init__()
        self.diff, self.view, self.pos = diff, view, pos
        self.only_changed = False

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static("", classes="title", markup=False)
            with VerticalScroll():
                yield Static("", id="body")
            yield Static("↑ ↓ previous / next row · u only changed fields · Esc close", classes="hint")

    def on_mount(self) -> None:
        self._show()

    def _show(self) -> None:
        row = self.diff.row(self.view, self.pos)
        self.query_one(".title", Static).update(f"Row {self.pos + 1:,} of {self.view.nrows:,}")
        self.query_one("#body", Static).update(row_table(self.diff, row, self.only_changed))

    def action_toggle(self) -> None:
        self.only_changed = not self.only_changed
        self._show()

    def action_step(self, d: int) -> None:
        pos = max(0, min(self.view.nrows - 1, self.pos + d))
        if pos != self.pos:
            self.pos = pos
            self._show()


def _hbar(n: int, most: int, width: int, style: str) -> Text:
    if not most:
        return Text("")
    full = n / most * width
    s = "█" * int(full) + ("▌" if full - int(full) >= 0.5 else "")
    return Text(s or ("▏" if n else ""), style=style)


class ColumnScreen(_Dialog):
    """One column: its stats on both sides, the commonest changes and the distributions."""

    DEFAULT_CSS = DIALOG_CSS.format(name="ColumnScreen")
    BINDINGS = [Binding("f", "filter", "Rows where it changed")]

    def __init__(self, diff: Diff, col: Col):
        super().__init__()
        self.diff, self.col = diff, col

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(Text(f"Column {self.col.name}  ·  {self.col.type_text}"), classes="title")
            with VerticalScroll():
                yield Static("Working…", id="body")
            yield Static("f show the rows where it changed · Esc close", classes="hint")

    def on_mount(self) -> None:
        self.query_one("#body").loading = True
        self._load()

    @work(thread=True, exclusive=True)
    def _load(self) -> None:
        try:
            detail = self.diff.column_detail(self.col)
        except Exception as e:  # noqa: BLE001
            self.app.call_from_thread(self._failed, f"{type(e).__name__}: {e}")
            return
        self.app.call_from_thread(self._show, detail)

    def _failed(self, msg: str) -> None:
        body = self.query_one("#body", Static)
        body.loading = False
        body.update(Text(msg, style="red"))

    def _show(self, detail: dict) -> None:
        body = self.query_one("#body", Static)
        body.loading = False
        body.update(self._render_detail(detail))

    def _render_detail(self, detail: dict) -> Group:
        c, diff = self.col, self.diff
        parts = []
        what = {
            "key": "the key",
            "removed": f"only in {diff.a.name} (removed)",
            "added": f"only in {diff.b.name} (added)",
        }.get(c.kind)
        if what:
            parts.append(Text(f"This column is {what}.", style="bold"))
        elif c.changed:
            pct = 100 * c.changed / diff.matched if diff.matched else 0
            parts.append(
                Text(f"{c.changed:,} of {diff.matched:,} matched rows changed ({pct:.2f}%)", style="bold yellow")
            )
        else:
            parts.append(Text("No values changed in matched rows.", style="bold green"))
        if c.type_changed:
            parts.append(Text(f"Type changed: {c.type_a} → {c.type_b}", style="yellow"))
        parts.append(Text(""))

        stats = (diff.stats or {}).get(c.name)
        if stats:
            t = Table(box=None, header_style="bold", pad_edge=False, padding=(0, 2))
            t.add_column("")
            t.add_column("old", justify="right", style="red")
            t.add_column("new", justify="right", style="green")
            for key in ("nulls", "distinct", "min", "max", "mean"):
                old = stats.get("a", {}).get(key)
                new = stats.get("b", {}).get(key)
                t.add_row(
                    "distinct (approx.)" if key == "distinct" else key,
                    Text(short_number(old) if "a" in stats else ""),
                    Text(short_number(new) if "b" in stats else ""),
                )
            parts += [t, Text("")]

        if "delta" in detail and detail["delta"]["count"]:
            d = detail["delta"]
            parts.append(Text("Size of the changes (new − old)", style="bold"))
            t = Table(box=None, show_header=True, header_style="dim", pad_edge=False, padding=(0, 2))
            for k in ("min", "median", "mean", "max", "mean |Δ|"):
                t.add_column(k, justify="right")
            t.add_row(*(short_number(d[k]) for k in ("min", "median", "mean", "max", "abs_mean")))
            parts += [t, Text("")]

        if detail.get("changes"):
            parts.append(Text("Commonest changes", style="bold"))
            t = Table(box=None, show_header=True, header_style="dim", pad_edge=False, padding=(0, 2))
            t.add_column("old", style="red", overflow="fold")
            t.add_column("")
            t.add_column("new", style="green", overflow="fold")
            t.add_column("rows", justify="right")
            for old, new, n in detail["changes"]:
                a, b = fmt_pair(old, new)
                t.add_row(Text(a), Text("→", style="dim"), Text(b), f"{n:,}")
            parts += [t, Text("")]

        if "hist" in detail:
            h = detail["hist"]
            counts = h["counts"]
            n = len(next(iter(counts.values())))
            width = (h["hi"] - h["lo"]) / n
            most = max(max(v) for v in counts.values()) or 1
            parts.append(Text("Distribution", style="bold"))
            t = Table(box=None, show_header=True, header_style="dim", pad_edge=False, padding=(0, 1))
            t.add_column("from", justify="right", style="dim")
            t.add_column("old", justify="right")
            t.add_column("", min_width=22)
            t.add_column("new", justify="right")
            t.add_column("", min_width=22)
            for i in range(n):
                lo = h["lo"] + i * width
                oa = counts.get("a", [0] * n)[i]
                ob = counts.get("b", [0] * n)[i]
                t.add_row(
                    short_number(lo),
                    f"{oa:,}" if "a" in counts else "",
                    _hbar(oa, most, 22, "red"),
                    f"{ob:,}" if "b" in counts else "",
                    _hbar(ob, most, 22, "green"),
                )
            parts.append(t)
        elif detail.get("values"):
            parts.append(Text("Commonest values", style="bold"))
            vals = detail["values"]
            most = max(max(a, b) for _, a, b in vals) or 1
            t = Table(box=None, show_header=True, header_style="dim", pad_edge=False, padding=(0, 1))
            t.add_column("value", overflow="fold", max_width=40)
            t.add_column("old", justify="right")
            t.add_column("", min_width=20)
            t.add_column("new", justify="right")
            t.add_column("", min_width=20)
            for v, a, b in vals:
                style = "yellow" if a != b else ""
                t.add_row(
                    Text(fmt(v), style=style),
                    f"{a:,}",
                    _hbar(a, most, 20, "red"),
                    f"{b:,}",
                    _hbar(b, most, 20, "green"),
                )
            parts.append(t)
        return Group(*parts)

    def action_filter(self) -> None:
        if self.col.kind == "compared" and self.col.changed:
            self.dismiss("filter")
        else:
            self.notify("No changed values to show in this column", severity="warning")


class TextScreen(_Dialog):
    DEFAULT_CSS = DIALOG_CSS.format(name="TextScreen")
    BINDINGS = [Binding("c,y", "copy", "Copy")]

    def __init__(self, title: str, text: str):
        super().__init__()
        self.title_text, self.text = title, text

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(self.title_text, classes="title", markup=False)
            with VerticalScroll():
                yield Static(self.text, markup=False)
            yield Static("c copy to the clipboard · Esc close", classes="hint")

    def action_copy(self) -> None:
        self.app.copy_to_clipboard(self.text)
        self.notify("Copied")


class PromptScreen(ModalScreen):
    DEFAULT_CSS = """
    PromptScreen { align: center middle; }
    PromptScreen > Vertical { width: 70; height: auto; border: round $accent; background: $surface; padding: 0 1; }
    PromptScreen .title { text-style: bold; margin-bottom: 1; }
    PromptScreen .hint { color: $text-muted; }
    """
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, title: str, value: str = "", placeholder: str = "", hint: str = ""):
        super().__init__()
        self.title_text, self.value, self.placeholder, self.hint = title, value, placeholder, hint

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(self.title_text, classes="title", markup=False)
            yield Input(self.value, placeholder=self.placeholder)
            if self.hint:
                yield Static(self.hint, classes="hint", markup=False)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip() or None)

    def action_cancel(self) -> None:
        self.dismiss(None)


HELP = [
    ("1 2 3", "Summary · Columns · Rows"),
    ("arrows / hjkl", "move (PgUp PgDn · g G top / bottom · Home End first / last column)"),
    ("Enter", "the row, old beside new (Rows) · column details (Columns)"),
    ("c", "column details: stats, commonest changes, distributions"),
    ("s", "sort by the cursor column: ascending → descending → off"),
    ("d", "sort by the size of the change (numbers), biggest first"),
    ("f", "only rows where the cursor column changed (again to clear)"),
    ("a / r / m", "show or hide added · removed · modified rows (also + - ~)"),
    ("u", "show the columns with no changes too"),
    ("x", "clear filters and sorting"),
    ("/", "find a column"),
    ("w", "save the rows on show (parquet, csv, tsv, json, jsonl, xlsx)"),
    ("D", "open the rows on show in dx"),
    ("S", "the SQL behind the diff"),
    ("< >", "narrower / wider column"),
    ("ctrl+p", "command palette and themes"),
    ("q", "quit"),
]


class HelpScreen(_Dialog):
    DEFAULT_CSS = DIALOG_CSS.format(name="HelpScreen")

    def compose(self) -> ComposeResult:
        t = Table(box=None, show_header=False, pad_edge=False, padding=(0, 2))
        t.add_column(style="bold cyan")
        t.add_column()
        for k, v in HELP:
            t.add_row(Text(k), Text(v))
        with Vertical():
            yield Static("ddiff keys", classes="title")
            with VerticalScroll():
                yield Static(t)
            yield Static("Esc close", classes="hint")
