"""Example file pairs to try ddiff on, each showing a different feature.

    uv run python tools/make_examples.py [OUT_DIR]      # default: examples/

See examples/README.md (written alongside) for what each pair shows.
"""

import os
import sys

import numpy as np
import pandas as pd

out = sys.argv[1] if len(sys.argv) > 1 else "examples"
os.makedirs(out, exist_ok=True)
rng = np.random.default_rng(42)


def path(name):
    return os.path.join(out, name)


# 1. customers: CSV vs parquet, key found automatically, every kind of change -------------------
n = 5_000
first = ["Ada", "Alan", "Grace", "Linus", "Margaret", "Ken", "Barbara", "Dennis", "Edsger", "Frances"]
last = ["Lovelace", "Turing", "Hopper", "Torvalds", "Hamilton", "Thompson", "Liskov", "Ritchie", "Dijkstra", "Allen"]
cities = ["London", "Leeds", "Bristol", "Glasgow", "Cardiff", "Belfast", "York", "Bath"]
old = pd.DataFrame(
    {
        "customer_id": np.arange(1, n + 1),
        "name": [f"{rng.choice(first)} {rng.choice(last)}" for _ in range(n)],
        "email": [f"user{i}@example.com" for i in range(1, n + 1)],
        "city": rng.choice(cities, n),
        "signup_date": pd.Timestamp("2020-01-01") + pd.to_timedelta(rng.integers(0, 1500, n), unit="D"),
        "lifetime_value": rng.gamma(2, 400, n).round(2),
        "is_active": rng.random(n) > 0.2,
        "segment": rng.choice(["bronze", "silver", "gold"], n, p=[0.6, 0.3, 0.1]),
    }
)
new = old.copy()
moved = rng.choice(n, 150, replace=False)
new.loc[moved, "city"] = rng.choice(cities, 150)  # some moved city
spent = rng.choice(n, 600, replace=False)
new.loc[spent, "lifetime_value"] = (new.loc[spent, "lifetime_value"] * rng.uniform(1.0, 1.5, 600)).round(2)
churned = rng.choice(n, 200, replace=False)
new.loc[churned, "is_active"] = False
upgraded = new.index[(new.segment == "silver") & (rng.random(n) < 0.1)]
new.loc[upgraded, "segment"] = "gold"  # silver → gold
new.loc[rng.choice(n, 20, replace=False), "email"] = new.email.str.upper()  # case-only changes
new.loc[rng.choice(n, 5, replace=False), "name"] += " "  # invisible trailing spaces
new = new.drop(index=rng.choice(n, 40, replace=False))  # 40 deleted
joiners = pd.DataFrame(
    {
        "customer_id": np.arange(n + 1, n + 76),
        "name": "New Customer",
        "email": [f"user{i}@example.com" for i in range(n + 1, n + 76)],
        "city": "London",
        "signup_date": pd.Timestamp("2026-11-01"),
        "lifetime_value": 0.0,
        "is_active": True,
        "segment": "bronze",
    }
)
new = pd.concat([new, joiners]).sample(frac=1, random_state=1)  # 75 added, shuffled
new = new.drop(columns="segment").assign(tier=new.segment, marketing_opt_in=rng.random(len(new)) > 0.5)
old.to_csv(path("customers_old.csv"), index=False)
new.to_parquet(path("customers_new.parquet"), index=False)

# 2. prices: floating-point noise, try --atol ------------------------------------------------------
days = pd.date_range("2025-01-01", periods=250, freq="B")
tickers = ["AAPL", "MSFT", "NVDA", "AMZN", "GOOG", "META", "TSLA", "AMD"]
idx = pd.MultiIndex.from_product([days, tickers], names=["date", "ticker"]).to_frame(index=False)
base = 100 + rng.normal(0, 1, len(idx)).cumsum() / 10
old = idx.assign(close=base.round(4), volume=rng.integers(1_000, 1_000_000, len(idx)))
new = old.copy()
new["close"] = new.close * 3.0 / 3.0 + rng.normal(0, 1e-11, len(new))  # recomputed: tiny float noise
real = rng.choice(len(new), 12, replace=False)
new.loc[real, "close"] += 0.25  # ...and 12 real corrections
old.to_parquet(path("prices_old.parquet"), index=False)
new.to_parquet(path("prices_new.parquet"), index=False)

# 3. orders: duplicate keys -------------------------------------------------------------------------
old = pd.DataFrame(
    {
        "order_ref": ["A100", "A101", "A101", "A102", "A103", "A103", "A103", "A104"],
        "item": ["pen", "ink", "nib", "pad", "pen", "pen", "ink", "box"],
        "qty": [1, 2, 1, 5, 1, 1, 3, 1],
    }
)
new = pd.DataFrame(
    {
        "order_ref": ["A100", "A101", "A101", "A102", "A103", "A103", "A104", "A104"],
        "item": ["pen", "ink", "nib", "pad", "pen", "pen", "box", "tape"],
        "qty": [1, 2, 2, 5, 1, 1, 1, 4],
    }
)
old.to_csv(path("orders_old.csv"), index=False)
new.to_csv(path("orders_new.csv"), index=False)

# 4. sensor log: no key at all, compared row by row ----------------------------------------------------
t = np.arange(2_000)
old = pd.DataFrame({"reading": np.sin(t / 50).round(3), "status": "ok"})
new = old.copy()
new.loc[700:720, "reading"] = 9.999  # a glitch
new.loc[700:720, "status"] = "fault"
new = pd.concat([new, pd.DataFrame({"reading": [0.1, 0.2], "status": "ok"})])  # two more at the end
old.to_csv(path("sensor_old.tsv"), index=False, sep="\t")
new.to_csv(path("sensor_new.tsv"), index=False, sep="\t")

