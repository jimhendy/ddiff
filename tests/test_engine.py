"""The diff engine: matching, comparing, views, stats and output."""

import json

import numpy as np
import pandas as pd
import pytest

from ddiff.app import main
from ddiff.engine import Diff, DiffError, Options, detect_format, fmt, fmt_pair, split_spec


def write(df: pd.DataFrame, path) -> str:
    path = str(path)
    if path.endswith(".parquet"):
        df.to_parquet(path, index=False)
    elif path.endswith(".csv"):
        df.to_csv(path, index=False)
    elif path.endswith(".tsv"):
        df.to_csv(path, index=False, sep="\t")
    elif path.endswith(".jsonl"):
        df.to_json(path, orient="records", lines=True)
    elif path.endswith(".json"):
        df.to_json(path, orient="records")
    elif path.endswith(".xlsx"):
        df.to_excel(path, index=False, sheet_name="Data")
    elif path.endswith(".feather"):
        df.to_feather(path)
    return path


OLD = pd.DataFrame({"id": [1, 2, 3, 4, 5], "name": list("abcde"), "price": [1.0, 2.0, 3.0, 4.0, 5.0], "gone": [1] * 5})
NEW = pd.DataFrame(
    {"id": [1, 2, 3, 5, 6], "name": ["a", "B", "c", "e", "f"], "price": [1.0, 2.0, 3.5, 5.0, 6.0], "new": ["x"] * 5}
)


def run(tmp_path, old, new, ext_a="parquet", ext_b="parquet", **opts) -> Diff:
    a = write(old, tmp_path / f"old.{ext_a}")
    b = write(new, tmp_path / f"new.{ext_b}")
    return Diff(a, b, Options(**opts)).run()


def test_basic_diff(tmp_path):
    with run(tmp_path, OLD, NEW) as d:
        assert d.keys == ["id"] and not d.positional
        assert d.counts == {"removed": 1, "added": 1, "changed": 2, "same": 2}
        assert d.col("name").changed == 1 and d.col("price").changed == 1
        assert [c.name for c in d.cols if c.kind == "removed"] == ["gone"]
        assert [c.name for c in d.cols if c.kind == "added"] == ["new"]
        assert not d.identical and d.schema_changed
        rows = d.fetch(d.base, 0, 10, ["__st", "__k0", "__row_a", "__row_b"])
        assert rows == [("changed", 2, 2, 2), ("changed", 3, 3, 3), ("removed", 4, 4, None), ("added", 6, None, 5)]


def test_identical(tmp_path):
    with run(tmp_path, OLD, OLD) as d:
        assert d.identical and d.n_diff == 0 and d.counts["same"] == 5


def test_reordered_rows_match_on_key(tmp_path):
    with run(tmp_path, OLD, OLD.sample(frac=1, random_state=1)) as d:
        assert d.identical


def test_csv_against_parquet_and_other_formats(tmp_path):
    for ext in ("csv", "tsv", "jsonl", "json", "xlsx", "feather"):
        with run(tmp_path, OLD, NEW, "parquet", ext) as d:
            assert d.counts == {"removed": 1, "added": 1, "changed": 2, "same": 2}, ext


def test_excel_sheet_spec(tmp_path):
    a = write(OLD, tmp_path / "a.xlsx")
    b = write(NEW, tmp_path / "b.xlsx")
    assert split_spec(f"{a}::Data") == (a, "Data")
    with Diff(f"{a}::Data", f"{b}::Data").run() as d:
        assert d.counts["changed"] == 2
    with pytest.raises(DiffError):
        Diff(f"{a}::Nope", b).run()


def test_positional_when_no_unique_column(tmp_path):
    old = pd.DataFrame({"x": [1, 1, 2], "y": [1.0, 2.0, 3.0]})
    new = pd.DataFrame({"x": [1, 1, 2, 2], "y": [1.0, 2.5, 3.0, 4.0]})
    with run(tmp_path, old, new) as d:
        assert d.positional
        assert d.counts == {"removed": 0, "added": 1, "changed": 1, "same": 2}


