"""The app, driven headlessly with Textual's pilot."""

import asyncio

import pandas as pd
import pytest

from ddiff.app import DiffApp
from ddiff.engine import Options
from ddiff.grid import Grid
from ddiff.screens import ColumnScreen, HelpScreen, PromptScreen, RowScreen, TextScreen

SIZE = (130, 36)


@pytest.fixture
def files(tmp_path):
    old = pd.DataFrame(
        {
            "id": range(200),
            "name": [f"n{i}" for i in range(200)],
            "price": [float(i) for i in range(200)],
            "same": 1,
            "gone": 0,
        }
    )
    new = old.drop(columns="gone").copy()
    new["added_col"] = "x"
    new.loc[new.id % 10 == 0, "price"] += 5
    new.loc[new.id % 25 == 0, "name"] = "renamed"
    new = pd.concat(
        [
            new[new.id != 7],
            pd.DataFrame({"id": [500], "name": ["new"], "price": [1.0], "same": [1], "added_col": ["y"]}),
        ]
    )
    a, b = tmp_path / "old.parquet", tmp_path / "new.csv"
    old.to_parquet(a, index=False)
    new.to_csv(b, index=False)
    return str(a), str(b)


async def settle(app, pilot):
    await pilot.pause(0.05)
    for _ in range(400):
        if (
            not app.busy
            and (app.diff is not None or app.failed)
            and not any(w.state.name in ("PENDING", "RUNNING") for w in app.workers)
        ):
            break
        await pilot.pause(0.05)
    await pilot.pause(0.05)


def run(files, steps, options=None):
    async def main():
        app = DiffApp(*files, options or Options())
        async with app.run_test(size=SIZE) as pilot:
            await settle(app, pilot)
            await steps(app, pilot)

    asyncio.run(main())


def render_all(grid: Grid):
    """Every visible line renders without error."""
    for y in range(grid.size.height):
        grid.render_line(y)


def test_opens_on_summary_and_tabs_work(files):
    async def steps(app, pilot):
        d = app.diff
        assert d.counts == {"removed": 1, "added": 1, "changed": 24, "same": 175}
        assert app.query_one("TabbedContent").active == "tab-summary"
        await pilot.press("3")
        rows = app.query_one("#rows", Grid)
        assert app.focused is rows and rows.nrows == 26
        render_all(rows)
        names = [c.name for c in rows.source.columns]
        assert names == ["status", "id", "name", "price", "gone", "added_col"]  # 'same' hidden
        await pilot.press("u")
        assert "same" in [c.name for c in rows.source.columns]
        await pilot.press("2")
        cols = app.query_one("#cols", Grid)
        assert app.focused is cols and cols.nrows == 6
        render_all(cols)
        assert d.stats is not None

    run(files, steps)


def test_status_filters_and_clear(files):
    async def steps(app, pilot):
        await pilot.press("3", "m")
        await settle(app, pilot)
        assert app.view.nrows == 2
        await pilot.press("r")
        await settle(app, pilot)
        assert app.view.nrows == 1
        sts = app.diff.fetch(app.view, 0, 10, ["__st"])
        assert sts == [("added",)]
        await pilot.press("x")
        await settle(app, pilot)
        assert app.view is app.diff.base and app.view.nrows == 26

    run(files, steps)


def test_column_filter_and_delta_sort(files):
    async def steps(app, pilot):
        await pilot.press("3")
        rows = app.query_one("#rows", Grid)
        price = [c.name for c in rows.source.columns].index("price")
        rows.move_to(col=price)
        await pilot.press("f")
        await settle(app, pilot)
        assert app.view.nrows == app.diff.col("price").changed == 20
        await pilot.press("d")
        await settle(app, pilot)
        assert app.sort[2] and rows.sort_mark == "Δ"
        render_all(rows)
        await pilot.press("f")  # again: clears the column filter
        await settle(app, pilot)
        assert app.col_filter is None and app.view.nrows == 26

    run(files, steps)


def test_sort_cycles(files):
    async def steps(app, pilot):
        await pilot.press("3")
        rows = app.query_one("#rows", Grid)
        rows.move_to(col=1)  # id
        await pilot.press("s")
        await settle(app, pilot)
        assert app.sort[1] is True
        await pilot.press("s")
        await settle(app, pilot)
        ids = [r[0] for r in app.diff.fetch(app.view, 0, 3, ["__k0"])]
        assert ids == sorted(ids, reverse=True) and ids[0] == 500
        await pilot.press("s")
        await settle(app, pilot)
        assert app.sort is None

    run(files, steps)


