#!/usr/bin/env python3
"""ALEO Wallet Tracker - nightly updater.

Fetches fresh Coinbase ALEO-USD candles, the live on-chain ZKWorkPool stake and the
BetaStaking APR, then regenerates data.json (what index.html loads). With --push it
commits and pushes data.json (+ history.json) to the configured git remote so GitHub
Pages republishes the page.

    python3 update_site.py            # regenerate data.json only
    python3 update_site.py --push     # ...and commit + push when a git remote exists

Privacy: the wallet address is NEVER written into this repo. It is read at run time from
  1. env ALEO_WALLET_ADDRESS, or
  2. ~/.aleo-live-chart/wallet  (one line), or
  3. the box-local tracker config (/workspace/paper-trader/paper_trader/cityc.py).
A guard refuses to write or push any file that contains an "aleo1..." address.

Only the Python standard library is used.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
CT = ZoneInfo("America/Chicago")
UTC = timezone.utc

DATA_JSON = ROOT / "data.json"
HISTORY_JSON = ROOT / "history.json"
INDEX_HTML = ROOT / "index.html"
PUBLISH_FILES = ["index.html", "data.json", "history.json", ".nojekyll", "README.md", "update_site.py"]

STACK_LOG = Path(os.environ.get("ALEO_STACK_LOG", "/workspace/aleo-price-lab/stack-log.csv"))
TRACKER_CFG = Path("/workspace/paper-trader/paper_trader/cityc.py")

COINBASE = "https://api.exchange.coinbase.com"
PRODUCT = "ALEO-USD"
RPCS = ["https://api.explorer.provable.com/v1/mainnet", "https://betastaking.com/endpoint/mainnet"]
PROGRAM = "zkwork_staking.aleo"
BETASTAKING_OVERVIEW = "https://betastaking.com/zk/api/overview"
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) aleo-wallet-tracker/1.0", "Accept": "application/json"}

ADDR_RE = re.compile(r"aleo1[0-9a-z]{20,}")
GOALS = [150000, 500000, 1000000]
PROJECTIONS_JSON = Path(os.environ.get("ALEO_PROJECTIONS", "/workspace/aleo-price-lab/projections.json"))
DCA_USD_PER_DAY = 5.50                      # recurring daily buy (7:10 PM CT)
FORECAST_APR = {"bear": 0.10, "base": 0.15, "bull": 0.20}   # assumed staking APR per scenario
FORECAST_FALLBACK = {                       # Aleo Price Lab 1-year scenarios (report 2026-11-30), used if projections.json is missing
    "bear": {"target": 0.0175, "prob": 0.30, "lo": 0.010, "hi": 0.025},
    "base": {"target": 0.0625, "prob": 0.45, "lo": 0.035, "hi": 0.090},
    "bull": {"target": 0.1900, "prob": 0.25, "lo": 0.100, "hi": 0.280},
}
SLIDER_MIN, SLIDER_MAX = 0.005, 0.25
DEPOSIT_THRESHOLD_ALEO = 1.0  # zkALEO only changes on deposits/withdrawals; rewards move the rate instead


# ----------------------------------------------------------------------------- http
def get_json(url: str, timeout: int = 25, tries: int = 3):
    err: Exception | None = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)
        except Exception as e:  # noqa: BLE001
            err = e
            time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"GET {url.split('?')[0]} failed: {err}")


# ------------------------------------------------------------------------ coinbase
def fetch_candles(gran: int, start_ts: int, end_ts: int) -> list[list[float]]:
    """Coinbase candles [time, low, high, open, close, volume], ascending, 'time' = candle open (unix s)."""
    rows: dict[int, list[float]] = {}
    step = 290 * gran
    t = start_ts
    while t < end_ts:
        e = min(t + step, end_ts)
        q = urllib.parse.urlencode({
            "granularity": gran,
            "start": datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end": datetime.fromtimestamp(e, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        })
        for r in get_json(f"{COINBASE}/products/{PRODUCT}/candles?{q}"):
            rows[int(r[0])] = r
        t = e
        time.sleep(0.35)  # stay well under the public rate limit
    return [rows[k] for k in sorted(rows)]


def fetch_ticker_price() -> float:
    j = get_json(f"{COINBASE}/products/{PRODUCT}/ticker")
    return float(j["price"])


# ---------------------------------------------------------------- on-chain + apr
def wallet_address() -> str | None:
    a = os.environ.get("ALEO_WALLET_ADDRESS", "").strip()
    if a:
        return a
    p = Path.home() / ".aleo-live-chart" / "wallet"
    if p.is_file():
        a = p.read_text().strip()
        if a:
            return a
    if TRACKER_CFG.is_file():
        m = re.search(r'ADDR\s*=\s*"(aleo1[0-9a-z]+)"', TRACKER_CFG.read_text())
        if m:
            return m.group(1)
    return None


def mapping(name: str, key: str) -> str:
    err: Exception | None = None
    for base in RPCS:
        try:
            v = get_json(f"{base}/program/{PROGRAM}/mapping/{name}/{key}", timeout=20, tries=2)
            if v:
                return v if isinstance(v, str) else json.dumps(v)
        except Exception as e:  # noqa: BLE001
            err = e
    raise RuntimeError(f"mapping {name} unavailable: {err}")


def struct_ints(s: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for part in s.strip('{} \n"').split(","):
        if ":" in part:
            k, v = part.split(":", 1)
            digits = "".join(ch for ch in v.split("u")[0] if ch.isdigit())
            out[k.strip()] = int(digits or 0)
    return out


def read_onchain() -> dict:
    """Live ZKWorkPool position: zkALEO balance x on-chain rate (reserve/supply)."""
    addr = wallet_address()
    if not addr:
        raise RuntimeError("wallet address not configured (set ALEO_WALLET_ADDRESS)")
    zk = int(mapping("account", addr).replace('"', "").split("u")[0]) / 1e6
    st = struct_ints(mapping("state", "true"))
    if not st.get("total_supply"):
        raise RuntimeError("pool state missing total_supply")
    rate = st["total_reserve"] / st["total_supply"]
    return {"zk": zk, "rate": rate, "aleo": zk * rate}


def read_apr() -> float | None:
    """Live ZKWorkPool APR % = last_reward_increment / last_staked_amount x 365."""
    try:
        d = get_json(BETASTAKING_OVERVIEW)["data"]
        inc, staked = int(d["last_reward_increment"]), int(d["last_staked_amount"])
        return round(inc / staked * 365 * 100, 2) if staked and inc else None
    except Exception as e:  # noqa: BLE001
        print(f"  ! APR fetch failed: {e}", file=sys.stderr)
        return None


# --------------------------------------------------------------------- stack log
def ct_to_ts(s: str) -> int:
    return int(datetime.strptime(s.strip(), "%Y-%m-%d %H:%M").replace(tzinfo=CT).timestamp())


def read_stack_log() -> list[tuple[int, float]]:
    if not STACK_LOG.is_file():
        return []
    out = []
    with STACK_LOG.open() as f:
        for r in csv.DictReader(f):
            try:
                out.append((ct_to_ts(r["timestamp_central"]), float(r["aleo_total"])))
            except Exception:  # noqa: BLE001
                continue
    return sorted(out)


# ---------------------------------------------------------------------- history
def load_history() -> dict:
    return json.loads(HISTORY_JSON.read_text())


def bal_at(bal: list[list[float]], ts: int) -> float:
    """Balance with the same convention as the Aleo Harbor chart: linear between readings, a step at deposits."""
    if not bal:
        return 0.0
    if ts <= bal[0][0]:
        return bal[0][1]
    if ts >= bal[-1][0]:
        return bal[-1][1]
    lo, hi = 0, len(bal) - 1
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if bal[mid][0] <= ts:
            lo = mid
        else:
            hi = mid
    a, c = bal[lo], bal[hi]
    pre = c[1] - c[2]
    return a[1] + (pre - a[1]) * ((ts - a[0]) / (c[0] - a[0]))


def cost_at(cost: list[list[float]], ts: int) -> float:
    v = 0.0
    for t, c in cost:
        if t <= ts:
            v = c
        else:
            break
    return v


def apply_live_reading(hist: dict, now_ts: int, live: dict, price: float) -> str:
    """Append the new on-chain reading; a zkALEO increase is a deposit priced at the current Coinbase price."""
    bal, cost = hist["bal"], hist["cost"]
    total = live["aleo"]
    dz_aleo = (live["zk"] - hist.get("last_zk", live["zk"])) * live["rate"]
    d = 0.0
    note = "no deposit"
    last_cost = cost[-1][1] if cost else 0.0
    if dz_aleo >= DEPOSIT_THRESHOLD_ALEO:
        d = dz_aleo
        cost.append([now_ts, round(last_cost + d * price, 2)])
        note = f"deposit +{d:,.2f} ALEO at {price:.6f} USD (+{d * price:,.2f} USD cost)"
    elif dz_aleo <= -DEPOSIT_THRESHOLD_ALEO:
        prev_total = bal[-1][1] if bal else total
        avg = last_cost / prev_total if prev_total else 0.0
        cost.append([now_ts, round(max(last_cost + dz_aleo * avg, 0.0), 2)])  # dz_aleo is negative
        note = f"withdrawal {dz_aleo:,.2f} ALEO removed at avg cost (approximation)"
    entry = [now_ts, round(total, 2), round(d, 2)]
    if bal and now_ts - bal[-1][0] < 1800 and bal[-1][2] == 0 and d == 0:
        bal[-1] = entry  # re-run within 30 minutes: replace instead of piling up points
    else:
        bal.append(entry)
    hist["last_zk"] = round(live["zk"], 6)
    hist["last_rate"] = round(live["rate"], 6)
    return note


def apply_stack_log_fallback(hist: dict) -> str:
    log = [r for r in read_stack_log() if r[0] > hist["bal"][-1][0]]
    for ts, total in log:
        hist["bal"].append([ts, round(total, 2), 0.0])
    return f"stack-log fallback: {len(log)} newer reading(s)"


# ----------------------------------------------------------------------- series
def make_series(candles: dict[str, list[list[float]]], hist: dict, now_ts: int, price: float) -> dict:
    """Points are [unix s, ALEO price, ALEO balance, FIFO cost]; the page multiplies price x balance."""
    bal, cost = hist["bal"], hist["cost"]
    first_bal_ts = bal[0][0]
    spans = {"H": (3600, 31 * 86400), "Q": (21600, 92 * 86400), "D": (86400, None)}
    out = {}
    for key, (gran, lookback) in spans.items():
        pts = []
        for r in candles[key]:
            close_ts = int(r[0]) + gran  # value at the candle's close time
            if close_ts > now_ts or close_ts < first_bal_ts:
                continue
            if lookback and close_ts < now_ts - lookback:
                continue
            pts.append((close_ts, float(r[4])))
        pts.append((now_ts, price))  # live point
        out[key] = [[t, round(p, 6), round(bal_at(bal, t), 2), round(cost_at(cost, t), 2)] for t, p in pts]
    return out


def label_ct(ts: int) -> str:
    d = datetime.fromtimestamp(ts, CT)
    return d.strftime("%b %-d, %Y, %-I:%M %p") + " CT"


def build_data(candles: dict, hist: dict, now_ts: int, price: float, apr: float | None, balance_source: str) -> dict:
    total = hist["bal"][-1][1]
    cost = hist["cost"][-1][1]
    value = total * price
    pnl = value - cost
    return {
        "schema": 1,
        "title": "ALEO Wallet Tracker",
        "as_of_ts": now_ts,
        "as_of_label": label_ct(now_ts),
        "price": round(price, 6),
        "price_source": "Coinbase ALEO-USD",
        "balance": round(total, 2),
        "balance_source": balance_source,
        "value": round(value, 2),
        "apr": apr,
        "apr_label": "ZKWorkPool staking APR (variable)",
        "cost_fifo": round(cost, 2),
        "avg_cost": round(cost / total, 6) if total else None,
        "pnl": round(pnl, 2),
        "pnl_pct": round(pnl / cost * 100, 2) if cost else None,
        "goals": GOALS,
        "series": make_series(candles, hist, now_ts, price),
        "forecast_12m": build_forecast(price, total, cost, now_ts),
    }


# --------------------------------------------------------------------- 12-month outlook
def load_scenarios() -> tuple[dict, str]:
    """1-year Bear/Base/Bull targets + rough probabilities from Aleo Price Lab's tracked projections."""
    try:
        d = json.loads(PROJECTIONS_JSON.read_text())
        h = d["horizons"]["1y"]
        out = {}
        for k in ("bear", "base", "bull"):
            lo, hi = h[k + "_price_range"]
            out[k] = {"target": float(h[k + "_midpoint"]), "prob": float(h["probabilities"][k]), "lo": float(lo), "hi": float(hi)}
        return out, str(d.get("report_id", "aleo-price-lab"))
    except Exception as e:  # noqa: BLE001
        print(f"  ! projections.json unavailable ({e}); using built-in 1-year scenarios", file=sys.stderr)
        return FORECAST_FALLBACK, "aleo-projection-2026-11-30"