def test_prefers_id_like_key(tmp_path):
    old = pd.DataFrame({"seq": [10, 20, 30], "order_id": ["a", "b", "c"], "v": [1, 2, 3]})
    new = pd.DataFrame({"seq": [11, 21, 31], "order_id": ["a", "b", "c"], "v": [1, 2, 4]})
    with run(tmp_path, old, new) as d:
        assert d.keys == ["order_id"]
        assert d.col("seq").changed == 3 and d.col("v").changed == 1


def test_float_column_never_inferred_as_key(tmp_path):
    old = pd.DataFrame({"v": [1.5, 2.5, 3.5]})
    with run(tmp_path, old, old) as d:
        assert d.positional


def test_given_key_with_duplicates(tmp_path):
    old = pd.DataFrame({"k": ["a", "a", "b"], "v": [1, 2, 3]})
    new = pd.DataFrame({"k": ["a", "a", "a", "b"], "v": [1, 9, 7, 3]})
    with run(tmp_path, old, new, key=["k"]) as d:
        assert d.duplicates == (1, 2)
        assert d.counts == {"removed": 0, "added": 1, "changed": 1, "same": 2}
        assert "duplicate" in d.match_description()


def test_composite_key(tmp_path):
    old = pd.DataFrame({"d": [1, 1, 2], "t": ["x", "y", "x"], "v": [1, 2, 3]})
    new = pd.DataFrame({"d": [1, 2, 1], "t": ["y", "x", "x"], "v": [2, 30, 1]})
    with run(tmp_path, old, new, key=["d", "t"]) as d:
        assert d.counts == {"removed": 0, "added": 0, "changed": 1, "same": 2}


def test_unknown_key(tmp_path):
    with pytest.raises(DiffError, match="isn't in"):
        run(tmp_path, OLD, NEW, key=["nope"])


def test_nulls_and_nan(tmp_path):
    old = pd.DataFrame({"id": [1, 2, 3, 4], "v": [np.nan, 1.0, None, 2.0], "s": [None, "a", "", "b"]})
    new = pd.DataFrame({"id": [1, 2, 3, 4], "v": [np.nan, np.nan, None, 2.0], "s": [None, "a", None, "b "]})
    with run(tmp_path, old, new) as d:
        # parquet stores pandas NaN as null: 1.0 → null changed; "" → null and "b" → "b " changed
        assert d.col("v").changed == 1
        assert d.col("s").changed == 2


def test_tolerance(tmp_path):
    old = pd.DataFrame({"id": [1, 2, 3], "v": [1.0, 100.0, 5.0], "n": [1, 2, 3]})
    new = pd.DataFrame({"id": [1, 2, 3], "v": [1.0 + 1e-12, 100.5, None], "n": [1, 2, 4]})
    with run(tmp_path, old, new) as d:
        assert d.col("v").changed == 3
    with run(tmp_path, old, new, atol=1e-9) as d:
        assert d.col("v").changed == 2  # null still differs from a number
    with run(tmp_path, old, new, rtol=0.01) as d:
        assert d.col("v").changed == 1
        assert d.col("n").changed == 1  # integers are compared exactly


def test_type_change(tmp_path):
    old = pd.DataFrame({"id": [1, 2], "v": [1, 2]})
    new = pd.DataFrame({"id": [1, 2], "v": ["1", "two"]})
    with run(tmp_path, old, new) as d:
        c = d.col("v")
        assert c.type_changed and c.type_text == "BIGINT→VARCHAR"
        assert c.changed == 1
        assert not d.identical


def test_int_vs_float_compare_numerically(tmp_path):
    old = pd.DataFrame({"id": [1, 2], "v": [1, 2]})
    new = pd.DataFrame({"id": [1, 2], "v": [1.0, 2.5]})
    with run(tmp_path, old, new) as d:
        assert d.col("v").changed == 1


