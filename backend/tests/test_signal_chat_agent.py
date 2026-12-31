"""SignalChatAgent: grounded on real signal data, free OpenRouter chain only."""
import asyncio

from agents import signal_chat_agent as mod

DATA = {"ticker": "AAPL", "action": "HOLD", "bull_count": 3, "bear_count": 2}


def _patch(monkeypatch, data, llm):
    async def explain(ticker):
        return data

    async def paid(*_args, **_kwargs):
        raise AssertionError("must not use the Mistral fallback")

    monkeypatch.setattr(mod, "_explain_signal", explain)
    monkeypatch.setattr(mod.legacy_client, "_call_openrouter", llm)
    monkeypatch.setattr(mod.legacy_client, "_call_mistral", paid)


def _ask():
    return asyncio.run(mod.SignalChatAgent().ask("AAPL", "why hold?"))


def test_answers_from_signal_data(monkeypatch):
    seen = []

    async def llm(prompt):
        seen.append(prompt)
        return " Three bullish, two bearish. "

    _patch(monkeypatch, DATA, llm)
    assert _ask() == ("Three bullish, two bearish.", False, 1)
    assert '"action": "HOLD"' in seen[0] and "why hold?" in seen[0]


def test_no_data_means_no_model_call(monkeypatch):
    async def llm(prompt):
        raise AssertionError("model must not be asked")

    _patch(monkeypatch, {"ticker": "AAPL", "error": "no signal"}, llm)
    answer, fallback, calls = _ask()
    assert fallback and calls == 0 and "real data" in answer


def test_model_failure_returns_the_data(monkeypatch):
    async def llm(prompt):
        raise RuntimeError("all free models failed")

    _patch(monkeypatch, DATA, llm)
    answer, fallback, calls = _ask()
    assert fallback and calls == 1 and "HOLD" in answer