def simulate_12m(price0: float, stack0: float, cost0: float, target: float, apr: float, now_ts: int) -> list[list[float]]:
    """Daily simulation, sampled at 13 monthly points [unix s, price, stack, value, cost].

    Price walks log-linearly from today's price to the scenario target at day 365. Each day the stack compounds
    (1 + apr/365) and then the recurring buy adds DCA_USD_PER_DAY / that day's price in ALEO (cost basis grows by the buy).
    Staking rewards carry zero cost basis."""
    days = 365
    g = (target / price0) ** (1.0 / days)
    marks = {round(days * m / 12): m for m in range(13)}
    stack, cost = stack0, cost0
    pts = [[now_ts, round(price0, 6), round(stack, 2), round(stack * price0, 2), round(cost, 2)]]
    for d in range(1, days + 1):
        p = price0 * g ** d
        stack *= 1 + apr / 365
        stack += DCA_USD_PER_DAY / p
        cost += DCA_USD_PER_DAY
        if d in marks:
            pts.append([now_ts + d * 86400, round(p, 6), round(stack, 2), round(stack * p, 2), round(cost, 2)])
    return pts


def build_forecast(price: float, stack: float, cost: float, now_ts: int) -> dict:
    scen, report = load_scenarios()
    names = {"bear": "Bear", "base": "Base", "bull": "Bull"}
    out = {}
    for k in ("bear", "base", "bull"):
        sc = scen[k]
        path = simulate_12m(price, stack, cost, sc["target"], FORECAST_APR[k], now_ts)
        end = path[-1]
        pnl = end[3] - end[4]
        out[k] = {
            "label": names[k],
            "target_price": sc["target"],
            "price_range": [sc["lo"], sc["hi"]],
            "probability": sc["prob"],
            "apr": FORECAST_APR[k],
            "stack_12m": end[2],
            "value_12m": end[3],
            "cost_12m": end[4],
            "pnl_12m": round(pnl, 2),
            "pnl_pct_12m": round(pnl / end[4] * 100, 2) if end[4] else None,
            "price_multiple": round(sc["target"] / price, 2),
            "path": path,
        }
    return {
        "title": "12-Month Wallet Outlook (Speculative)",
        "disclaimer": "Speculative entertainment, not financial advice. Scenario targets are constructed views, not forecasts.",
        "source": "Aleo Price Lab 1-year scenarios (" + report + ")",
        "model": {
            "dca_usd_per_day": DCA_USD_PER_DAY,
            "dca_usd_12m": round(DCA_USD_PER_DAY * 365, 2),
            "days": 365,
            "apr": FORECAST_APR,
            "slider_min": SLIDER_MIN,
            "slider_max": SLIDER_MAX,
            "slider_apr": FORECAST_APR["base"],
            "assumptions": ("Starts from today's live balance, Coinbase price and FIFO Est. cost. Price moves smoothly to each scenario's "
                            "12-month target; staking compounds daily at 10% / 15% / 20% APR (Bear / Base / Bull) and the "
                            "recurring daily buy adds ALEO at that day's price. Rewards carry no cost basis."),
        },
        "start": {"ts": now_ts, "price": round(price, 6), "stack": round(stack, 2), "value": round(stack * price, 2), "cost": round(cost, 2)},
        "scenarios": out,
    }


