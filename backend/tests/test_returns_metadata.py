"""Return provenance metadata for the portal's ranking gate.

nuwrrrld-portal's adaptReturns (lib/shared/signalReturns.ts) ranks only
returns whose metadata carries verified interval dates and a known price
basis. /signals emitted values with return_metadata=null, so the portal's
return sorts showed "0 eligible, 54 withheld" while displaying the values
(2026-12-08 production finding). These pin compute_returns_detailed's
metadata contract and _score_etf's pass-through.
"""
from datetime import datetime, timedelta

import pandas as pd

import etf_store
import technical_signals


def _daily_history(days: int, end: datetime, start_price: float = 100.0, daily_step: float = 0.1) -> pd.DataFrame:
    """Synthetic daily bars, newest first after compute's own sort."""
    dates = [end - timedelta(days=i) for i in range(days, -1, -1)]
    prices = [start_price + daily_step * i for i in range(len(dates))]
    df = pd.DataFrame({"adjusted_close": prices, "volume": [1000] * len(dates)},
                      index=pd.to_datetime(dates))
    # load_history's contract: newest bar first.
    return df.sort_index(ascending=False)


def test_metadata_dates_are_the_bars_actually_used(monkeypatch):
    end = datetime(2026, 12, 8)
    monkeypatch.setattr(etf_store, "load_history", lambda symbol: _daily_history(800, end))
    detailed = etf_store.compute_returns_detailed("TEST")
    assert detailed is not None
    meta = detailed["return_metadata"]

    for period in ("1d", "1m", "1y", "ytd"):
        assert period in meta, period
        assert meta[period]["verified"] is True
        assert meta[period]["price_basis"] == "split-adjusted-close"
        assert meta[period]["end"] == "2026-12-08"

    # With daily bars the base bar lands exactly on the cutoff.
    assert meta["1d"]["start"] == "2026-12-07"
    assert meta["1m"]["start"] == "2026-11-08"
    assert meta["1y"]["start"] == "2025-12-08"
    # ytd compares against the last close before Jan 1.
    assert meta["ytd"]["start"] == "2025-12-31"


def test_metadata_intervals_satisfy_the_portal_gate(monkeypatch):
    """adaptReturns ranks only durations within [period_days, period_days+7]."""
    end = datetime(2026, 12, 8)
    monkeypatch.setattr(etf_store, "load_history", lambda symbol: _daily_history(800, end))
    meta = etf_store.compute_returns_detailed("TEST")["return_metadata"]
    for period, days in (("1d", 1), ("1m", 30), ("1y", 365)):
        start = datetime.strptime(meta[period]["start"], "%Y-%m-%d")
        end_d = datetime.strptime(meta[period]["end"], "%Y-%m-%d")
        duration = (end_d - start).days
        assert days <= duration <= days + 7, (period, duration)


def test_weekend_gap_still_marks_real_base_bar(monkeypatch):
    """No bar on the cutoff (weekend) → start is the last bar before it."""
    # Bars on weekdays only, ending Monday 2026-12-07.
    dates = pd.bdate_range("2026-01-01", "2026-12-07")
    df = pd.DataFrame({"adjusted_close": range(100, 100 + len(dates)), "volume": 1000}, index=dates)
    df = df.sort_index(ascending=False)
    monkeypatch.setattr(etf_store, "load_history", lambda symbol: df)
    meta = etf_store.compute_returns_detailed("TEST")["return_metadata"]
    # 1d cutoff is Sunday 2026-12-06; the base bar must be Friday 2026-12-04.
    assert meta["1d"]["end"] == "2026-12-07"
    assert meta["1d"]["start"] == "2026-12-04"
    duration = (datetime(2026, 12, 7) - datetime(2026, 12, 4)).days
    assert 1 <= duration <= 8  # within the portal's 1d tolerance


def test_no_metadata_for_periods_without_a_value(monkeypatch):
    """Short history: periods with no base bar get no metadata entry."""
    end = datetime(2026, 12, 8)
    monkeypatch.setattr(etf_store, "load_history", lambda symbol: _daily_history(10, end))
    detailed = etf_store.compute_returns_detailed("TEST")
    assert detailed["returns"]["1m"] is None
    assert "1m" not in detailed["return_metadata"]
    assert "1d" in detailed["return_metadata"]


def test_compute_returns_compat_shape_unchanged(monkeypatch):
    end = datetime(2026, 12, 8)
    monkeypatch.setattr(etf_store, "load_history", lambda symbol: _daily_history(400, end))
    plain = etf_store.compute_returns("TEST")
    assert isinstance(plain, dict)
    assert "1m" in plain and plain["1m"] is not None
    assert "return_metadata" not in plain


def test_score_etf_passes_return_metadata_through():
    row = {
        "etf": "TEST",
        "industry": "Testing",
        "returns": {"1d": 0.5, "1w": 1.0, "1m": 2.0, "3m": 3.0, "1y": 10.0, "6m": 5.0},
        "return_metadata": {"1m": {"start": "2026-11-08", "end": "2026-12-08",
                                   "price_basis": "split-adjusted-close", "verified": True}},
        "52w_high": 110.0,
        "52w_low": 90.0,
        "updated": "2026-12-08T00:00:00+00:00",
    }
    entry = technical_signals._score_etf(row, 1, 54)
    assert entry["return_metadata"] == row["return_metadata"]


def test_score_etf_defaults_metadata_to_empty_object():
    row = {"etf": "TEST", "industry": "Testing",
           "returns": {"1d": 0.5, "1w": 1.0, "1m": 2.0, "3m": 3.0, "1y": 10.0, "6m": 5.0}}
    entry = technical_signals._score_etf(row, 1, 54)
    assert entry["return_metadata"] == {}