def test_dates_compare_with_timestamps(tmp_path):
    old = pd.DataFrame({"id": [1, 2, 3], "d": ["2020-01-01", "2020-01-02", "2020-01-03"]})  # CSV: DATE
    new = pd.DataFrame(
        {"id": [1, 2, 3], "d": pd.to_datetime(["2020-01-01", "2020-01-02", "2020-01-04 12:00"], format="ISO8601")}
    )
    with run(tmp_path, old, new, "csv", "parquet") as d:
        c = d.col("d")
        assert c.type_a == "DATE" and c.type_a != c.type_b
        assert c.changed == 1


def test_key_of_different_numeric_and_date_types(tmp_path):
    old = pd.DataFrame({"k": [1, 2, 3], "v": [1, 2, 3]})
    new = pd.DataFrame({"k": [1.0, 2.0, 3.0], "v": [1, 2, 4]})
    with run(tmp_path, old, new, key=["k"]) as d:
        assert d.counts == {"removed": 0, "added": 0, "changed": 1, "same": 2}


def test_where_columns_and_ignore(tmp_path):
    with run(tmp_path, OLD, NEW, where="id <= 3") as d:
        assert d.counts == {"removed": 0, "added": 0, "changed": 2, "same": 1}
    with run(tmp_path, OLD, NEW, columns=["price"], key=["id"]) as d:
        assert [c.name for c in d.cols] == ["id", "price"]
        assert d.counts["changed"] == 1
    with run(tmp_path, OLD, NEW, ignore=["name", "gone", "new"]) as d:
        assert "name" not in [c.name for c in d.cols]
        assert d.counts["changed"] == 1
    with pytest.raises(DiffError):
        run(tmp_path, OLD, NEW, where="no_such_column > 1")


def test_awkward_column_names(tmp_path):
    names = ["[/]", 'a"b', "__rid", "with space", "__ddiff_row__x"]
    old = pd.DataFrame({n: [1, 2, 3] for n in names} | {"id": [1, 2, 3]})
    new = old.copy()
    new.loc[1, "[/]"] = 9
    new.loc[2, 'a"b'] = 8
    with run(tmp_path, old, new, key=["id"]) as d:
        assert d.col("[/]").changed == 1 and d.col('a"b').changed == 1 and d.col("__rid").changed == 0
        d.column_stats()
        d.column_detail(d.col("[/]"))
        out = tmp_path / "out.csv"
        d.save(str(out))
        back = pd.read_csv(out)
        assert "[/]_old" in back.columns and 'a"b_new' in back.columns


def test_views_filter_and_sort(tmp_path):
    old = pd.DataFrame({"id": range(10), "v": [float(i) for i in range(10)]})
    new = pd.DataFrame({"id": range(1, 12), "v": [i + (i % 3) * 0.5 * i for i in range(1, 12)]})
    with run(tmp_path, old, new) as d:
        assert d.counts["removed"] == 1 and d.counts["added"] == 2
        only_added = d.make_view({"added"})
        assert only_added.nrows == 2
        assert {r[0] for r in d.fetch(only_added, 0, 99, ["__st"])} == {"added"}
        col = d.col("v")
        by_delta = d.make_view({"changed"}, order=d.sort_sql(col, asc=False, delta=True))
        deltas = [b - a for a, b in d.fetch(by_delta, 0, 99, ["__a0", "__b0"])]
        assert deltas == sorted(deltas, key=abs, reverse=True)
        by_col = d.make_view(column=col.index)
        assert by_col.nrows == col.changed
        empty = d.make_view(set())
        assert empty.nrows == 0
        d.drop_view(by_col)
        assert d.make_view() is d.base


def test_row_detail_and_column_detail(tmp_path):
    with run(tmp_path, OLD, NEW) as d:
        row = d.row(d.base, 1)
        fields = {c.name: (old, new, ne) for c, old, new, ne in row["fields"]}
        assert row["status"] == "changed" and fields["price"] == (3.0, 3.5, True)
        assert fields["gone"][0] == 1 and fields["new"][1] == "x"
        stats = d.column_stats()
        assert stats["price"]["a"]["max"] == 5.0 and stats["price"]["b"]["max"] == 6.0
        assert "b" not in stats["gone"] and "a" not in stats["new"]
        det = d.column_detail(d.col("price"))
        assert det["changes"] == [(3.0, 3.5, 1)] and det["delta"]["max"] == 0.5
        assert sum(det["hist"]["counts"]["a"]) == 5
        det = d.column_detail(d.col("name"))
        assert ("b", 1, 0) in det["values"]
        assert "values" in d.column_detail(d.col("new"))


