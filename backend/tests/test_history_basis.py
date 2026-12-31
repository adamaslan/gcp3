"""A split must not be appended onto pre-split history, and a half-written seed
must not look complete."""
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

import etf_store


def _df(rows):
    return pd.DataFrame(
        {"adjusted_close": [c for _, c in rows], "volume": [1] * len(rows)},
        index=pd.to_datetime([d for d, _ in rows]),
    )


def _append(stored, incoming):
    prices = [{"date": d, "adjusted_close": c, "volume": 1} for d, c in stored]
    meta = {"symbol": "T", "last_date": stored[-1][0], "total_days": len(stored),
            "storage_mode": "embedded"}
    ref = MagicMock()
    ref.get.return_value.exists = True
    ref.get.return_value.to_dict.return_value = {**meta, "prices": prices}
    with patch.object(etf_store, "_db") as db, \
            patch.object(etf_store, "get_metadata", return_value=meta):
        db.return_value.collection.return_value.document.return_value = ref
        try:
            return etf_store.append_daily("T", _df(incoming)), ref
        except ValueError:
            return "refused", ref


DAYS = [f"2026-09-{d:02d}" for d in range(1, 11)]


def test_split_is_refused_and_nothing_is_written():
    stored = [(d, 300.0) for d in DAYS]
    result, ref = _append(stored, [(d, 100.0) for d in DAYS] + [("2026-09-11", 101.0)])
    assert result == "refused"
    ref.update.assert_not_called()


def test_dividend_restatement_still_appends():
    stored = [(d, 100.0) for d in DAYS]
    result, _ = _append(stored, [(d, 99.4) for d in DAYS] + [("2026-09-11", 101.0)])
    assert result == 1


def test_one_bad_overlap_tick_does_not_block():
    stored = [(d, 100.0) for d in DAYS]
    incoming = [(d, 100.0) for d in DAYS[:-1]] + [(DAYS[-1], 5000.0), ("2026-09-11", 101.0)]
    assert _append(stored, incoming)[0] == 1


def test_old_break_already_in_series_does_not_block():
    stored = [(d, 300.0) for d in DAYS[:4]] + [(d, 100.0) for d in DAYS[4:]]
    assert _append(stored, [(d, 100.0) for d in DAYS] + [("2026-09-11", 101.0)])[0] == 1


def test_failed_chunk_commit_leaves_no_seed_metadata():
    dates = pd.date_range("2016-01-01", periods=2100, freq="D")
    frame = pd.DataFrame({"adjusted_close": 1.0, "volume": 1}, index=dates)
    with patch.object(etf_store, "_db") as db:
        doc = db.return_value.collection.return_value.document.return_value
        db.return_value.batch.return_value.commit.side_effect = RuntimeError("boom")
        with pytest.raises(RuntimeError):
            etf_store.store_history("T", frame)
    doc.set.assert_not_called()
