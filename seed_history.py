#!/usr/bin/env python3
"""One-time seeding of history.json + data.json from the box's real data files (offline, no network).

Sources: onchain-history.csv balance history (via the Aleo Harbor Wallet Value series), FIFO cost events,
Coinbase candles fetched Dec 12, 2026 9:21 AM CT, and the Dec 12 9:21 AM CT reading:
149,939.31 ALEO / 3,141.60 USD FIFO cost / 0.018614 USD Coinbase / 28.28% APR.
"""
import json, sys, datetime
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import update_site as u

SEED_RAW = Path("/tmp/seed_raw.json")  # {"bal": [[CT string, total, delta]...], "cost": [[CT string, cost]...]}
CANDLES = Path("/workspace/aleo-price-lab/onchain-work/coinbase_candles.json")

raw = json.loads(SEED_RAW.read_text())
bal = [[u.ct_to_ts(t), v, d] for t, v, d in raw["bal"]]
cost = [[u.ct_to_ts(t), c] for t, c in raw["cost"]]
# stack-log.csv readings after the on-chain history ended (Dec 7 10:01 CT), exactly as the Harbor chart does
for ts, total in u.read_stack_log():
    if ts > bal[-1][0]:
        bal.append([ts, total, 0.0])
hist = {"note": "Balance history [unix s, ALEO total, ALEO added]; FIFO cost events [unix s, remaining USD cost]. No wallet address.",
        "bal": bal, "cost": cost, "last_zk": 108445.161418, "last_rate": 1.382628}
c = json.loads(CANDLES.read_text())
now_ts = int(datetime.datetime.fromisoformat(c["fetched_utc"].replace("Z", "+00:00")).timestamp())
candles = {"H": sorted(c["h"]), "Q": sorted(c["h6"]), "D": sorted(c["day"])}
data = u.build_data(candles, hist, now_ts, 0.018614, 28.28, "on-chain")
assert abs(data["balance"] - 149939.31) < 0.01 and abs(data["cost_fifo"] - 3141.60) < 0.01, (data["balance"], data["cost_fifo"])
u.write_json_atomic(u.HISTORY_JSON, hist)
u.write_json_atomic(u.DATA_JSON, data)
print("seeded", data["as_of_label"], data["balance"], data["cost_fifo"], data["avg_cost"], data["pnl"], {k: len(v) for k, v in data["series"].items()})
