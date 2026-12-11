"""Deferred dependencies must fail the request, not masquerade as no signals."""
import builtins
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

import main


@pytest.fixture
def dependencies(monkeypatch):
    """Keep requests deterministic and offline, without requiring heavy packages."""
    ticker = Mock(side_effect=AssertionError("dependency validation must precede fetch"))
    modules = {
        "pandas": SimpleNamespace(),
        "yfinance": SimpleNamespace(Ticker=ticker),
        "ta.momentum": SimpleNamespace(
            RSIIndicator=Mock(), StochasticOscillator=Mock(), ROCIndicator=Mock(),
        ),
        "ta.trend": SimpleNamespace(
            MACD=Mock(), ADXIndicator=Mock(), EMAIndicator=Mock(), SMAIndicator=Mock(),
        ),
        "ta.volatility": SimpleNamespace(BollingerBands=Mock(), AverageTrueRange=Mock()),
    }
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)
    return modules


@pytest.mark.parametrize("dependency", [
    "pandas", "yfinance", "ta.momentum", "ta.trend", "ta.volatility",
])
@pytest.mark.parametrize("error_type", [ModuleNotFoundError, ImportError, RuntimeError])
def test_dependency_failure_returns_503(monkeypatch, dependencies, dependency, error_type):
    original_import = builtins.__import__

    def failing_import(name, *args, **kwargs):
        if name == dependency:
            raise error_type("private dependency failure detail")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", failing_import)
    response = TestClient(main.app).get("/swing-predictions?universe=AAPL,MSFT")

    assert response.status_code == 503
    assert response.json() == {"detail": "Service temporarily unavailable"}
    dependencies["yfinance"].Ticker.assert_not_called()


@pytest.mark.parametrize("history", ["empty", "short", "provider_error"])
def test_symbol_data_failures_still_return_empty_success(dependencies, history):
    frame = Mock()
    frame.empty = history == "empty"
    if history == "short":
        frame = type("ShortHistory", (list,), {"empty": False})([1])
    ticker = dependencies["yfinance"].Ticker
    ticker.side_effect = None
    if history == "provider_error":
        ticker.return_value.history.side_effect = ValueError("symbol unavailable")
    else:
        ticker.return_value.history.return_value = frame

    response = TestClient(main.app).get("/swing-predictions?universe=AAPL")

    assert response.status_code == 200
    assert response.json()["buy_candidates"] == []
    assert response.json()["sell_candidates"] == []
    assert response.json()["total_analyzed"] == 0
    ticker.assert_called_once_with("AAPL")


def test_startup_does_not_import_heavy_dependencies():
    script = """
import builtins
import sys
original_import = builtins.__import__
def guarded_import(name, *args, **kwargs):
    if name.split('.')[0] in {'pandas', 'yfinance', 'ta'}:
        raise AssertionError('eager dependency import: ' + name)
    return original_import(name, *args, **kwargs)
builtins.__import__ = guarded_import
import main
assert not {'pandas', 'yfinance', 'ta'}.intersection(sys.modules)
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr


def test_prepared_indicators_produce_candidates(monkeypatch):
    import pandas as pd

    prices = [100 + i * 0.2 + (i % 7) * 0.3 for i in range(300)]
    history = pd.DataFrame({
        "Close": prices,
        "High": [price + 1 for price in prices],
        "Low": [price - 1 for price in prices],
        "Volume": [100_000] * len(prices),
    })
    ticker = Mock()
    ticker.return_value.history.return_value = history
    monkeypatch.setitem(sys.modules, "yfinance", SimpleNamespace(Ticker=ticker))
    # Isolate response/scoring behavior from the indicator implementation.
    indicators = history.assign(**{name: 1.0 for name in (
        "macd", "macd_signal", "macd_hist", "stoch_k", "stoch_d",
        "sma_20", "sma_50", "momentum_10d", "momentum_21d", "atr",
        "bb_upper", "bb_lower", "volume_ratio",
    )}, rsi=50.0, adx=30.0)
    monkeypatch.setattr("swing_predictions._calculate_indicators", lambda df: indicators)

    response = TestClient(main.app).get("/swing-predictions?universe=AAPL")

    assert response.status_code == 200
    assert response.json()["total_analyzed"] == 1
    assert response.json()["analysis"]["AAPL"]["price"] == round(prices[-1], 2)
    assert response.json()["buy_candidates"][0]["symbol"] == "AAPL"