# ------------------------------------------------------------------- io + guards
def assert_no_address(*paths: Path) -> None:
    for p in paths:
        if p.is_file() and ADDR_RE.search(p.read_text(errors="ignore")):
            raise SystemExit(f"PRIVACY GUARD: wallet-address-like string found in {p.name}; refusing to continue")


def write_json_atomic(path: Path, obj) -> None:
    text = json.dumps(obj, separators=(",", ":"))
    if ADDR_RE.search(text):
        raise SystemExit(f"PRIVACY GUARD: refusing to write a wallet address into {path.name}")
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text + "\n")
    json.loads(tmp.read_text())  # must parse
    tmp.replace(path)


def git(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=check)


def push_to_github(as_of_label: str) -> None:
    if not (ROOT / ".git").exists():
        print("push: skipped (this folder is not a git repo yet)")
        return
    if not git("remote", check=False).stdout.strip():
        print("push: skipped (no git remote configured; run: git remote add origin <url>)")
        return
    assert_no_address(*[ROOT / f for f in PUBLISH_FILES])
    git("add", *[f for f in PUBLISH_FILES if (ROOT / f).exists()])
    if git("diff", "--cached", "--quiet", check=False).returncode == 0:
        print("push: nothing changed")
        return
    ident = []
    if not git("config", "user.email", check=False).stdout.strip():
        ident = ["-c", "user.name=ALEO Wallet Tracker", "-c", "user.email=tracker@users.noreply.github.com"]
    git(*ident, "commit", "-m", f"Update data - {as_of_label}")
    r = git("push", "origin", "HEAD", check=False)
    if r.returncode != 0:
        raise SystemExit("push FAILED: " + (r.stderr or r.stdout).strip())
    print("push: ok - GitHub Pages will redeploy in about a minute")