# 5. inventory: composite key (warehouse + sku), Excel sheets ----------------------------------------
wh = ["LON", "MAN", "EDI"]
skus = [f"SKU-{i:04d}" for i in range(300)]
inv = pd.MultiIndex.from_product([wh, skus], names=["warehouse", "sku"]).to_frame(index=False)
old = inv.assign(stock=rng.integers(0, 500, len(inv)), bin=rng.choice(list("ABCDEF"), len(inv)))
new = old.copy()
new.loc[rng.choice(len(new), 90, replace=False), "stock"] -= 10
new = new[~((new.warehouse == "EDI") & (new.sku >= "SKU-0290"))]  # Edinburgh dropped 10 SKUs
with pd.ExcelWriter(path("inventory_old.xlsx")) as w:
    old.to_excel(w, sheet_name="Stock", index=False)
    pd.DataFrame({"note": ["old export"]}).to_excel(w, sheet_name="Notes", index=False)
with pd.ExcelWriter(path("inventory_new.xlsx")) as w:
    new.to_excel(w, sheet_name="Stock", index=False)
    pd.DataFrame({"note": ["new export"]}).to_excel(w, sheet_name="Notes", index=False)

# 6. events: JSON lines vs JSON, nulls, types that changed ---------------------------------------------
m = 1_000
old = pd.DataFrame(
    {
        "event_id": [f"evt_{i:05d}" for i in range(m)],
        "user": rng.integers(1, 200, m),
        "kind": rng.choice(["click", "view", "purchase"], m),
        "amount": np.where(rng.random(m) < 0.3, rng.uniform(1, 100, m).round(2), np.nan),
        "zip": rng.integers(10000, 99999, m),  # a number...
    }
)
new = old.copy()
new["zip"] = new.zip.astype(str)  # ...that became text
new.loc[rng.choice(m, 30, replace=False), "amount"] = np.nan  # values lost
new.loc[rng.choice(m, 30, replace=False), "kind"] = None
old.to_json(path("events_old.jsonl"), orient="records", lines=True)
new.to_json(path("events_new.json"), orient="records")

# 7. wide: 400 columns, a handful changed --------------------------------------------------------------
cols = {f"feature_{i:03d}": rng.normal(0, 1, 1_000).round(5) for i in range(400)}
old = pd.DataFrame({"row_id": np.arange(1_000), **cols})
new = old.copy()
for c in ["feature_007", "feature_123", "feature_350"]:
    new.loc[rng.choice(1_000, 50, replace=False), c] += 1
new["feature_200"] = new.feature_200 * 2  # every value doubled
old.to_parquet(path("wide_old.parquet"), index=False)
new.to_parquet(path("wide_new.parquet"), index=False)

# 8. identical (after a shuffle) -------------------------------------------------------------------------
same = pd.DataFrame({"id": range(100), "v": rng.random(100)})
same.to_parquet(path("same_a.parquet"), index=False)
same.sample(frac=1, random_state=3).to_csv(path("same_b.csv"), index=False)

with open(path("README.md"), "w") as f:
    f.write("""# ddiff examples

Made by `tools/make_examples.py`. Run these from the repo root.

| Try | Shows |
|---|---|
| `ddiff examples/customers_old.csv examples/customers_new.parquet` | CSV vs parquet, rows shuffled, key found by itself (`customer_id`). Moves, upgrades, churn, case-only email changes, invisible trailing spaces in names, 40 removed, 75 added, a column renamed (`segment` → `tier`) and one added. Try `d` on lifetime_value, `f` on city, `c` on tier. |
| `ddiff examples/prices_old.parquet examples/prices_new.parquet` | Every price "changed" by float noise (no single unique column, so it falls back to row position)... |
| `ddiff examples/prices_old.parquet examples/prices_new.parquet -k date,ticker --atol 1e-9` | ...a composite key and a tolerance leave just the 12 real corrections. |
| `ddiff examples/orders_old.csv examples/orders_new.csv -k order_ref` | Duplicate keys, matched in file order. |
| `ddiff examples/sensor_old.tsv examples/sensor_new.tsv` | No key: compared row by row; a glitch at rows 701-721 and two extra rows. |
| `ddiff examples/inventory_old.xlsx::Stock examples/inventory_new.xlsx::Stock -k warehouse,sku` | Excel sheets and a two-column key. |
| `ddiff examples/events_old.jsonl examples/events_new.json` | JSON lines vs JSON, nulls appearing, `zip` changing from a number to text. |
| `ddiff examples/wide_old.parquet examples/wide_new.parquet` | 400 columns, 4 changed (unchanged ones hidden; `u` shows them). Sort the Columns tab with `s` on "change". |
| `ddiff examples/same_a.parquet examples/same_b.csv --summary; echo $?` | Identical once matched on `id` (exit code 0). |
| `ddiff examples/customers_old.csv examples/customers_new.parquet --json` | The summary as JSON. |
| `ddiff examples/customers_old.csv examples/customers_new.parquet -w "city = 'London'" -i email` | An SQL filter on both files, ignoring a column. |

For something big: `just demo` makes two 10 million row files in `demo/`, then
`ddiff demo/old.parquet demo/new.parquet`.
""")

for name in sorted(os.listdir(out)):
    print(f"{os.path.getsize(path(name)):>10,}  {path(name)}")
