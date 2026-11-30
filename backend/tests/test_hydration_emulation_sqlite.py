"""Offline persistence/replay contract for the local Firestore-compatible backend."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from unittest.mock import patch

import firestore
import pytest


def test_cache_and_fetch_checkpoint_survive_client_reopen(tmp_path, monkeypatch):
    db_path = tmp_path / "hydration-emulation.sqlite3"
    monkeypatch.setattr(firestore, "CACHE_BACKEND", "sqlite")
    monkeypatch.setenv("LOCAL_CACHE_DB", str(db_path))
    monkeypatch.setattr(firestore, "_db", None)
    firestore._MEM_CACHE.clear()
    monkeypatch.setattr(firestore, "trading_date", lambda: datetime(2026, 11, 17, tzinfo=timezone.utc).date())

    fixture_payload = {"source": "synthetic-fixture", "symbols": ["AAPL", "SPY"], "retry": 0}
    firestore.set_cache("nwf_fixture:2026-11-17", fixture_payload, ttl_hours=1)
    firestore.write_checkpoint("fetch", "fetch_partial", ["market_data"], ["synthetic_timeout"], {
        "fixture_id": "session-2026-11-17",
        "retryable": ["MSFT"],
    })

    # Force a cold-client read to prove the SQLite record, not the process cache,
    # is the source of truth for a subsequent local job invocation.
    firestore._MEM_CACHE.clear()
    firestore._db = None
    assert firestore.get_cache("nwf_fixture:2026-11-17") == fixture_payload
    checkpoint = firestore.read_checkpoint("fetch")
    assert checkpoint["trading_date"] == "2026-11-17"
    assert checkpoint["status"] == "fetch_partial"
    assert checkpoint["stages_failed"] == ["synthetic_timeout"]
    assert checkpoint["fixture_id"] == "session-2026-11-17"
    assert db_path.is_file()


def test_replaying_same_fixture_key_overwrites_deterministically(tmp_path, monkeypatch):
    monkeypatch.setattr(firestore, "CACHE_BACKEND", "sqlite")
    monkeypatch.setenv("LOCAL_CACHE_DB", str(tmp_path / "replay.sqlite3"))
    monkeypatch.setattr(firestore, "_db", None)
    firestore._MEM_CACHE.clear()

    key = "nwf_fixture:session-2026-11-17"
    firestore.set_cache(key, {"fixture_id": "session-2026-11-17", "attempt": 1})
    firestore.set_cache(key, {"fixture_id": "session-2026-11-17", "attempt": 2})
    firestore._MEM_CACHE.clear()
    firestore._db = None

    assert firestore.get_cache(key) == {"fixture_id": "session-2026-11-17", "attempt": 2}


def test_bake_route_reads_sqlite_checkpoint_and_blocks_failed_fetch(tmp_path, monkeypatch):
    pytest.importorskip("jwt")
    pytest.importorskip("google.auth")
    import main
    from fastapi.testclient import TestClient

    today = "2026-11-17"
    monkeypatch.setattr(firestore, "CACHE_BACKEND", "sqlite")
    monkeypatch.setenv("LOCAL_CACHE_DB", str(tmp_path / "route-gate.sqlite3"))
    monkeypatch.setattr(firestore, "_db", None)
    firestore._MEM_CACHE.clear()
    monkeypatch.setattr(firestore, "trading_date", lambda: datetime(2026, 11, 17, tzinfo=timezone.utc).date())
    firestore.write_checkpoint("fetch", "fetch_failed", [], ["synthetic_fixture_failure"])

    client = TestClient(main.app, raise_server_exceptions=False)
    with patch.object(main, "_verify_scheduler", return_value=None), \
         patch("main.is_trading_day", return_value=True), \
         patch("main.trading_date", return_value=datetime(2026, 11, 17, tzinfo=timezone.utc).date()):
        response = client.post("/refresh/bake", headers={"X-Scheduler-Token": "fixture-only"})

    assert response.status_code == 503
    assert "Fetch reported total failure" in response.json()["detail"]
    assert firestore.read_checkpoint("fetch")["trading_date"] == today


def test_fetch_then_bake_routes_persist_checkpoints_in_sqlite(tmp_path, monkeypatch):
    pytest.importorskip("jwt")
    pytest.importorskip("google.auth")
    import main
    from fastapi.testclient import TestClient
    from unittest.mock import AsyncMock

    today = datetime(2026, 11, 17, tzinfo=timezone.utc).date()
    monkeypatch.setattr(firestore, "CACHE_BACKEND", "sqlite")
    monkeypatch.setenv("LOCAL_CACHE_DB", str(tmp_path / "route-chain.sqlite3"))
    monkeypatch.setattr(firestore, "_db", None)
    firestore._MEM_CACHE.clear()
    monkeypatch.setattr(firestore, "trading_date", lambda: today)
    client = TestClient(main.app, raise_server_exceptions=False)

    async_mocks = [
        "seed_etf_history", "get_morning_brief", "get_macro_pulse", "get_earnings_radar",
        "get_news_sentiment", "get_sector_rotation", "build_screener_cache", "get_industry_data",
    ]
    fetch_patches = [patch(f"main.{name}", new_callable=AsyncMock, return_value={}) for name in async_mocks]
    fetch_patches.extend([
        patch("main._warm_backend2", new_callable=AsyncMock, return_value={"status": "skipped"}),
        patch.object(main, "_verify_scheduler", return_value=None),
        patch("main.is_trading_day", return_value=True),
        patch("main.trading_date", return_value=today),
    ])
    for active in fetch_patches:
        active.start()
    try:
        fetched = client.post("/refresh/fetch", headers={"X-Scheduler-Token": "fixture-only"})
    finally:
        for active in reversed(fetch_patches):
            active.stop()

    assert fetched.status_code == 200
    assert fetched.json()["status"] == "fetch_ok"
    assert firestore.read_checkpoint("fetch")["status"] == "fetch_ok"

    bake_patches = [
        patch(f"main.{name}", new_callable=AsyncMock, return_value={})
        for name in [
            "compute_returns", "get_industry_returns", "refresh_ai_summary", "refresh_daily_blog",
            "refresh_blog_review", "refresh_correlation_article", "refresh_story_article",
        ]
    ]
    bake_patches.extend([
        patch.object(main, "_verify_scheduler", return_value=None),
        patch("main.is_trading_day", return_value=True),
        patch("main.trading_date", return_value=today),
        patch("asyncio.sleep", new_callable=AsyncMock),
    ])
    for active in bake_patches:
        active.start()
    try:
        baked = client.post("/refresh/bake", headers={"X-Scheduler-Token": "fixture-only"})
    finally:
        for active in reversed(bake_patches):
            active.stop()

    assert baked.status_code == 200
    assert baked.json()["status"] == "bake_ok"
    assert baked.json()["fetch_checkpoint"] == "fetch_ok"
    assert firestore.read_checkpoint("bake")["status"] == "bake_ok"

    evidence_path = os.getenv("NWF_EMULATION_GCP_EVIDENCE_PATH")
    if evidence_path:
        path = Path(evidence_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "fixtureId": "session-2026-11-17",
            "backend": "local-firestore-sqlite-contract",
            "fetch": {"httpStatus": fetched.status_code, "status": fetched.json()["status"], "checkpoint": firestore.read_checkpoint("fetch")},
            "bake": {"httpStatus": baked.status_code, "status": baked.json()["status"], "checkpoint": firestore.read_checkpoint("bake")},
        }, default=str, indent=2) + "\n")
