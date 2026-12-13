"""Robustness of the industry tracker feed and its page cache.

Covers: batched quote mapping, per-provider source counts, the last-good
fallback (a partial vendor outage must never overwrite a complete page with
error rows), cache-serve markers, and the per-run feed_health record.
"""
import asyncio
import os
import sys
import pytest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import feed_tracker
import industry


def _run(coro):
    """Run on a private loop; asyncio.run() would clear the global loop other tests rely on."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _quote(price=100.0, source="alpaca"):
    return {
        "price": price, "change": 1.0, "change_pct": 1.0, "high": 101.0,
        "low": 99.0, "open": 99.5, "prev_close": 99.0, "source": source,
    }


def _all_quotes(source="alpaca", missing=()):
    return {
        etf: _quote(source=source)
        for _, etf in industry._FLAT.values()
        if etf not in missing
    }


def _build(mocker_cache=None, **overrides):
    """Run get_industry_data(force=True) with every external dependency mocked."""
    quotes = overrides.get("quotes", _all_quotes())
    cache = overrides.get("cache", {})  # key -> value served by get_cache
    written = {}

    def fake_get_cache(key):
        return cache.get(key)

    def fake_set_cache(key, value, ttl_hours=1, ttl_seconds=None):
        written[key] = value

    with patch.object(industry, "get_cache", side_effect=fake_get_cache), \
            patch.object(industry, "set_cache", side_effect=fake_set_cache), \
            patch.object(industry, "get_quotes", return_value=quotes), \
            patch.object(industry, "_attach_stored_returns", lambda industries: None), \
            patch.object(industry, "get_finnhub_metrics", return_value={}), \
            patch.object(industry, "av_remaining_calls", return_value=0):
        result = _run(industry.get_industry_data(force=True))
    return result, written


def test_data_status_counts_sources():
    industries = {
        "a": {"etf": "AAA", "source": "alpaca"},
        "b": {"etf": "BBB", "source": "finnhub"},
        "c": {"etf": "CCC", "source": "alpaca"},
        "d": {"etf": "DDD", "error": "no quote"},
    }
    status = industry._data_status(industries)
    assert status["sources"] == {"alpaca": 2, "finnhub": 1}
    assert status["available"] == 3 and status["failed"] == 1


def test_batched_quotes_map_missing_etfs_to_error_rows():
    some_etf = sorted({etf for _, etf in industry._FLAT.values()})[0]
    result, written = _build(quotes=_all_quotes(missing={some_etf}))
    status = result["data_status"]
    assert status["expected"] == len(industry._FLAT)
    assert status["failed"] >= 1
    assert any("error" in row for row in result["industries"].values())


def test_good_build_updates_today_and_last_good():
    result, written = _build()
    today_key = f"industry_data:{industry.date.today()}"
    assert result["served_from_cache"] is False
    assert "built_at" in result
    assert today_key in written
    assert written[industry._LATEST_GOOD_KEY] is result or \
        written[industry._LATEST_GOOD_KEY]["date"] == result["date"]


def test_partial_build_serves_last_good_marked_stale():
    etfs = sorted({etf for _, etf in industry._FLAT.values()})
    missing = set(etfs[: max(1, int(len(etfs) * 0.5))])  # half the quotes gone
    last_good = {
        "date": "2026-12-05",
        "data_status": {"expected": len(industry._FLAT), "available": len(industry._FLAT),
                        "failed": 0, "partial": False, "failed_industries": [],
                        "sources": {"alpaca": len(industry._FLAT)}},
        "industries": {"x": {"etf": "AAA"}},
        "rankings": [{"industry": "x"}],
    }
    result, written = _build(
        quotes=_all_quotes(missing=missing),
        cache={industry._LATEST_GOOD_KEY: last_good},
    )
    assert result["stale"] is True
    assert result["served_from"] == "last_good"
    assert result["data_status"]["degraded"] is True
    assert result["data_status"]["current_attempt"]["failed"] >= len(missing) - 1
    # The degraded copy is cached under today's key so page loads don't rebuild
    today_key = f"industry_data:{industry.date.today()}"
    assert written[today_key]["stale"] is True
    # ...but the last-good pointer itself is not overwritten by the bad build
    assert industry._LATEST_GOOD_KEY not in written


def test_partial_build_without_last_good_returns_marked_partial():
    etfs = sorted({etf for _, etf in industry._FLAT.values()})
    missing = set(etfs[: max(1, int(len(etfs) * 0.5))])
    result, written = _build(quotes=_all_quotes(missing=missing))
    assert result["stale"] is True
    assert result["data_status"]["degraded"] is True
    assert result["data_status"]["available"] < result["data_status"]["expected"]


def test_cache_hit_returns_copy_marked_served_from_cache():
    cached = {"date": "2026-12-08", "data_status": {}, "industries": {}}
    today_key = f"industry_data:{industry.date.today()}"
    with patch.object(industry, "get_cache", side_effect=lambda key: cached if key == today_key else None):
        result = _run(industry.get_industry_data())
    assert result["served_from_cache"] is True
    assert "served_from_cache" not in cached  # cached object was not mutated


def test_feed_health_recorded_with_sources_and_exit_code():
    docs = {}

    class _Collection:
        def document(self, doc_id):
            return MagicMock(set=lambda doc: docs.__setitem__(doc_id, doc))

    db = MagicMock()
    db.collection = lambda name: _Collection()
    industry_data = {
        "data_status": {"expected": 54, "available": 54, "failed": 0,
                        "failed_industries": [], "sources": {"alpaca": 54}},
    }
    with patch("firestore.db", return_value=db):
        feed_tracker.record_feed_health("full", industry_data, {"fresh": 54, "tracked": 54}, 0)
    [doc] = docs.values()
    assert doc["ok"] is True and doc["exit_code"] == 0
    assert doc["quotes"]["sources"] == {"alpaca": 54}
    assert doc["quotes"]["available"] == 54
    assert doc["freshness"]["fresh"] == 54


def test_feed_health_write_failure_never_raises():
    with patch("firestore.db", side_effect=RuntimeError("no creds")):
        feed_tracker.record_feed_health("full", None, None, 1)  # must not raise


def test_run_records_health_on_quotes_only_failure():
    recorded = {}
    bad_data = {"data_status": {"expected": 54, "available": 0, "failed": 54,
                                "failed_industries": ["x"], "sources": {}}}
    with patch("industry.get_industry_data", return_value=bad_data), \
            patch.object(feed_tracker, "record_feed_health",
                         side_effect=lambda mode, data, fresh, code: recorded.update(
                             mode=mode, code=code)):
        exit_code = _run(feed_tracker.run(check_only=False, quotes_only=True))
    assert exit_code == 1
    assert recorded == {"mode": "quotes-only", "code": 1}


@pytest.mark.parametrize("quotes_only", [True, False])
def test_last_good_fallback_records_failed_current_attempt(quotes_only):
    last_good, _ = _build()
    etfs = sorted({etf for _, etf in industry._FLAT.values()})
    result, _ = _build(
        quotes=_all_quotes(source="finnhub", missing=set(etfs[:len(etfs) // 2])),
        cache={industry._LATEST_GOOD_KEY: last_good},
    )
    attempt = result["data_status"]["current_attempt"]
    assert result["data_status"]["available"] == len(industry._FLAT)
    assert result["industries"] == last_good["industries"]
    db = MagicMock()
    fresh = {"expected": "2026-12-08", "fresh": 54, "tracked": 54, "stale": []}
    with patch("industry.get_industry_data", return_value=result), \
            patch("industry.seed_etf_history", return_value={}), \
            patch("industry.compute_returns", return_value={}), \
            patch.object(feed_tracker, "measure_freshness", return_value=fresh), \
            patch("firestore.db", return_value=db):
        exit_code = _run(feed_tracker.run(check_only=False, quotes_only=quotes_only))
    doc = db.collection.return_value.document.return_value.set.call_args.args[0]
    assert exit_code == 1
    assert doc["ok"] is False
    assert doc["exit_code"] == 1
    assert doc["quotes"] == {key: attempt[key] for key in (
        "expected", "available", "sources", "failed_industries"
    )}
    assert doc["freshness"] == (None if quotes_only else fresh)
    assert "current_attempt" not in last_good["data_status"]


def test_empty_current_attempt_cannot_use_last_good_counts():
    data = {"data_status": {"expected": 54, "available": 54, "current_attempt": {}}}
    assert not feed_tracker.quotes_are_ok(data)
