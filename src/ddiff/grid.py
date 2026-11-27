"""A virtual grid (after dx's DataGrid): only the rows on screen are fetched
and formatted, in 64-row blocks, so a diff of any size scrolls instantly.

The grid knows nothing about diffs. A ``Source`` gives it columns, a row count
and blocks of cells; each cell is a tuple of ``(text, style)`` parts, so a
changed value can show ``old → new`` in two colours. The first ``frozen``
columns stay pinned at the left and the header at the top.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from rich.cells import cell_len, set_cell_size
from rich.segment import Segment
from rich.style import Style
from textual import events
from textual.binding import Binding
from textual.cache import LRUCache
from textual.geometry import Size
from textual.message import Message
from textual.scroll_view import ScrollView
from textual.strip import Strip

BLOCK = 64
HEADER = 2  # name line + type line
MAX_WIDTH = 48
MIN_WIDTH = 3

Part = tuple[str, str | None]
Cell = tuple[Part, ...]


@dataclass
class Column:
    name: str
    sub: str = ""  # second header line (type)
    right: bool = False  # right-align (numbers)
    style: str | None = None  # header style (e.g. "added" for new-only columns)


class Source(Protocol):
    columns: list[Column]
    nrows: int
    frozen: int

    def block(self, lo: int, hi: int) -> list[list[Cell]]: ...


class Grid(ScrollView, can_focus=True):
    COMPONENT_CLASSES = {
        "grid--header",
        "grid--sub",
        "grid--cursor",
        "grid--cursor-row",
        "grid--cursor-col",
        "grid--sep",
        "grid--null",
        "grid--dim",
        "grid--key",
        "grid--added",
        "grid--removed",
        "grid--changed",
        "grid--old",
        "grid--new",
        "grid--arrow",
    }

    DEFAULT_CSS = """
    Grid {
        overflow-x: hidden;
        overflow-y: auto;
        scrollbar-size-vertical: 1;
        background: $surface;
    }
    Grid > .grid--header { text-style: bold; color: $text; background: $panel; }
    Grid > .grid--sub { color: $text-muted; background: $panel; }
    Grid > .grid--cursor { background: $accent; color: $background; text-style: bold; }
    Grid:blur > .grid--cursor { background: $accent-darken-3; color: $text; }
    Grid > .grid--cursor-row { background: $panel; }
    Grid > .grid--cursor-col { color: $text-accent; text-style: bold underline; }
    Grid > .grid--sep { color: $panel-lighten-2; }
    Grid > .grid--null { color: $text-disabled; text-style: italic; }
    Grid > .grid--dim { color: $text-muted; }
    Grid > .grid--key { color: $text-accent; text-style: bold; }
    Grid > .grid--added { color: $text-success; }
    Grid > .grid--removed { color: $text-error; }
    Grid > .grid--changed { color: $text-warning; text-style: bold; }
    Grid > .grid--old { color: $text-error; }
    Grid > .grid--new { color: $text-success; text-style: bold; }
    Grid > .grid--arrow { color: $text-muted; }
    """

    BINDINGS = [
        Binding("up,k", "move(-1, 0)", "Up", show=False),
        Binding("down,j", "move(1, 0)", "Down", show=False),
        Binding("left,h", "move(0, -1)", "Left", show=False),
        Binding("right,l", "move(0, 1)", "Right", show=False),
        Binding("pageup,ctrl+b", "page(-1)", "Page up", show=False),
        Binding("pagedown,ctrl+f,space", "page(1)", "Page down", show=False),
        Binding("g,ctrl+home", "edge_row(0)", "Top", show=False),
        Binding("G,ctrl+end", "edge_row(1)", "Bottom", show=False),
        Binding("home,0", "edge_col(0)", "First column", show=False),
        Binding("end,dollar_sign", "edge_col(1)", "Last column", show=False),
        Binding("ctrl+left,H", "move(0, -10)", "10 columns left", show=False),
        Binding("ctrl+right,L", "move(0, 10)", "10 columns right", show=False),
        Binding("s", "sort", "Sort"),
        Binding("less_than_sign", "resize(-4)", "Narrower", show=False),
        Binding("greater_than_sign", "resize(4)", "Wider", show=False),
    ]

    class CursorMoved(Message):
        def __init__(self, grid: Grid, row: int, col: int) -> None:
            super().__init__()
            self.grid, self.row, self.col = grid, row, col

        @property
        def control(self):
            return self.grid

    class Selected(Message):
        def __init__(self, grid: Grid, row: int, col: int) -> None:
            super().__init__()
            self.grid, self.row, self.col = grid, row, col

        @property
        def control(self):
            return self.grid

    class SortRequested(Message):
        def __init__(self, grid: Grid, col: int) -> None:
            super().__init__()
            self.grid, self.col = grid, col

        @property
        def control(self):
            return self.grid

    def __init__(self, *, id: str | None = None, classes: str | None = None):
        super().__init__(id=id, classes=classes)
        self.source: Source | None = None
        self.cursor_row = 0
        self.cursor_col = 0
        self.col_offset = 0  # first scrolling (non-frozen) column shown
        self.sort_col: int | None = None
        self.sort_asc = True
        self.sort_mark: str | None = None  # overrides ▲/▼ (e.g. "Δ")
        self._styles: dict[str, Style] = {}
        self._reset()

    def _reset(self) -> None:
        self._blocks: LRUCache = LRUCache(64)
        self._widths: dict[int, int] = {}

    # ------------------------------------------------------------------ data

    def set_source(self, source: Source | None, *, keep_position: bool = False) -> None:
        old_cols = [c.name for c in self.source.columns] if self.source else None
        self.source = source
        self._reset()
        if source is None or not keep_position:
            self.cursor_row = self.cursor_col = self.col_offset = 0
            self.scroll_to(y=0, animate=False)
        elif old_cols is not None and old_cols != [c.name for c in source.columns]:
            name = old_cols[self.cursor_col] if self.cursor_col < len(old_cols) else None
            names = [c.name for c in source.columns]
            self.cursor_col = names.index(name) if name in names else 0
            self.col_offset = 0
        self._clamp()
        self._update_virtual_size()
        self._ensure_visible()
        self.refresh()
        self._post_cursor()

    def refresh_cells(self) -> None:
        """The source's values changed (e.g. stats arrived): re-fetch."""
        self._reset()
        self.refresh()

    @property
    def nrows(self) -> int:
        return self.source.nrows if self.source else 0

    @property
    def ncols(self) -> int:
        return len(self.source.columns) if self.source else 0

    @property
    def frozen(self) -> int:
        return min(self.source.frozen, self.ncols) if self.source else 0

    def _block(self, b: int) -> list[list[Cell]]:
        hit = self._blocks.get(b)
        if hit is None:
            lo, hi = b * BLOCK, min((b + 1) * BLOCK, self.nrows)
            hit = self.source.block(lo, hi) if hi > lo else []
            self._blocks[b] = hit
        return hit

    def cell(self, row: int, col: int) -> Cell:
        rows = self._block(row // BLOCK)
        i = row % BLOCK
        return rows[i][col] if i < len(rows) else (("", None),)

    def width_of(self, col: int) -> int:
        w = self._widths.get(col)
        if w is None:
            c = self.source.columns[col]
            w = max(cell_len(c.name) + (2 if col == self.sort_col else 0), min(cell_len(c.sub), 14), MIN_WIDTH)
            for r in range(min(self.nrows, 2 * BLOCK)):
                w = max(w, sum(cell_len(t) for t, _ in self.cell(r, col)))
                if w >= MAX_WIDTH:
                    break
            w = min(w, MAX_WIDTH)
            self._widths[col] = w
        return w

    # ---------------------------------------------------------------- layout

    def _update_virtual_size(self) -> None:
        self.virtual_size = Size(self.size.width, self.nrows + HEADER)

    def on_resize(self, event: events.Resize) -> None:
        self._update_virtual_size()
        self._ensure_visible()

    @property
    def body_height(self) -> int:
        return max(1, self.size.height - HEADER)

    def visible_cols(self) -> list[int]:
        """Frozen columns, then as many scrolling columns as fit."""
        if not self.source:
            return []
        cols = list(range(self.frozen))
        used = sum(self.width_of(c) + 1 for c in cols)
        avail = self.size.width - 1
        for c in range(max(self.col_offset, self.frozen), self.ncols):
            w = self.width_of(c) + 1
            if len(cols) > self.frozen and used + w > avail:
                break
            cols.append(c)
            used += w
        return cols

    def _clamp(self) -> None:
        self.cursor_row = max(0, min(self.cursor_row, self.nrows - 1)) if self.nrows else 0
        self.cursor_col = max(0, min(self.cursor_col, self.ncols - 1)) if self.ncols else 0
        self.col_offset = max(self.frozen, min(self.col_offset, max(self.frozen, self.ncols - 1)))

    def _ensure_visible(self) -> None:
        if not self.source or not self.size.width:
            return  # hidden (behind the loading indicator): on_resize runs this again
        top = round(self.scroll_y)
        if self.cursor_row < top:
            self.scroll_to(y=self.cursor_row, animate=False)
        elif self.cursor_row >= top + self.body_height:
            self.scroll_to(y=self.cursor_row - self.body_height + 1, animate=False)
        c = self.cursor_col
        if c >= self.frozen:
            if c < self.col_offset:
                self.col_offset = c
            else:
                while self.col_offset < c and c not in self.visible_cols():
                    self.col_offset += 1

    # --------------------------------------------------------------- render

    def notify_style_update(self) -> None:
        self._styles = {}
        super().notify_style_update()

    def _style(self, name: str | None) -> Style:
        if name is None:
            return Style()
        s = self._styles.get(name)
        if s is None:
            s = self._styles[name] = self.get_component_rich_style(f"grid--{name}", partial=True)
        return s

    def render_line(self, y: int) -> Strip:
        width = self.size.width
        base = self.rich_style
        if not self.source:
            return Strip.blank(width, base)
        cols = self.visible_cols()
        sep = Segment("│", base + self._style("sep"))
        segs: list[Segment] = []
        if y < HEADER:
            st = base + self._style("header" if y == 0 else "sub")
            for c in cols:
                column = self.source.columns[c]
                if y == 0:
                    text = column.name
                    if c == self.sort_col:
                        text = (self.sort_mark or ("▲" if self.sort_asc else "▼")) + " " + text
                else:
                    text = column.sub
                cst = st + self._style(column.style) if (y == 0 and column.style) else st
                if c == self.cursor_col:
                    cst += self._style("cursor-col")
                segs.append(Segment(_fit(text, self.width_of(c), column.right), cst))
                segs.append(sep if c == self.frozen - 1 else Segment(" ", st))
            return Strip(segs).crop_extend(0, width, st)

        row = round(self.scroll_y) + y - HEADER
        if row >= self.nrows:
            return Strip.blank(width, base)
        is_cur = row == self.cursor_row
        row_style = base + self._style("cursor-row") if is_cur else base
        cursor = self._style("cursor")
        for c in cols:
            column = self.source.columns[c]
            parts = _fit_parts(self.cell(row, c), self.width_of(c), column.right)
            for text, name in parts:
                st = row_style + self._style(name)
                if is_cur and c == self.cursor_col:
                    st += cursor
                segs.append(Segment(text, st))
            segs.append(sep if c == self.frozen - 1 else Segment(" ", row_style))
        return Strip(segs).crop_extend(0, width, row_style)

    # -------------------------------------------------------------- actions

    def _post_cursor(self) -> None:
        self.post_message(self.CursorMoved(self, self.cursor_row, self.cursor_col))

    def move_to(self, row: int | None = None, col: int | None = None) -> None:
        if row is not None:
            self.cursor_row = row
        if col is not None:
            self.cursor_col = col
        self._clamp()
        self._ensure_visible()
        self.refresh()
        self._post_cursor()

    def action_move(self, dr: int, dc: int) -> None:
        self.move_to(self.cursor_row + dr, self.cursor_col + dc)

    def action_page(self, direction: int) -> None:
        step = self.body_height
        self.scroll_to(y=self.scroll_y + direction * step, animate=False)
        self.move_to(self.cursor_row + direction * step)

    def action_edge_row(self, end: int) -> None:
        self.move_to(self.nrows - 1 if end else 0)

    def action_edge_col(self, end: int) -> None:
        if end:
            self.move_to(col=self.ncols - 1)
        else:
            self.col_offset = self.frozen
            self.move_to(col=0)

    def action_resize(self, delta: int) -> None:
        if not self.source:
            return
        c = self.cursor_col
        self._widths[c] = max(MIN_WIDTH, min(self.width_of(c) + delta, 400))
        self.refresh()

    def action_sort(self) -> None:
        if self.source and self.ncols:
            self.post_message(self.SortRequested(self, self.cursor_col))

    def show_sort(self, col: int | None, asc: bool = True, mark: str | None = None) -> None:
        for c in (self.sort_col, col):
            if c is not None:
                self._widths.pop(c, None)
        self.sort_col, self.sort_asc, self.sort_mark = col, asc, mark
        self.refresh()

    def key_enter(self) -> None:
        if self.nrows:
            self.post_message(self.Selected(self, self.cursor_row, self.cursor_col))

    def on_click(self, event: events.Click) -> None:
        if not self.source:
            return
        col, pos = None, 0
        for c in self.visible_cols():
            w = self.width_of(c) + 1
            if pos <= event.x < pos + w:
                col = c
                break
            pos += w
        if event.y < HEADER:
            if col is not None:
                self.move_to(col=col)
                self.action_sort()
            return
        row = round(self.scroll_y) + event.y - HEADER
        if row < self.nrows:
            if event.chain >= 2 and row == self.cursor_row and col == self.cursor_col:
                self.key_enter()
            self.move_to(row, col)


def _fit(text: str, width: int, right: bool) -> str:
    n = cell_len(text)
    if n > width:
        return set_cell_size(text, width - 1) + "…" if width > 1 else set_cell_size(text, width)
    pad = " " * (width - n)
    return pad + text if right else text + pad


def _fit_parts(parts: Cell, width: int, right: bool) -> list[Part]:
    """Pad or truncate styled parts to exactly ``width`` cells."""
    if len(parts) == 1:
        text, style = parts[0]
        return [(_fit(text, width, right), style)]
    total = sum(cell_len(t) for t, _ in parts)
    if total <= width:
        pad = (" " * (width - total), None)
        return [pad, *parts] if right else [*parts, pad]
    out: list[Part] = []
    room = width - 1
    last = None
    for text, style in parts:
        if room <= 0:
            break
        n = cell_len(text)
        out.append((text if n <= room else set_cell_size(text, room), style))
        room -= min(n, room)
        last = style
    out.append(("…", last))
    return out
