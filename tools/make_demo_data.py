"""Make two big trade files that differ a little, for trying ddiff and timing it.

    uv run python tools/make_demo_data.py [ROWS] [OUT_DIR]     # default 10,000,000 rows, ./demo

new.parquet is old.parquet with: 1% of prices nudged, 0.2% of venues renamed,
0.1% of rows deleted, 20,000 rows added, a column dropped and one added.
"""

import os
import sys
import time

import duckdb

rows = int(sys.argv[1]) if len(sys.argv) > 1 else 10_000_000
out = sys.argv[2] if len(sys.argv) > 2 else "demo"
os.makedirs(out, exist_ok=True)
old, new = os.path.join(out, "old.parquet"), os.path.join(out, "new.parquet")
con = duckdb.connect()
t0 = time.time()
con.execute(f"""
COPY (
  SELECT i AS trade_id,
         TIMESTAMP '2026-01-01' + to_seconds(i * 3) AS ts,
         (['AAPL','MSFT','NVDA','AMZN','GOOG','META','TSLA','AMD'])[1 + (hash(i) % 8)::BIGINT] AS symbol,
         round(100 + (hash(i * 7) % 50000) / 100.0, 2) AS price,
         (1 + hash(i * 13) % 5000)::INTEGER AS qty,
         (['NYSE','NASDAQ','ARCA','BATS'])[1 + (hash(i * 17) % 4)::BIGINT] AS venue,
         hash(i * 19) % 2 = 0 AS is_buy,
         'trader_' || (hash(i * 23) % 400) AS trader
  FROM range({rows}) t(i)
) TO '{old}' (FORMAT parquet)""")
con.execute(f"""
COPY (
  SELECT trade_id, ts, symbol,
         CASE WHEN hash(trade_id * 31) % 100 = 0 THEN round(price * 1.001, 2) ELSE price END AS price,
         qty,
         CASE WHEN hash(trade_id * 37) % 500 = 0 THEN 'IEX' ELSE venue END AS venue,
         is_buy,
         round(price * qty, 2) AS notional
  FROM read_parquet('{old}')
  WHERE hash(trade_id * 41) % 1000 <> 0
  UNION ALL
  SELECT {rows} + i, TIMESTAMP '2026-12-31' + to_seconds(i), 'NVDA', 150.0, 10, 'NYSE', true, 1500.0
  FROM range(20000) t(i)
) TO '{new}' (FORMAT parquet)""")
for p in (old, new):
    print(f"{p}: {os.path.getsize(p) / 2**20:,.0f} MB")
print(f"made in {time.time() - t0:.1f} s")
