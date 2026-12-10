#!/usr/bin/env python3
"""Local backtest for the BTC Ledger bot.

Replays 15-minute candles through main.py as a subprocess (same lockstep
protocol as the harness) and settles orders with the published rules:
start 1 BTC, buy/sell pct of total holdings, fill at next candle open,
0.3% fee, final positions sold at latest close with the same fee.
Score = final BTC x (1 - worst drawdown).

Data sources:
  --kit <dir>   practice dataset from the official make.fun kit
                (dataset/candles/*.ndjson.gz, USD prices; converted to
                pBTC ratios against the BTC candle of the same step)
  (default)     synthetic scenarios: trend up, trend down, chop, crash
"""
import argparse
import gzip
import json
import math
import os
import random
import subprocess
import sys

ASSETS = ("ETH", "SOL", "RAY")
FEE = 0.003
HERE = os.path.dirname(os.path.abspath(__file__))


def run_bot(steps):
    """steps: list of dicts asset -> (open, close) in pBTC. Returns decisions."""
    proc = subprocess.Popen(
        [sys.executable, os.path.join(HERE, "main.py")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    decisions = []
    t0 = 1796084100000
    for i, step in enumerate(steps):
        row = {}
        for asset in ASSETS:
            if asset not in step:
                continue
            o, c = step[asset]
            line = json.dumps({"asset": asset, "t": t0 + i * 900000,
                               "open": str(int(o)), "high": str(int(max(o, c))),
                               "low": str(int(min(o, c))), "close": str(int(c)),
                               "volume": "0"})
            proc.stdin.write(line + "\n")
            proc.stdin.flush()
            row[asset] = json.loads(proc.stdout.readline())
        decisions.append(row)
    proc.stdin.close()
    proc.wait(timeout=10)
    return decisions


def settle(steps, decisions):
    btc = 1.0
    pos = {a: 0.0 for a in ASSETS}          # units of asset
    latest = {}
    pending = []                            # (asset, action, spend_or_qty)
    equity = [1.0]
    trades = 0

    def total():
        return btc + sum(pos[a] * latest[a] for a in ASSETS if a in latest)

    for i, step in enumerate(steps):
        # fills at this step's opens, in decision order
        still = []
        for asset, action, amount in pending:
            if asset not in step:
                continue  # no candle next step: order does not fill
            o = step[asset][0] / 1e12       # BTC per unit
            if action == "buy":
                qty = amount * (1 - FEE) / o
                if qty > 0 and amount <= btc:
                    btc -= amount
                    pos[asset] += qty
                    trades += 1
            else:
                qty = min(amount, pos[asset])
                if qty > 0:
                    pos[asset] -= qty
                    btc += qty * o * (1 - FEE)
                    trades += 1
        pending = still
        for asset in ASSETS:
            if asset in step:
                latest[asset] = step[asset][1] / 1e12
        # decisions for this step
        reserved = 0.0
        for asset in ASSETS:
            d = decisions[i].get(asset, {"action": "hold"})
            if d.get("action") not in ("buy", "sell"):
                continue
            pct = d.get("pct", 0)
            if not (20 <= pct <= 100):
                continue
            e = total()
            if d["action"] == "buy":
                spend = e * pct / 100.0
                if spend > btc - reserved:
                    continue
                reserved += spend
                pending.append((asset, "buy", spend))
            else:
                qty = (e * pct / 100.0) / latest[asset]
                qty = min(qty, pos[asset])
                if qty <= 0:
                    continue
                pending.append((asset, "sell", qty))
        equity.append(total())
    # final sale at latest closes
    final = btc + sum(pos[a] * latest[a] * (1 - FEE)
                      for a in ASSETS if a in latest and pos[a] > 0)
    equity.append(final)
    peak, worst = equity[0], 0.0
    for e in equity:
        peak = max(peak, e)
        worst = max(worst, (peak - e) / peak if peak > 0 else 0.0)
    return {"final_btc": final, "worst_drawdown": worst,
            "score": final * (1 - worst), "trades": trades}


def synthetic(seed, drift, vol, crash_at=None):
    rng = random.Random(seed)
    base = {"ETH": 0.028, "SOL": 0.0012, "RAY": 0.000022}
    price = dict(base)
    steps = []
    for i in range(288):
        step = {}
        for a in ASSETS:
            o = price[a]
            shock = rng.gauss(drift, vol)
            if crash_at is not None and i == crash_at:
                shock -= 0.06
            c = o * math.exp(shock)
            step[a] = (o * 1e12, c * 1e12)
            price[a] = c
        steps.append(step)
    return steps


def kit_steps(kit_dir):
    raw = {}
    for name in ("BTC",) + ASSETS:
        path = os.path.join(kit_dir, "dataset", "candles", name + ".ndjson.gz")
        with gzip.open(path, "rt") as fh:
            raw[name] = [json.loads(line) for line in fh if line.strip()]
    steps = []
    for i in range(min(len(v) for v in raw.values())):
        btc_o, btc_c = float(raw["BTC"][i]["o"]), float(raw["BTC"][i]["c"])
        step = {}
        for a in ASSETS:
            o = float(raw[a][i]["o"]) / btc_o * 1e12
            c = float(raw[a][i]["c"]) / btc_c * 1e12
            step[a] = (o, c)
        steps.append(step)
    return steps


def report(name, steps):
    r = settle(steps, run_bot(steps))
    print(f"{name:28s} final={r['final_btc']:.6f} BTC  "
          f"maxDD={r['worst_drawdown']*100:.3f}%  "
          f"score={r['score']:.6f}  trades={r['trades']}")
    return r


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--kit", help="path to unpacked make.fun kit directory")
    args = ap.parse_args()
    if args.kit:
        report("kit practice window", kit_steps(args.kit))
    report("synthetic uptrend", synthetic(1, 0.0012, 0.004))
    report("synthetic downtrend", synthetic(2, -0.0012, 0.004))
    report("synthetic chop", synthetic(3, 0.0, 0.005))
    report("synthetic crash", synthetic(4, 0.0006, 0.004, crash_at=180))
    report("synthetic flat", synthetic(5, 0.0, 0.0005))


if __name__ == "__main__":
    main()