@pytest.mark.parametrize("ext", ["parquet", "csv", "tsv", "json", "jsonl", "xlsx"])
def test_save(tmp_path, ext):
    with run(tmp_path, OLD, NEW) as d:
        out = tmp_path / f"diff.{ext}"
        n = d.save(str(out))
        assert n == 4 and out.exists()
        if ext == "parquet":
            back = pd.read_parquet(out)
            assert list(back.columns[:4]) == ["status", "id", "row_old", "row_new"]
            assert list(back.status) == ["changed", "changed", "removed", "added"]
    with run(tmp_path, OLD, NEW) as d, pytest.raises(DiffError):
        d.save(str(tmp_path / "diff.weird"))


def test_sql_script_runs_in_duckdb(tmp_path):
    import duckdb

    with run(tmp_path, OLD, NEW) as d:
        script = d.sql_script()
    con = duckdb.connect()
    con.execute(script)  # the whole script, as the duckdb CLI would
    assert con.execute("SELECT count(*) FROM d").fetchone()[0] == 4


def test_temp_dir_removed(tmp_path):
    d = run(tmp_path, OLD, NEW, tmp_dir=str(tmp_path))
    work = d._dir
    d.close()
    assert not (tmp_path / work).exists()


def test_missing_file(tmp_path):
    with pytest.raises(DiffError, match="No such file"):
        Diff(str(tmp_path / "a.parquet"), str(tmp_path / "b.parquet"))


def test_detect_format(tmp_path):
    p = tmp_path / "noext"
    OLD.to_parquet(p)
    assert detect_format(str(p)) == "parquet"
    p.write_text('{"a": 1}\n')
    assert detect_format(str(p)) == "jsonl"
    assert detect_format("x.csv.gz") == "csv"


def test_fmt():
    assert fmt(None) == "∅" and fmt("") == '""' and fmt(0.1 + 0.2) == "0.30000000000000004"
    assert fmt(float("nan")) == "NaN" and fmt("a\nb") == "a⏎b" and fmt([1, 2]) == "[1, 2]"
    assert fmt_pair("b", "b ") == ("'b'", "'b '")
    assert fmt_pair(1, 1.0) == ("1", "1.0")
    assert fmt_pair("1", 1) == ("'1'", "1")


def test_cli_exit_codes(tmp_path, capsys):
    a = write(OLD, tmp_path / "a.parquet")
    b = write(NEW, tmp_path / "b.csv")
    for args, code in (([a, a, "-s"], 0), ([a, b, "-s"], 1), ([a, str(tmp_path / "nope.csv"), "-s"], 2)):
        with pytest.raises(SystemExit) as e:
            main(args)
        assert e.value.code == code
    capsys.readouterr()
    with pytest.raises(SystemExit):
        main([a, b, "--json"])
    out = json.loads(capsys.readouterr().out)
    assert out["rows"]["changed"] == 2 and out["columns"]["added"] == ["new"]
    with pytest.raises(SystemExit) as e:
        main([a, b, "-o", str(tmp_path / "d.csv"), "-k", "id"])
    assert e.value.code == 1 and len(pd.read_csv(tmp_path / "d.csv")) == 4


def test_summary_to_a_stream_that_cant_encode_arrows(tmp_path, monkeypatch):
    # a Windows pipe: cp1252 has no → ✓ █
    import io
    import sys

    a = write(OLD, tmp_path / "a.parquet")
    b = write(NEW, tmp_path / "b.csv")
    out = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    err = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    with pytest.raises(SystemExit) as e:
        main([a, b, "--summary"])
    assert e.value.code == 1
    out.flush()
    assert b"a.parquet" in out.buffer.getvalue()