# -------------------------------------------------------------------------- main
def fetch_all_candles(now_ts: int, first_ts: int) -> dict[str, list[list[float]]]:
    return {
        "H": fetch_candles(3600, now_ts - 32 * 86400, now_ts),
        "Q": fetch_candles(21600, now_ts - 93 * 86400, now_ts),
        "D": fetch_candles(86400, first_ts - 86400, now_ts),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Regenerate data.json for the ALEO Wallet Tracker")
    ap.add_argument("--push", action="store_true", help="commit + push to the git remote (if configured)")
    args = ap.parse_args()

    hist = load_history()
    now_ts = int(time.time())
    print(f"Updating at {label_ct(now_ts)}")

    price = fetch_ticker_price()
    print(f"  Coinbase {PRODUCT} price: {price:.6f} USD")
    candles = fetch_all_candles(now_ts, hist["bal"][0][0])
    print("  candles: " + ", ".join(f"{k}={len(v)}" for k, v in candles.items()))

    try:
        live = read_onchain()
        print(f"  on-chain: {live['zk']:,.6f} zkALEO x {live['rate']:.6f} = {live['aleo']:,.2f} ALEO")
        prev_total = hist["bal"][-1][1]
        if prev_total and not (0.5 * prev_total < live["aleo"] < 2.0 * prev_total):
            raise RuntimeError(f"on-chain total {live['aleo']:,.0f} is wildly different from last {prev_total:,.0f}")
        print("  " + apply_live_reading(hist, now_ts, live, price))
        source = "on-chain"
    except Exception as e:  # noqa: BLE001
        print(f"  ! on-chain read failed ({e}); using stack-log / last known balance", file=sys.stderr)
        print("  " + apply_stack_log_fallback(hist))
        source = "stack-log"

    apr = read_apr()
    if apr is None and DATA_JSON.is_file():
        apr = json.loads(DATA_JSON.read_text()).get("apr")  # keep the previous value if the API is down
    print(f"  APR: {apr}%")

    data = build_data(candles, hist, now_ts, price, apr, source)
    write_json_atomic(HISTORY_JSON, hist)
    write_json_atomic(DATA_JSON, data)
    assert_no_address(DATA_JSON, HISTORY_JSON, INDEX_HTML, Path(__file__))
    if not INDEX_HTML.is_file():
        raise SystemExit("index.html is missing")
    (ROOT / ".nojekyll").touch()

    print(f"  wrote data.json ({DATA_JSON.stat().st_size / 1024:.0f} KB): {data['balance']:,.2f} ALEO, "
          f"value {data['value']:,.2f} USD, FIFO cost {data['cost_fifo']:,.2f} USD, P&L {data['pnl']:,.2f} USD")
    fc = data["forecast_12m"]["scenarios"]
    print("  12-month outlook (speculative): " + "; ".join(
        f"{v['label']} {v['value_12m']:,.0f} USD / {v['stack_12m']:,.0f} ALEO @ {v['target_price']}" for v in fc.values()))
    if args.push:
        push_to_github(data["as_of_label"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
