#!/usr/bin/env python3
"""
fetch_candles.py — download historical BTC candles into backtest.py's format.

Run this where outbound internet / Coinbase is reachable (e.g. the paper VM or
any laptop). The Claude sandbox cannot reach exchange hosts, so fetch here and
hand the CSV to the harness (commit it to the repo branch, or attach it).

Example:
  python fetch_candles.py --days 365 --granularity 3600 --out btc_1h.csv
  python fetch_candles.py --days 365 --granularity 21600 --out btc_6h.csv

Output: CSV with header `start,open,high,low,close,volume`, ascending time,
which `backtest.py --candles btc_1h.csv` reads directly.

Source: Coinbase Exchange public market-data API (no auth, read-only). Returns
at most 300 candles per request as [time, low, high, open, close, volume];
this paginates backwards and sorts ascending.
"""
from __future__ import annotations

import argparse
import csv
import json
import time
import urllib.request
from datetime import datetime, timedelta, timezone

API = "https://api.exchange.coinbase.com/products/{product}/candles"


def fetch_window(product: str, granularity: int, start: datetime, end: datetime) -> list:
    url = (API.format(product=product)
           + f"?granularity={granularity}"
           + f"&start={start.isoformat()}&end={end.isoformat()}")
    req = urllib.request.Request(url, headers={"User-Agent": "larry-backtest-fetch"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)  # list of [time, low, high, open, close, volume]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--product", default="BTC-USD")
    ap.add_argument("--days", type=int, default=365)
    ap.add_argument("--granularity", type=int, default=3600,
                    help="candle seconds: 60,300,900,3600,21600,86400")
    ap.add_argument("--out", default="btc_candles.csv")
    args = ap.parse_args()

    end = datetime.now(timezone.utc)
    start = end - timedelta(days=args.days)
    span = timedelta(seconds=args.granularity * 300)  # 300-candle pages

    rows: dict = {}  # dedupe by time
    cursor = start
    pages = 0
    while cursor < end:
        w_end = min(cursor + span, end)
        try:
            data = fetch_window(args.product, args.granularity, cursor, w_end)
            for c in data:
                rows[int(c[0])] = c
            pages += 1
            if pages % 20 == 0:
                print(f"  ...{pages} pages, {len(rows)} candles")
        except Exception as exc:
            print(f"  page {cursor.isoformat()} failed: {exc}")
        cursor = w_end
        time.sleep(0.34)  # be gentle with the public endpoint

    ordered = sorted(rows.values(), key=lambda c: c[0])
    with open(args.out, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["start", "open", "high", "low", "close", "volume"])
        for t, low, high, op, close, vol in ordered:
            w.writerow([int(t), op, high, low, close, vol])
    if ordered:
        first = datetime.fromtimestamp(ordered[0][0], timezone.utc).date()
        last = datetime.fromtimestamp(ordered[-1][0], timezone.utc).date()
        print(f"wrote {len(ordered)} candles to {args.out}  ({first} -> {last})")
    else:
        print("no candles fetched")


if __name__ == "__main__":
    main()