def test_row_screen(files):
    async def steps(app, pilot):
        await pilot.press("3", "enter")
        await settle(app, pilot)
        assert isinstance(app.screen, RowScreen)
        await pilot.press("down", "u", "escape")
        assert not isinstance(app.screen, RowScreen)

    run(files, steps)


def test_column_screen_and_filter_from_it(files):
    async def steps(app, pilot):
        await pilot.press("2")
        cols = app.query_one("#cols", Grid)
        cols.move_to(row=[c.name for c in cols.source.cols].index("price"))
        await pilot.press("enter")
        await settle(app, pilot)
        assert isinstance(app.screen, ColumnScreen)
        await pilot.pause(0.3)
        await pilot.press("f")
        await settle(app, pilot)
        assert app.query_one("TabbedContent").active == "tab-rows"
        assert app.view.nrows == 20

    run(files, steps)


def test_columns_tab_filter_and_sort(files):
    async def steps(app, pilot):
        await pilot.press("2")
        cols = app.query_one("#cols", Grid)
        cols.move_to(col=1)
        await pilot.press("s")
        assert [c.name for c in cols.source.cols][:4] == ["gone", "added_col", "price", "name"]
        await pilot.press("slash")
        await pilot.press(*"na")
        assert [c.name for c in cols.source.cols] == ["name"]

    run(files, steps)


def test_find_column(files):
    async def steps(app, pilot):
        await pilot.press("3", "slash")
        assert isinstance(app.screen, PromptScreen)
        await pilot.press(*"same", "enter")
        rows = app.query_one("#rows", Grid)
        assert rows.source.columns[rows.cursor_col].name == "same"  # shown the unchanged columns to find it

    run(files, steps)


def test_save(files, tmp_path):
    async def steps(app, pilot):
        await pilot.press("3", "m")
        await settle(app, pilot)
        await pilot.press("w")
        box = app.screen.query_one("Input")
        box.value = str(tmp_path / "saved.parquet")
        await pilot.press("enter")
        await settle(app, pilot)
        df = pd.read_parquet(tmp_path / "saved.parquet")
        assert set(df.status) == {"added", "removed"}

    run(files, steps)


def test_sql_and_help(files):
    async def steps(app, pilot):
        await pilot.press("S")
        assert isinstance(app.screen, TextScreen) and "CREATE TABLE d" in app.screen.text
        await pilot.press("escape", "question_mark")
        assert isinstance(app.screen, HelpScreen)

    run(files, steps)


def test_identical_files(tmp_path):
    p = tmp_path / "a.parquet"
    pd.DataFrame({"x": [1, 2]}).to_parquet(p)

    async def steps(app, pilot):
        assert app.diff.identical
        await pilot.press("3")
        rows = app.query_one("#rows", Grid)
        assert rows.nrows == 0
        render_all(rows)
        await pilot.press("enter", "s", "d", "f", "c")  # nothing to act on: no errors

    run((str(p), str(p)), steps)


def test_bad_file_shows_error(tmp_path):
    p = tmp_path / "a.csv"
    p.write_text("x\n1\n")

    async def steps(app, pilot):
        assert "Couldn't compare" in str(app.query_one("#summary").render())
        await pilot.press("3", "s", "w", "S")

    run((str(p), str(p)), steps, Options(key=["nope"]))


def test_markup_in_data_is_safe(tmp_path):
    old = pd.DataFrame({"id": [1, 2], "[b]x[/b]": ["[red]a", "[/]"]})
    new = old.copy()
    new.loc[0, "[b]x[/b]"] = "[bold]z"
    a, b = tmp_path / "a.parquet", tmp_path / "b.parquet"
    old.to_parquet(a)
    new.to_parquet(b)

    async def steps(app, pilot):
        await pilot.press("3")
        render_all(app.query_one("#rows", Grid))
        await pilot.press("enter")
        await pilot.press("escape", "2", "enter")
        await settle(app, pilot)
        await pilot.pause(0.3)

    run((str(a), str(b)), steps)
