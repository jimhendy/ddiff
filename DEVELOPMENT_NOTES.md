# Development notes

How ddiff works, the decisions behind it, and the problems hit while building
it. Read this before making big changes.

## Layout

| Path | What |
|---|---|
| `src/ddiff/engine.py` | The diff: reading, key choice, the join, views, stats, column detail, save, SQL script, value formatting. No Textual. |
| `src/ddiff/grid.py` | `Grid`, a virtual table (Line API `ScrollView`) after dx's `DataGrid`, over a generic `Source`. |
| `src/ddiff/views.py` | Grid sources for the Rows and Columns tabs, and the Rich summary (also printed by `--summary`). |
| `src/ddiff/screens.py` | Dialogs: row detail, column detail, SQL, prompts, help. |
| `src/ddiff/app.py` | The app, its keys and the CLI. |
| `tests/test_engine.py` | Engine and CLI tests. |
| `tests/test_tui.py` | App tests through Textual's pilot. |
| `tools/make_demo_data.py`, `tools/screenshots.py` | The 10 M row demo files and the README screenshots. |

## How a diff runs

1. Each file is loaded into `a_data` / `b_data` in a temporary **on-disk** DuckDB
   database (`tempfile.mkdtemp`, removed on close), so diffs can be bigger than RAM.
   `a` and `b` are views adding the file row number (`rowid + 1`) and any `--where`.
2. **Key**: `--key`, or the first column unique in both files. Candidates are
   non-float, non-nested, non-boolean shared columns, id-like names first. They
   are pre-filtered with `approx_count_distinct` and then confirmed with an exact
   `count(DISTINCT)`. With no key, rows are matched by position.
3. **Join**: `a FULL OUTER JOIN b`. Keys use `IS NOT DISTINCT FROM`, so NULL keys
   match, and are cast to text if their types differ. Duplicate keys get an
   occurrence number (`row_number() OVER (PARTITION BY key ORDER BY row)`), so
   the n-th copy pairs with the n-th copy.
4. Only differing rows are stored, in `d`, with positional column names (`__a3`,
   `__b3`, `__ne3`). These keep any user column name safe: quotes, `[/]`, `__rid`.
   Unchanged rows are counted (`same = rows_a − removed − changed`), never stored.
5. **Views** (filters and sorts) are new tables with a dense `__pos`. A block of
   rows is `WHERE __pos BETWEEN …`, which DuckDB's zone maps make cheap at any depth.

## Decisions

- **DuckDB does everything; pandas only reads Excel.** A diff is a join plus
  aggregates, which is exactly what DuckDB is good at, and it spills to disk.
- **The grid takes a generic source.** dx's `DataGrid` is tied to a pandas
  frame. ddiff's rows live in DuckDB, so `Grid` asks a `Source` for 64-row blocks
  of cells. Each cell is a tuple of `(text, style)` parts, so `old → new` gets two
  colours. If dx and ddiff share a library one day, this grid is the one to share.
- **Values are shown exactly.** Floats use `repr` (shortest round-trip), so
  `0.1 + 0.2` doesn't look like `0.3`. NULL is `∅` and `""` is shown as `""`.
  Changes that are invisible as text (`"b"` → `"b "`, `"1"` → `1`) are shown quoted.
- **Tolerance only applies to non-integer numbers**:
  `|a − b| ≤ atol + rtol·|b|`, numpy's `isclose` rule. NULL is never close to a number.
- **Column stats use `approx_count_distinct`.** It is about 10% low at 10 M rows,
  so the header says `≈distinct`, and differences under 3% aren't highlighted.
  Exact counts for every column of a wide file would take too long.
- **Exit codes follow `diff`**: 0 same, 1 different (including schema-only
  differences), 2 trouble.

## Problems hit

- **`row_number() OVER ()` serialises the read.** On 10 M rows it took 7.2 s per
  file on disk, against 1.6 s for a plain parallel `CREATE TABLE AS`. With
  `preserve_insertion_order` (the default), the table's `rowid` is the file row,
  so `a` is a view over `a_data` adding `rowid + 1`. CSV went from 25 s to 9 s
  and parquet from 16 s to 6 s. Parquet's `file_row_number` was as fast, but
  only works for parquet.
- **`approx_count_distinct` undercounts by about 10%** (9.0 M for 10 M unique
  ids). A 0.95 cut-off rejected the real key, and `ts` was chosen instead. The
  pre-filter is now 0.75, and the exact count decides.
- **Textual name clashes.** `App._ready` and `Screen._render` are Textual
  internals. Defining them breaks startup in confusing ways. A widget id
  shared by a `TabPane` and a widget inside it (`#summary`) fails too. Tab panes
  are `tab-*`.
- **`TabbedContent` follows focus** (as in dx). When a modal closes, the main
  screen re-focuses the widget that had focus, which pulls its tab back to the
  front. The order of that and the dialog's callback depends on timing:
  `call_after_refresh` alone failed 17 times in 20 on one CPU core
  (`taskset -c 0`), and on CI's Python 3.11 runner. `_after_dialog` sets the
  *main screen's* focus to the new tab's widget first, so the refocus lands
  there. Test focus changes under `taskset -c 0`.
- **Keys pressed while a view is building.** A filter or sort pressed mid-build
  used to change the state but never re-run the query, so the screen and status
  bar disagreed. Now they set `_pending`, and the view is rebuilt when the
  current build finishes.
- **The `UNION ALL` in the demo generator widened `qty` to DOUBLE**, which looked
  like a real type change. Cast both sides explicitly when making test data.
- **duckdb 2.x wheels need AVX2**, so `duckdb<2` is pinned, as in dx.

## Testing

- `tests/test_tui.py` drives the app headlessly. `settle()` waits for `app.busy`
  and all workers. The diff worker keeps running for the column stats after
  the diff is ready.
- Render every visible line (`render_all`) after layout changes. Width and
  styling bugs only show up in `render_line`.
- To check the look, `app.save_screenshot()` gives an SVG, and headless Chrome
  turns it into a PNG (`tools/screenshots.py`).

## Ideas not done yet

- HDF5 input (dx has a safe h5py reader to borrow).
- Per-side `--where-old` / `--where-new`, and `--key-old` / `--key-new` for renamed keys.
- Matching renamed columns (same values, different names).
- Comparing a folder of files, or two SQL queries / database tables.
- GIFs like dx's (`export_screenshot` → Playwright → Pillow).
