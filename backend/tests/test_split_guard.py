"""Split and bad-feed guard for append_daily (fix/split-repair).

A delta fetch re-sends recent dates that are already stored. If those rows
disagree with the stored prices by a split-sized factor, the whole append is
refused, so a 3-for-1 break is never mixed into the stored history.
"""
import importlib
import math
import sys
import types
from unittest.mock import MagicMock, patch

import pandas as pd

# CI installs google-cloud-firestore; a bare local env may not. append_daily only
# needs ArrayUnion as a value, so a stub keeps these tests about the guard.
try:
    importlib.import_module("google.cloud.firestore_v1")
except ImportError:
    _stub = types.ModuleType("google.cloud.firestore_v1")
    _stub.ArrayUnion = lambda values: values
    sys.modules.setdefault("google.cloud.firestore_v1", _stub)

import etf_store  # noqa: E402


def _df(rows):
    idx = pd.to_datetime([r[0] for r in rows])
    return pd.DataFrame(
        {"adjusted_close": [r[1] for r in rows], "volume": [r[2] for r in rows]},
        index=idx,
    )


def _stored_doc(prices):
    meta = {
        "symbol": "TEST",
        "last_date": prices[-1]["date"],
        "total_days": len(prices),
        "storage_mode": "embedded",
        "prices": prices,
    }
    doc = MagicMock()
    doc.exists = True
    doc.to_dict.return_value = meta
    ref = MagicMock()
    ref.get.return_value = doc
    coll = MagicMock()
    coll.document.return_value = ref
    return meta, coll


def _run_append(prices, incoming):
    meta, coll = _stored_doc(prices)
    with patch("etf_store._db") as db, patch("etf_store.get_metadata") as gm:
        db.return_value.collection.return_value = coll
        gm.return_value = meta
        return etf_store.append_daily("TEST", incoming, source="finnhub_delta")


STORED = [
    {"date": f"2026-05-{d:02d}", "adjusted_close": 100.0 + d, "volume": 1000}
    for d in range(4, 14)
]


def test_split_sized_overlap_refuses_whole_batch():
    # Same dates re-sent after a 3-for-1 split: prices are one third.
    incoming = _df([(r["date"], r["adjusted_close"] / 3, 3000) for r in STORED]
                   + [("2026-05-14", 40.0, 3000)])
    assert _run_append(STORED, incoming) == 0


def test_dividend_sized_drift_still_appends_new_row():
    incoming = _df([(r["date"], r["adjusted_close"] * 0.99, 1000) for r in STORED]
                   + [("2026-05-14", 115.0, 1000)])
    assert _run_append(STORED, incoming) == 1


def test_too_few_overlapping_rows_is_not_judged():
    # Only two overlapping rows: below the minimum, so the guard does not decide.
    incoming = _df([("2026-05-12", 1.0, 1), ("2026-05-13", 1.0, 1), ("2026-05-14", 115.0, 1)])
    assert _run_append(STORED, incoming) == 1


def test_helper_flags_split_and_accepts_noise():
    split = [(100.0, 33.3)] * 6
    noisy = [(100.0, 101.0), (100.0, 99.0), (100.0, 100.5), (100.0, 99.5), (100.0, 100.2)]
    assert etf_store.overlap_is_inconsistent(split)
    assert not etf_store.overlap_is_inconsistent(noisy)


def test_helper_ignores_missing_prices():
    pairs = [(None, 1.0), (float("nan"), 2.0), (100.0, None), (0.0, 5.0)]
    assert not etf_store.overlap_is_inconsistent(pairs)


def test_median_ratio_handles_even_count():
    assert math.isclose(etf_store._median_ratio([(100.0, 90.0), (100.0, 110.0)]), 1.0)
