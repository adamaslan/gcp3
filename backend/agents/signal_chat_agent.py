"""Per-ticker signal-explain chat agent (interactivity Axis 2, ask-anything tool use).

Lets a user ask a free-form question about one ticker's live signal
("why bullish?", "what would flip this bearish?") without letting the model
guess from training data alone. The signal is looked up first and handed to the model, which is
one of OpenRouter's $0 models (llm.legacy_client's free chain, no paid fallback).
"""
from __future__ import annotations

import asyncio
import json
import logging

from agents.base import _explain_signal
from llm import legacy_client

logger = logging.getLogger(__name__)


class SignalChatAgent:
    """Answers a free-form question about one ticker's live scored signal."""

    TIMEOUT_SECONDS: float = 25.0

    async def ask(self, ticker: str, question: str) -> tuple[str, bool, int]:
        """Answer a question about a ticker's signal.

        Returns:
            Tuple of (answer text, fallback_used, tool_call_count). The signal
            lookup counts as the one tool call. Without real signal data no
            model is asked, so the answer can never be invented from nothing.
        """
        data = await _explain_signal(ticker)
        if "error" in data:  # str(exc) can be empty, so test for the key
            logger.warning("signal_chat_no_data ticker=%s error=%s", ticker, data["error"])
            return (
                "I wasn't able to look up that signal's real data just now. "
                "Please try again.",
                True,
                0,
            )

        prompt = (
            "You are a financial signal explainer. Answer the question using only "
            "the signal data below. If the data does not answer it, say so. Do not "
            "invent prices, news or indicators, and do not give personal financial "
            "advice. Reply in plain text, at most 120 words.\n\n"
            f"Signal data: {json.dumps(data, default=str)}\n\n"
            f"Question: {question}"
        )
        try:
            answer = (
                await asyncio.wait_for(
                    legacy_client._call_openrouter(prompt), timeout=self.TIMEOUT_SECONDS
                )
            ).strip()
        except Exception as exc:  # noqa: BLE001 - any model failure degrades to the data
            logger.warning("signal_chat_llm_failed ticker=%s error=%s", ticker, exc)
            answer = ""

        if not answer:
            return (
                f"The explainer is unavailable right now. Current signal for {ticker}: "
                f"{data.get('action')}, {data.get('bull_count')} bullish and "
                f"{data.get('bear_count')} bearish signals.",
                True,
                1,
            )
        return answer, False, 1
