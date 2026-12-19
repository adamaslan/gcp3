"""Repair stored ETF history that mixes pre-split and post-split prices.

Copy to gcp3/backend/. Dry run by default; --apply writes. Nothing is deleted:
rows are rescaled in memory, checked, backed up to JSON, then overwritten.

    python repair_split_history.py --symbol SOXX --ratio 3
    python repair_split_history.py --symbol SOXX --ratio 3 --apply

Each stored row is compared with Alpaca's split- and dividend-adjusted close.
Rows about RATIO times too high are divided by RATIO. Rows that already match
are left alone, so a second run changes nothing. Any other mismatch aborts.
"""
import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone

import httpx
import pandas as pd

import etf_store

BARS_URL = "https://data.alpaca.markets/v2/stocks/bars"
TOLERANCE = 0.15
MIN_COVERAGE_ROWS = 250


def fetch_reference(symbol: str) -> pd.Series:
    headers = {
        "APCA-API-KEY-ID": os.environ["ALPACA_API_KEY"],
        "APCA-API-SECRET-KEY": os.environ["ALPACA_API_SECRET"],
    }
    end = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    params = {"symbols": symbol, "timeframe": "1Day", "start": "2016-01-01", "end": end,
              "adjustment": "all", "feed": "sip", "limit": 10000}
    bars: list[dict] = []
    while True:
        resp = httpx.get(BARS_URL, params=params, headers=headers, timeout=60)
        resp.raise_for_status()
        body = resp.json()
        bars += (body.get("bars") or {}).get(symbol, [])
        if not body.get("next_page_token"):
            break
        params["page_token"] = body["next_page_token"]
    return pd.Series({pd.Timestamp(b["t"][:10]): float(b["c"]) for b in bars}).sort_index()


def plan_repair(stored: pd.DataFrame, reference: pd.Series, ratio: float) -> tuple[pd.DataFrame, int]:
    """Return (repaired frame, rows rescaled). Raises ValueError if anything is unexplained."""
    df = stored.sort_index().copy()
    shared = df.index.intersection(reference.index)
    if len(shared) < MIN_COVERAGE_ROWS:
        raise ValueError(f"only {len(shared)} rows overlap the reference, need {MIN_COVERAGE_ROWS}")
    observed = df.loc[shared, "adjusted_close"] / reference.loc[shared]
    needs_scaling = (observed / ratio - 1).abs() < TOLERANCE
    already_ok = (observed - 1).abs() < TOLERANCE
    unexplained = observed[~(needs_scaling | already_ok)]
    if len(unexplained):
        raise ValueError(f"{len(unexplained)} rows match neither 1x nor {ratio}x, e.g. "
                         f"{unexplained.index[0].date()} ratio={unexplained.iloc[0]:.3f}")
    # Rows with no reference bar take the state of the nearest later covered row.
    scale = needs_scaling.reindex(df.index).astype("object").bfill().ffill().astype(bool)
    df.loc[scale, "adjusted_close"] = df.loc[scale, "adjusted_close"] / ratio
    df.loc[scale, "volume"] = (df.loc[scale, "volume"] * ratio).round()
    return df, int(scale.sum())


def one_year_return(df: pd.DataFrame) -> float:
    closes = df["adjusted_close"].sort_index()
    base = closes[closes.index <= closes.index[-1] - pd.Timedelta(days=365)]
    return round((closes.iloc[-1] / base.iloc[-1] - 1) * 100, 2)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--symbol", required=True)
    parser.add_argument("--ratio", type=float, required=True, help="new shares per old share, e.g. 3")
    parser.add_argument("--apply", action="store_true", help="write the repair (default: dry run)")
    parser.add_argument("--backup-dir", default=".")
    args = parser.parse_args()
    if args.ratio <= 1 + 2 * TOLERANCE:
        parser.error("--ratio must be a forward split well above 1")

    symbol = args.symbol.upper()
    stored = etf_store.load_history(symbol)
    if stored is None:
        print(f"{symbol}: no stored history", file=sys.stderr)
        return 1
    try:
        repaired, changed = plan_repair(stored, fetch_reference(symbol), args.ratio)
    except ValueError as exc:
        print(f"{symbol}: ABORTED, nothing written: {exc}", file=sys.stderr)
        return 2

    print(f"{symbol}: rows={len(stored)} rescale={changed} "
          f"1y_before={one_year_return(stored)}% 1y_after={one_year_return(repaired)}%")
    if not changed:
        print(f"{symbol}: already consistent, nothing to do")
        return 0
    if not args.apply:
        print(f"{symbol}: DRY RUN, nothing written")
        return 0

    path = os.path.join(args.backup_dir, f"{symbol}-before.json")
    rows = [{"date": d.strftime("%Y-%m-%d"), "adjusted_close": float(r["adjusted_close"]), "volume": int(r["volume"])}
            for d, r in stored.sort_index().iterrows()]
    with open(path, "w") as fh:
        json.dump(rows, fh)
    written = etf_store.store_history(symbol, repaired, source="split_repair")
    check = etf_store.load_history(symbol)
    if check is None or len(check) != len(stored) or one_year_return(check) != one_year_return(repaired):
        print(f"{symbol}: VERIFY FAILED after write; restore from {path}", file=sys.stderr)
        return 3
    print(f"{symbol}: wrote {written} rows, backup at {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
