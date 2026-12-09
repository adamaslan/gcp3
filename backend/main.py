"""GCP3 Finance API — 8 consolidated public endpoints."""
import asyncio
import logging
import os
import time
from typing import Optional

import httpx
import jwt
import stripe
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from pydantic import BaseModel, Field
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token as google_id_token

from industry import audit_etf_history, compute_returns, get_industry_data, seed_etf_history, INDUSTRIES
from morning import get_morning_brief
from screener import get_screener_data, build_screener_cache
from swing_predictions import get_swing_predictions
from sector_rotation import get_sector_rotation
from earnings_radar import get_earnings_radar
from macro_pulse import get_macro_pulse
from news_sentiment import get_news_sentiment
from ai_summary import get_ai_summary, refresh_ai_summary
from technical_signals import get_technical_signals
from industry_returns import get_industry_returns
from market_summary import get_market_summary
from daily_blog import get_daily_blog, refresh_daily_blog
from blog_reviewer import get_blog_review, refresh_blog_review
from correlation_article import get_correlation_article, refresh_correlation_article
from story_picker import get_story_article, refresh_story_article
from portfolio_analyzer import get_portfolio_analysis, to_health_contract
from firestore import db as firestore_db, write_checkpoint, read_checkpoint
from archiver import archive_expired_docs, ArchiveError
from data_client import fh_429_stats, get_quotes_yf_batch
from market_calendar import trading_date, is_trading_day
from datetime import date, datetime, timedelta, timezone
from contextlib import asynccontextmanager
from llm.cost_logger import get_daily_stats, top_endpoints_by_cost
from calibration.fit import load_from_gcs
from agents.swing_orchestrator import SwingOrchestrator, get_swing_run
from agents.growth_orchestrator import GrowthOrchestrator, get_growth_run
from agents.signal_chat_agent import SignalChatAgent
from compliance.research_only import research_only_header_middleware
from rag.chat_service import answer_run_question
from schemas.rag import RagChatRequest
from schemas.signal_chat import SignalChatRequest, SignalChatResponse

import json as _json


class _CloudRunJsonFormatter(logging.Formatter):
    """Emit logs as single-line JSON so Cloud Logging parses severity + fields."""

    _LEVEL_MAP = {
        "DEBUG": "DEBUG",
        "INFO": "INFO",
        "WARNING": "WARNING",
        "ERROR": "ERROR",
        "CRITICAL": "CRITICAL",
    }

    def format(self, record: logging.LogRecord) -> str:
        entry: dict = {
            "severity": self._LEVEL_MAP.get(record.levelname, "DEFAULT"),
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return _json.dumps(entry)


_handler = logging.StreamHandler()
_handler.setFormatter(_CloudRunJsonFormatter())
logging.root.setLevel(logging.INFO)
logging.root.addHandler(_handler)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def timed_stage(name: str, stages: dict, completed: list, failed: list):
    """Context manager for timing and error-handling refresh stages.

    Handles timing, success/error logging, and checkpoint updates for
    each stage in the fetch/bake pipeline.
    """
    t0 = time.perf_counter()
    try:
        yield
        stages[name] = {"status": "ok", "ms": round((time.perf_counter() - t0) * 1000)}
        completed.append(name)
    except Exception as exc:
        logger.warning("refresh stage %s error: %s", name, exc)
        stages[name] = {"status": "error", "detail": str(exc)}
        failed.append(name)


APP_VERSION = "2.1.0"
app = FastAPI(title="GCP3 Finance API", version=APP_VERSION)

# ── Stripe config ─────────────────────────────────────────────────────────────
stripe.api_key = os.getenv("STRIPE_SECRET_KEY", "")
_STRIPE_WEBHOOK_SECRET = os.getenv("STRIPE_WEBHOOK_SECRET", "")
# Create in Stripe Dashboard → Products → NuWrrrld Financial Pro → $10/mo price
_STRIPE_PRICE_ID = os.getenv("STRIPE_PRICE_ID", "")

# ── Clerk session verification ────────────────────────────────────────────────
# Frontend API domain decoded from the (public) Clerk publishable key
# pk_live_Y2xlcmsubnV3cnJybGQuY29tJA — not a secret, safe to hardcode.
# Override via CLERK_ISSUER if the instance ever changes.
_CLERK_ISSUER = os.getenv("CLERK_ISSUER", "https://clerk.nuwrrrld.com")
_clerk_jwks_client = jwt.PyJWKClient(f"{_CLERK_ISSUER}/.well-known/jwks.json", cache_keys=True)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)
app.add_middleware(GZipMiddleware, minimum_size=1000)
app.middleware("http")(research_only_header_middleware)


class AgentRunRequest(BaseModel):
    candidates: list[str] = Field(default_factory=list)
    mode: str = "manual"
    run_id: str | None = None
    include_llm: bool = False


class AgentChatBody(BaseModel):
    question: str
    ticker: str | None = None
    max_chunks: int = 6


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "version": APP_VERSION, "tools": 13}


@app.get("/debug/status")
def debug_status() -> dict:
    """Live diagnostic snapshot for the backend-debug command.

    Returns:
      - route_inventory: all registered GET/POST routes (detects deployed-code drift)
      - industry_cache: doc count + most-stale updated timestamp (detects rate-limit stalls)
      - rate_limits: Finnhub 429 rolling counter from this instance
      - gcp3_cache: count of live (non-expired) cache docs
    """
    now = datetime.now(timezone.utc)

    # Route inventory — the definitive list of what's actually registered
    routes = sorted(
        [r.path for r in app.routes if hasattr(r, "path") and r.path not in ("/openapi.json", "/docs", "/redoc")]
    )

    # industry_cache freshness
    try:
        ic_docs = list(firestore_db().collection("industry_cache").stream())
        ic_count = len(ic_docs)
        updated_times = [
            d.to_dict().get("updated") for d in ic_docs
            if d.to_dict().get("updated")
        ]
        # updated is stored as ISO string
        ic_oldest_updated = min(updated_times) if updated_times else None
        ic_newest_updated = max(updated_times) if updated_times else None
        # Age in hours of the newest write (how stale is the freshest doc?)
        ic_freshness_hours: float | None = None
        if ic_newest_updated:
            try:
                newest_dt = datetime.fromisoformat(ic_newest_updated)
                if newest_dt.tzinfo is None:
                    newest_dt = newest_dt.replace(tzinfo=timezone.utc)
                ic_freshness_hours = round((now - newest_dt).total_seconds() / 3600, 2)
            except Exception as exc:
                logger.warning("debug_status: failed to parse or calculate freshness for '%s': %s", ic_newest_updated, exc)
    except Exception as exc:
        ic_count = -1
        ic_oldest_updated = ic_newest_updated = None
        ic_freshness_hours = None
        logger.warning("debug_status: industry_cache read failed: %s", exc)

    # gcp3_cache live doc count
    try:
        live_cache_docs = list(
            firestore_db().collection("gcp3_cache")
            .where("expires_at", ">", now)
            .limit(200)
            .stream()
        )
        live_cache_keys = [d.id for d in live_cache_docs]
    except Exception as exc:
        live_cache_keys = []
        logger.warning("debug_status: gcp3_cache read failed: %s", exc)

    # Expected consolidated routes (POST-consolidation set)
    expected_routes = {"/industry-intel", "/signals", "/industry-returns", "/screener",
                       "/market-overview", "/content", "/macro-pulse"}
    missing_routes = sorted(expected_routes - set(routes))

    logger.info(
        "debug_status: routes=%d industry_cache_docs=%d ic_freshness_h=%s missing_routes=%s",
        len(routes), ic_count, ic_freshness_hours, missing_routes or "none",
    )

    return {
        "timestamp": now.isoformat(),
        "today": str(date.today()),
        "route_inventory": routes,
        "missing_expected_routes": missing_routes,
        "industry_cache": {
            "doc_count": ic_count,
            "newest_updated": ic_newest_updated,
            "oldest_updated": ic_oldest_updated,
            "freshness_hours": ic_freshness_hours,
            "stale": ic_freshness_hours is not None and ic_freshness_hours > 25,
        },
        "rate_limits": {
            "finnhub_429s": fh_429_stats(),
        },
        "gcp3_cache": {
            "live_doc_count": len(live_cache_keys),
            "live_keys": live_cache_keys,
        },
    }


def _compact_quotes(data: dict) -> dict:
    """Strip full quote payload to essential fields only (~70% smaller)."""
    compact_industries = {
        name: {
            "sector": v.get("sector"),
            "etf": v.get("etf"),
            "price": v.get("price"),
            "change_pct": v.get("change_pct"),
        }
        for name, v in data.get("industries", {}).items()
    }
    compact_row = lambda r: {
        "industry": r["industry"],
        "sector": r.get("sector"),
        "etf": r.get("etf"),
        "change_pct": r.get("change_pct"),
    }
    return {
        "date": data.get("date"),
        "total": data.get("total"),
        "industries": compact_industries,
        "leaders": [compact_row(r) for r in data.get("leaders", [])],
        "laggards": [compact_row(r) for r in data.get("laggards", [])],
    }


# ── Admin: Precompute returns from etf_store → industry_cache ────────────────
@app.post("/admin/refresh-industry-cache")
async def refresh_industry_cache(request: Request) -> dict:
    """Force-rebuild the industry_data cache, pulling 52W + returns from industry_cache.

    Bypasses the 24-hour cache TTL so that newly seeded ETF history or
    updated industry_cache documents are reflected immediately on /industry-intel.
    """
    _verify_scheduler(request)
    logger.info("POST /admin/refresh-industry-cache triggered")
    try:
        result = await get_industry_data(enrich_av=False, force=True)
        return {"industries": len(result.get("rankings", [])), "date": result.get("date")}
    except Exception as exc:
        logger.exception("POST /admin/refresh-industry-cache failed: %s", exc)
        raise HTTPException(status_code=503, detail=str(exc))


@app.post("/admin/compute-returns")
async def compute_returns_endpoint(request: Request) -> dict:
    """Precompute multi-period returns from stored ETF history into industry_cache.

    Zero Finnhub or Alpha Vantage calls. Safe to run hourly or daily via
    Cloud Scheduler. Must run after seed-etf-history has populated etf_store.
    """
    _verify_scheduler(request)
    logger.info("POST /admin/compute-returns triggered")
    try:
        result = await compute_returns()
        return result
    except Exception as exc:
        logger.exception("POST /admin/compute-returns failed: %s", exc)
        raise HTTPException(status_code=503, detail=str(exc))


# ── Admin: Purge expired cache (safety net for native TTL) ─────────────────────
@app.post("/admin/purge-cache")
async def purge_expired_cache(request: Request) -> dict:
    """Archive, then delete, expired documents from gcp3_cache collection.

    Runs nightly as a safety net alongside native Firestore TTL (Phase 1A).
    Before each batch is deleted it is first written to the GCS Parquet data
    lake (see archiver.py / docs/data-monetization-25-tips.md Tips 1-2) so
    that nightly TTL purge stops silently deleting the sellable history.
    Batches deletes to stay under Firestore's 500-operation batch limit.
    Called by Cloud Scheduler at 2:00 AM ET (6:00 AM UTC).

    Returns:
        {"deleted": int, "archived": int, "timestamp": ISO string}
    """
    _verify_scheduler(request)
    logger.info("POST /admin/purge-cache triggered")
    now = datetime.now(timezone.utc)
    deleted = 0
    archived = 0
    archive_failed = False

    try:
        # Loop until no more expired docs remain (each pass handles up to 450).
        # Each page gets its own batch, committed immediately after that
        # page's archive write succeeds — committing only at a 450-count
        # threshold (the old logic) left a partial final page's deletes
        # uncommitted, so the next query re-matched the same still-expired
        # docs and re-archived + re-queued them every iteration until the
        # threshold happened to be hit by coincidence.
        while True:
            query = (
                firestore_db().collection("gcp3_cache")
                .where("expires_at", "<", now)
                .limit(450)
            )
            snaps = list(query.stream())
            if not snaps:
                break

            try:
                archived += archive_expired_docs([(snap.id, snap.to_dict()) for snap in snaps])
            except ArchiveError as exc:
                # Archive-before-purge contract: a page that didn't reach the
                # data lake must not be deleted. Stop rather than keep
                # querying the same still-expired docs — a data-lake outage
                # should pause the purge, not spin re-attempting archival on
                # every loop iteration.
                archive_failed = True
                logger.error(
                    "purge-cache: archive failed for a page of %d docs, stopping "
                    "purge early (archived %d, deleted %d so far this run): %s",
                    len(snaps), archived, deleted, exc,
                )
                break

            batch = firestore_db().batch()
            for snap in snaps:
                batch.delete(snap.reference)
                deleted += 1
            batch.commit()

        logger.info("purge-cache: archived %d, deleted %d expired documents", archived, deleted)
        result = {"deleted": deleted, "archived": archived, "timestamp": now.isoformat()}
        if archive_failed:
            result["archive_failed"] = True
        return result
    except Exception as exc:
        logger.exception("POST /admin/purge-cache failed: %s", exc)
        raise HTTPException(status_code=503, detail=str(exc))


# ── Public read: latest signal digest (safe for Zo to poll) ──────────────────
@app.get("/api/nwf-digest")
async def get_nwf_digest() -> dict:
    """Public read of the latest signal digest — real yfinance/Finnhub-computed
    signals for Zo (or any consumer) to fetch instead of approximating via web search."""
    doc = firestore_db().collection("nwf_digest").document("latest").get()
    if not doc.exists:
        raise HTTPException(status_code=404, detail="No digest available")
    return doc.to_dict()


# ── Stock Screener (kept — standalone, no overlap) ────────────────────────────
@app.get("/screener")
async def screener(request: Request) -> dict:
    logger.info("GET /screener from %s", request.client)
    try:
        data = await get_screener_data()
        logger.info("GET /screener success")
        return data
    except Exception as exc:
        logger.exception("GET /screener failed: %s", exc)
        raise HTTPException(status_code=503, detail="Service temporarily unavailable")


# ── Swing Trade Predictions ───────────────────────────────────────────────────
@app.get("/swing-predictions")
async def swing_predictions(
    request: Request,
    universe: str | None = Query(default=None),
    top_n: int = Query(default=10, ge=1, le=50),
    period: str = Query(default="450d"),
    force_refresh: bool = Query(default=False),
) -> dict:
    """Momentum-based swing trade predictions for 2-week to 1-month horizon.

    Uses technical indicators (RSI, Stochastic, MACD, ADX, Bollinger Bands)
    and momentum (10d, 21d rate of change) to predict 10 buy and 10 sell candidates.
    """
    logger.info("GET /swing-predictions from %s", request.client)
    try:
        data = await get_swing_predictions(universe=universe, top_n=top_n, period=period, force_refresh=force_refresh)
        logger.info("GET /swing-predictions success: %d buy, %d sell",
                    len(data.get("buy_candidates", [])), len(data.get("sell_candidates", [])))
        return data
    except Exception as exc:
        logger.exception("GET /swing-predictions failed: %s", exc)
        raise HTTPException(status_code=503, detail="Service temporarily unavailable")


# ── Swing + Growth Research Agents ────────────────────────────────────────────
@app.post("/agents/swing/run")
async def run_swing_agent(body: AgentRunRequest) -> dict:
    try:
        candidates = body.candidates or ["AAPL", "MSFT", "NVDA"]
        run = await SwingOrchestrator().run(candidates=candidates, mode=body.mode, run_id=body.run_id)
        return run.model_dump(mode="json")
    except Exception as exc:
        logger.exception("POST /agents/swing/run failed: %s", exc)
        raise HTTPException(status_code=503, detail="Swing research run failed")


@app.get("/agents/swing/{run_id}")
async def read_swing_agent_run(run_id: str) -> dict:
    data = get_swing_run(run_id)
    if data is None:
        raise HTTPException(status_code=404, detail="Swing run not found")
    return data


@app.post("/agents/swing/{run_id}/chat")
async def chat_swing_agent_run(run_id: str, body: AgentChatBody) -> dict:
    response = await answer_run_question(RagChatRequest(run_id=run_id, question=body.question, ticker=body.ticker, system="swing", max_chunks=body.max_chunks))
    return response.model_dump(mode="json")


@app.post("/agents/growth/run")
async def run_growth_agent(body: AgentRunRequest) -> dict:
    try:
        candidates = body.candidates or ["AAPL", "MSFT", "NVDA"]
        run = await GrowthOrchestrator().run(candidates=candidates, run_id=body.run_id)
        return run.model_dump(mode="json")
    except Exception as exc:
        logger.exception("POST /agents/growth/run failed: %s", exc)
        raise HTTPException(status_code=503, detail="Growth research run failed")


@app.get("/agents/growth/{run_id}")
async def read_growth_agent_run(run_id: str) -> dict:
    data = get_growth_run(run_id)
    if data is None:
        raise HTTPException(status_code=404, detail="Growth run not found")
    return data


@app.post("/agents/growth/{run_id}/chat")
async def chat_growth_agent_run(run_id: str, body: AgentChatBody) -> dict:
    response = await answer_run_question(RagChatRequest(run_id=run_id, question=body.question, ticker=body.ticker, system="growth", max_chunks=body.max_chunks))
    return response.model_dump(mode="json")


@app.post("/signals/{ticker}/chat")
async def chat_signal(ticker: str, body: SignalChatRequest) -> SignalChatResponse:
    """Ask a free-form question about one ticker's live signal.

    Interactivity Axis 2 (AI -> app): the agent must call explain_signal to
    see the real score/action/data-quality before answering, rather than
    guessing from the LLM's own training data.
    """
    ticker = ticker.upper().strip()
    try:
        answer, fallback_used, tool_calls = await SignalChatAgent().ask(ticker, body.question)
        return SignalChatResponse(
            ticker=ticker, answer=answer, tool_calls=tool_calls, fallback_used=fallback_used,
        )
    except Exception as exc:
        logger.exception("POST /signals/%s/chat failed: %s", ticker, exc)
        raise HTTPException(status_code=503, detail="Signal chat temporarily unavailable")


# ── Earnings Radar (kept — used internally by /market-overview + /macro proxy) ─
@app.get("/earnings-radar")
async def earnings_radar(request: Request) -> dict:
    logger.info("GET /earnings-radar from %s", request.client)
    try:
        data = await get_earnings_radar()
        logger.info("GET /earnings-radar success")
        return data
    except Exception as exc:
        logger.exception("GET /earnings-radar failed: %s", exc)
        raise HTTPException(status_code=503, detail="Service temporarily unavailable")


# ── Macro Pulse (kept — used internally by /macro proxy) ─────────────────────
@app.get("/macro-pulse")
async def macro_pulse(request: Request) -> dict:
    logger.info("GET /macro-pulse from %s", request.client)
    try:
        data = await get_macro_pulse()
        logger.info("GET /macro-pulse success")
        return data
    except Exception as exc:
        logger.exception("GET /macro-pulse failed: %s", exc)
        raise HTTPException(status_code=503, detail="Service temporarily unavailable")


# ── Scheduler auth helper ─────────────────────────────────────────────────────
_EXPECTED_AUDIENCE = os.environ.get("SCHEDULER_EXPECTED_AUDIENCE")
_EXPECTED_SA = os.environ.get("SCHEDULER_EXPECTED_SA")

if not _EXPECTED_AUDIENCE or not _EXPECTED_SA:
    logger.warning(
        "Scheduler OIDC variables (SCHEDULER_EXPECTED_AUDIENCE/SA) are missing. "
        "OIDC auth will fail unless SCHEDULER_SECRET is used for manual override."
    )

def _verify_scheduler(request: Request) -> None:
    """Verify Cloud Scheduler OIDC token from Authorization header.

    Validates:
    - Token is a valid Google-signed JWT
    - Audience matches this Cloud Run service URL
    - Email claim matches the dedicated scheduler service account
    Raises 401 on any failure. Falls back to SCHEDULER_SECRET env var for
    local/manual testing when the Authorization header is absent.
    """
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        bearer = auth_header[len("Bearer "):]
        try:
            claims = google_id_token.verify_oauth2_token(
                bearer,
                google_requests.Request(),
                audience=_EXPECTED_AUDIENCE,
            )
        except Exception as exc:
            logger.warning("Scheduler OIDC token verification failed: %s", exc)
            raise HTTPException(status_code=401, detail="Unauthorized")
        if claims.get("email") != _EXPECTED_SA:
            logger.warning("Scheduler token email mismatch: %s", claims.get("email"))
            raise HTTPException(status_code=401, detail="Unauthorized")
        return

    # Fallback: shared secret for local curl / manual testing only
    secret = os.environ.get("SCHEDULER_SECRET")
    manual_token = request.headers.get("X-Scheduler-Token")
    if not secret or manual_token != secret:
        raise HTTPException(status_code=401, detail="Unauthorized")


def _verify_clerk_session(request: Request) -> str:
    """Verify a Clerk session JWT from the Authorization header.

    Used by /checkout-session and /billing-portal so the caller's identity
    (clerk_user_id) is cryptographically derived from a signed session token
    instead of trusted from the request body — closes the IDOR where any
    caller could impersonate another account by supplying its ID directly.

    Returns the verified clerk_user_id (JWT `sub` claim). Raises 401 on any
    missing/invalid/expired/wrong-issuer token.
    """
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing session token")
    token = auth_header[len("Bearer "):]
    try:
        signing_key = _clerk_jwks_client.get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            issuer=_CLERK_ISSUER,
            options={"verify_aud": False},
        )
    except jwt.PyJWTError as exc:
        logger.warning("Clerk session verification failed: %s", exc)
        raise HTTPException(status_code=401, detail="Invalid session token")
    clerk_user_id = claims.get("sub")
    if not clerk_user_id:
        raise HTTPException(status_code=401, detail="Invalid session token")
    return clerk_user_id


async def _warm_backend2(client: httpx.AsyncClient, path: str) -> dict:
    """Call a backend2 endpoint for cache warming. Swallows failures gracefully."""
    backend2_url = os.environ.get("BACKEND2_URL", "").rstrip("/")
    if not backend2_url:
        logger.warning("refresh: BACKEND2_URL not set — skipping %s", path)
        return {"status": "skipped", "reason": "BACKEND2_URL not configured"}
    try:
        r = await client.get(f"{backend2_url}{path}", timeout=30)
        r.raise_for_status()
        return {"status": "ok"}
    except Exception as exc:
        logger.warning("refresh: backend2 %s failed: %s", path, exc)
        return {"status": "error", "detail": str(exc)}


# ── POST /refresh/premarket — Pre-market warmup (Cloud Scheduler, 8:30 AM ET) ──
@app.post("/refresh/premarket")
async def refresh_premarket(request: Request) -> dict:
    """Lightweight pre-market cache warm-up for early users (8:30 AM ET).

    Only warms endpoints that don't require heavy computation:
    - morning_brief (news summary, lightweight)
    - news_sentiment (social sentiment, lightweight)
    - macro_pulse (macro indicators, lightweight)

    Skips industry tracker (50 Finnhub calls), earnings radar, and AI synthesis.
    Runs 1 hour before the full morning refresh to ensure data is ready for
    early-bird traders.
    """
    _verify_scheduler(request)
    logger.info("POST /refresh/premarket started")
    stages: dict[str, dict] = {}
    overall_start = time.perf_counter()

    # Lightweight endpoints only — no heavy computation
    t0 = time.perf_counter()
    pm_names = ["morning_brief", "news_sentiment", "macro_pulse"]
    pm_results = await asyncio.gather(
        get_morning_brief(),
        get_news_sentiment(),
        get_macro_pulse(),
        return_exceptions=True,
    )
    pm_errors = [f"{n}: {r}" for n, r in zip(pm_names, pm_results) if isinstance(r, Exception)]
    if pm_errors:
        logger.warning("refresh/premarket partial errors: %s", pm_errors)
    stages["lightweight_data"] = {
        "status": "ok" if not pm_errors else ("error" if len(pm_errors) == len(pm_names) else "partial"),
        "ms": round((time.perf_counter() - t0) * 1000),
        **({"errors": pm_errors} if pm_errors else {}),
    }

    total_ms = round((time.perf_counter() - overall_start) * 1000)
    logger.info("POST /refresh/premarket complete total_ms=%d", total_ms)
    return {
        "status": "premarket_warmed",
        "stages": stages,
        "total_ms": total_ms,
    }


# ── POST /refresh/all — Morning full warm-up (Cloud Scheduler, 9:35 AM ET) ───
# DEPRECATED: Use /refresh/fetch (9:30 AM) + /refresh/bake (9:45 AM) instead.
# This monolithic endpoint duplicates API calls made by the fetch/bake pipeline,
# burning Finnhub quota and Gemini quota twice. Remove from Cloud Scheduler once
# fetch/bake is confirmed stable. Keep endpoint callable for manual fallback only.
@app.post("/refresh/all")
async def refresh_all(request: Request) -> dict:
    """Full cache warm-up in dependency order.

    DEPRECATED: Prefer /refresh/fetch + /refresh/bake (checkpoint-based pipeline).
    This endpoint doubles API usage when both pipelines run simultaneously.
    Retained for manual fallback only — remove gcp3-ai-summary-refresh scheduler
    job once fetch/bake pipeline is confirmed stable.

    Stages:
        0  Firestore readers — validate pipeline data is present (zero API cost)
        1  Independent market data — concurrent Finnhub calls
        2  Sector + screener — concurrent (Finnhub + Gemini)
        3  Industry — isolated to stay under Alpha Vantage 25-call/day limit
        4  Backend2 fan-out — scan + key Fibonacci levels via yfinance (no Finnhub quota)
        5  AI synthesis — must run last; aggregates all prior warm caches
    """
    _verify_scheduler(request)
    logger.warning(
        "DEPRECATED: POST /refresh/all called — this pipeline doubles API usage vs "
        "fetch/bake. Remove gcp3-ai-summary-refresh scheduler job to eliminate duplicate calls."
    )
    stages: dict[str, dict] = {}
    overall_start = time.perf_counter()

    # Stage 0 — Firestore readers
    t0 = time.perf_counter()
    s0_names = ["technical_signals", "market_summary"]
    s0_results = await asyncio.gather(
        get_technical_signals(),
        get_market_summary(),
        return_exceptions=True,
    )
    s0_errors = [f"{n}: {r}" for n, r in zip(s0_names, s0_results) if isinstance(r, Exception)]
    if s0_errors:
        logger.warning("refresh/all stage 0 partial errors: %s", s0_errors)
    stages["firestore_readers"] = {
        "status": "ok" if not s0_errors else ("error" if len(s0_errors) == len(s0_names) else "partial"),
        "ms": round((time.perf_counter() - t0) * 1000),
        **({"errors": s0_errors} if s0_errors else {}),
    }

    # Stage 1 — Independent market data (concurrent)
    t0 = time.perf_counter()
    s1_names = ["morning_brief", "macro_pulse", "earnings_radar", "news_sentiment"]
    s1_results = await asyncio.gather(
        get_morning_brief(),
        get_macro_pulse(),
        get_earnings_radar(),
        get_news_sentiment(),
        return_exceptions=True,
    )
    s1_errors = [f"{n}: {r}" for n, r in zip(s1_names, s1_results) if isinstance(r, Exception)]
    if s1_errors:
        logger.warning("refresh/all stage 1 partial errors: %s", s1_errors)
    stages["market_data"] = {
        "status": "ok" if not s1_errors else ("error" if len(s1_errors) == len(s1_names) else "partial"),
        "ms": round((time.perf_counter() - t0) * 1000),
        **({"errors": s1_errors} if s1_errors else {}),
    }

    # Stage 2 — Sector rotation + screener (concurrent)
    t0 = time.perf_counter()
    s2_names = ["sector_rotation", "screener"]
    s2_results = await asyncio.gather(
        get_sector_rotation(),
        build_screener_cache(),
        return_exceptions=True,
    )
    s2_errors = [f"{n}: {r}" for n, r in zip(s2_names, s2_results) if isinstance(r, Exception)]
    if s2_errors:
        logger.warning("refresh/all stage 2 partial errors: %s", s2_errors)
    stages["sector_screener"] = {
        "status": "ok" if not s2_errors else ("error" if len(s2_errors) == len(s2_names) else "partial"),
        "ms": round((time.perf_counter() - t0) * 1000),
        **({"errors": s2_errors} if s2_errors else {}),
    }

    # Stage 3 — Industry (isolated: 50 Finnhub + 10 Alpha Vantage batches)
    t0 = time.perf_counter()
    try:
        await get_industry_data(enrich_av=True)
        stages["industry"] = {"status": "ok", "ms": round((time.perf_counter() - t0) * 1000)}
    except Exception as exc:
        logger.warning("refresh/all stage 3 error: %s", exc)
        stages["industry"] = {"status": "error", "detail": str(exc)}

    # Stage 3b — Recompute multi-period returns from etf_store → industry_cache
    t0 = time.perf_counter()
    try:
        await compute_returns()
        stages["compute_returns"] = {"status": "ok", "ms": round((time.perf_counter() - t0) * 1000)}
    except Exception as exc:
        logger.warning("refresh/all stage 3b error: %s", exc)
        stages["compute_returns"] = {"status": "error", "detail": str(exc)}

    # Stage 4 — Backend2 HTTP fan-out (yfinance, no Finnhub quota consumed)
    t0 = time.perf_counter()
    async with httpx.AsyncClient(timeout=35) as b2_client:
        fib_symbols = ["SPY", "QQQ", "NVDA", "AAPL", "GLD"]
        b2_results = await asyncio.gather(
            _warm_backend2(b2_client, "/scan"),
            *[_warm_backend2(b2_client, f"/fibonacci/{sym}") for sym in fib_symbols],
        )
    b2_statuses = [r["status"] for r in b2_results]
    stages["backend2"] = {
        "status": "ok" if all(s in ("ok", "skipped") for s in b2_statuses) else "partial",
        "ms": round((time.perf_counter() - t0) * 1000),
        "endpoints": b2_statuses,
    }

    # Stage 5 — AI synthesis (must be last: reads all prior caches)
    t0 = time.perf_counter()
    try:
        summary = await refresh_ai_summary()
        stages["ai_summary"] = {"status": "ok", "ms": round((time.perf_counter() - t0) * 1000)}
    except Exception as exc:
        logger.warning("refresh/all stage 5 error: %s", exc)
        stages["ai_summary"] = {"status": "error", "detail": str(exc)}
        summary = {}

    # Stage 6 — Daily blog (Gemini — reads cached data from stages 1-2)
    t0 = time.perf_counter()
    blog_generated = False
    try:
        await refresh_daily_blog()
        stages["daily_blog"] = {"status": "ok", "ms": round((time.perf_counter() - t0) * 1000)}
        blog_generated = True
    except Exception as exc:
        logger.warning("refresh/all stage 6 error: %s", exc)
        stages["daily_blog"] = {"status": "error", "detail": str(exc)}

    # Stage 7 — Blog review (Gemini — depends on Stage 6)
    if blog_generated:
        t0 = time.perf_counter()
        try:
            await refresh_blog_review()
            stages["blog_review"] = {"status": "ok", "ms": round((time.perf_counter() - t0) * 1000)}
        except Exception as exc:
            logger.warning("refresh/all stage 7 error: %s", exc)
            stages["blog_review"] = {"status": "error", "detail": str(exc)}
    else:
        stages["blog_review"] = {"status": "skipped", "detail": "Stage 6 did not produce a blog"}

    # Stage 8 — Correlation article (Gemini — reads all caches, generates article)
    t0 = time.perf_counter()
    try:
        await refresh_correlation_article()
        stages["correlation_article"] = {"status": "ok", "ms": round((time.perf_counter() - t0) * 1000)}
    except Exception as exc:
        logger.warning("refresh/all stage 8 error: %s", exc)
        stages["correlation_article"] = {"status": "error", "detail": str(exc)}

    total_ms = round((time.perf_counter() - overall_start) * 1000)
    logger.info("POST /refresh/all complete total_ms=%d", total_ms)
    return {
        "status": "refreshed",
        "date": summary.get("date"),
        "stages": stages,
        "total_ms": total_ms,
    }


# ── POST /refresh/fetch — Phase 1: Data ingestion (9:30 AM ET, Mon-Fri) ────────
@app.post("/refresh/fetch")
async def refresh_fetch(request: Request) -> dict:
    """Phase 1 of Fetch-then-Bake: ingest all external data into Firestore.

    Called by Cloud Scheduler at 9:30 AM ET Mon-Fri. Skips automatically on
    non-trading days. Writes refresh_state:fetch checkpoint on completion.

    Stages:
        F0  seed_etf_history — Delta-append ETF history (yfinance)
        F1  Market data — Concurrent Finnhub calls (morning_brief, macro_pulse, earnings_radar, news_sentiment)
        F2  Sector + screener — Concurrent (sector_rotation, screener_data)
        F3  Industry data — 50 Finnhub + Alpha Vantage enrichment
        F4  Backend2 fan-out — yfinance scan + Fibonacci levels
    """
    _verify_scheduler(request)
    logger.info("POST /refresh/fetch started")

    # Guard: skip on non-trading days
    if not is_trading_day(trading_date()):
        logger.info("refresh/fetch: skipping — not a trading day")
        return {"status": "skipped", "reason": "not_trading_day"}

    stages: dict[str, dict] = {}
    overall_start = time.perf_counter()
    stages_completed: list[str] = []
    stages_failed: list[str] = []

    # Stage F0 — seed_etf_history (delta append, yfinance only)
    t0 = time.perf_counter()
    try:
        await seed_etf_history()
        stages["etf_history"] = {"status": "ok", "ms": round((time.perf_counter() - t0) * 1000)}
        stages_completed.append("etf_history")
    except Exception as exc:
        logger.warning("refresh/fetch stage F0 error: %s", exc)
        stages["etf_history"] = {"status": "error", "detail": str(exc)}
        stages_failed.append("etf_history")

    # Stage F1 — market data (concurrent Finnhub)
    t0 = time.perf_counter()
    f1_results = await asyncio.gather(
        get_morning_brief(),
        get_macro_pulse(),
        get_earnings_radar(),
        get_news_sentiment(),
        return_exceptions=True,
    )
    f1_names = ["morning_brief", "macro_pulse", "earnings_radar", "news_sentiment"]
    f1_errors = [n for n, r in zip(f1_names, f1_results) if isinstance(r, Exception)]
    for name, result in zip(f1_names, f1_results):
        if isinstance(result, Exception):
            logger.warning("refresh/fetch stage F1 %s error: %s", name, result)
    if len(f1_errors) == len(f1_names):
        stages["market_data"] = {"status": "error", "detail": f"all sources failed: {f1_errors}"}
        stages_failed.append("market_data")
    elif f1_errors:
        stages["market_data"] = {"status": "partial", "ms": round((time.perf_counter() - t0) * 1000), "failed": f1_errors}
        stages_completed.append("market_data")
    else:
        stages["market_data"] = {"status": "ok", "ms": round((time.perf_counter() - t0) * 1000)}
        stages_completed.append("market_data")

    # Stage F2 — sector + screener (concurrent)
    t0 = time.perf_counter()
    f2_results = await asyncio.gather(
        get_sector_rotation(),
        build_screener_cache(),
        return_exceptions=True,
    )
    f2_names = ["sector_rotation", "screener_data"]
    f2_errors = [n for n, r in zip(f2_names, f2_results) if isinstance(r, Exception)]
    for name, result in zip(f2_names, f2_results):
        if isinstance(result, Exception):
            logger.warning("refresh/fetch stage F2 %s error: %s", name, result)
    if len(f2_errors) == len(f2_names):
        stages["sector_screener"] = {"status": "error", "detail": f"all sources failed: {f2_errors}"}
        stages_failed.append("sector_screener")
    elif f2_errors:
        stages["sector_screener"] = {"status": "partial", "ms": round((time.perf_counter() - t0) * 1000), "failed": f2_errors}
        stages_completed.append("sector_screener")
    else:
        stages["sector_screener"] = {"status": "ok", "ms": round((time.perf_counter() - t0) * 1000)}
        stages_completed.append("sector_screener")

    # Stage F3 — industry data (50 Finnhub + AV batches)
    t0 = time.perf_counter()
    try:
        await get_industry_data(enrich_av=True)
        stages["industry"] = {"status": "ok", "ms": round((time.perf_counter() - t0) * 1000)}
        stages_completed.append("industry")
    except Exception as exc:
        logger.warning("refresh/fetch stage F3 error: %s", exc)
        stages["industry"] = {"status": "error", "detail": str(exc)}
        stages_failed.append("industry")

    # Stage F4 — backend2 fan-out (yfinance)
    t0 = time.perf_counter()
    async with httpx.AsyncClient(timeout=35) as b2_client:
        fib_symbols = ["SPY", "QQQ", "NVDA", "AAPL", "GLD"]
        b2_results = await asyncio.gather(
            _warm_backend2(b2_client, "/scan"),
            *[_warm_backend2(b2_client, f"/fibonacci/{sym}") for sym in fib_symbols],
        )
    b2_statuses = [r["status"] for r in b2_results]
    b2_ok = all(s in ("ok", "skipped") for s in b2_statuses)
    stages["backend2"] = {
        "status": "ok" if b2_ok else "partial",
        "ms": round((time.perf_counter() - t0) * 1000),
        "endpoints": b2_statuses,
    }
    if b2_ok:
        stages_completed.append("backend2")
    else:
        stages_failed.append("backend2")

    # Write checkpoint
    fetch_status = "fetch_failed" if not stages_completed else ("fetch_partial" if stages_failed else "fetch_ok")
    write_checkpoint("fetch", fetch_status, stages_completed, stages_failed)
    logger.info("POST /refresh/fetch complete status=%s stages_failed=%s", fetch_status, stages_failed)

    return {
        "status": fetch_status,
        "trading_date": str(trading_date()),
        "stages": stages,
        "total_ms": round((time.perf_counter() - overall_start) * 1000),
    }


# ── POST /refresh/bake — Phase 2: Computation (9:45 AM ET, Mon-Fri) ────────────
@app.post("/refresh/bake")
async def refresh_bake(request: Request) -> dict:
    """Phase 2 of Fetch-then-Bake: compute returns + AI synthesis from Firestore data only.

    Called by Cloud Scheduler at 9:45 AM ET Mon-Fri. Aborts with 503 if Fetch
    checkpoint is missing or failed. Skips automatically on non-trading days.

    Stages:
        B0  compute_returns — Multi-period return calculations (zero external APIs)
        B1  industry_returns_seal — Write fresh industry_returns cache (force=True overwrite)
        B2  AI summary — Gemini synthesis of all market data
        B3  Daily blog — Gemini blog generation
        B4  Blog review — Gemini review (gated on B3 success)
        B5  Correlation article — Gemini correlation analysis
    """
    _verify_scheduler(request)
    logger.info("POST /refresh/bake started")

    if not is_trading_day(trading_date()):
        logger.info("refresh/bake: skipping — not a trading day")
        return {"status": "skipped", "reason": "not_trading_day"}

    # Verify Fetch checkpoint
    checkpoint = read_checkpoint("fetch")
    today = str(trading_date())

    if checkpoint is None:
        logger.error("refresh/bake: aborted — no fetch checkpoint found")
        raise HTTPException(503, "Bake aborted: no Fetch checkpoint found")

    if checkpoint.get("trading_date") != today:
        logger.error(
            "refresh/bake: aborted — checkpoint date=%s expected=%s",
            checkpoint.get("trading_date"),
            today,
        )
        raise HTTPException(503, f"Bake aborted: checkpoint is from {checkpoint.get('trading_date')}, expected {today}")

    if checkpoint.get("status") == "fetch_failed":
        logger.error("refresh/bake: aborted — Fetch reported total failure")
        raise HTTPException(503, "Bake aborted: Fetch reported total failure")

    if checkpoint.get("status") == "fetch_partial":
        logger.warning("refresh/bake: proceeding on partial fetch — failed=%s", checkpoint.get("stages_failed"))

    stages: dict[str, dict] = {}
    overall_start = time.perf_counter()
    stages_completed: list[str] = []
    stages_failed: list[str] = []

    # Stage B0 — compute returns (zero external API calls)
    t0 = time.perf_counter()
    try:
        await compute_returns()
        stages["compute_returns"] = {"status": "ok", "ms": round((time.perf_counter() - t0) * 1000)}
        stages_completed.append("compute_returns")
    except Exception as exc:
        logger.warning("refresh/bake stage B0 error: %s", exc)
        stages["compute_returns"] = {"status": "error", "detail": str(exc)}
        stages_failed.append("compute_returns")

    # Stage B1 — seal industry_returns cache (force=True overwrites stale Stage 0 entry)
    t0 = time.perf_counter()
    try:
        await get_industry_returns(force=True)
        stages["industry_returns_seal"] = {"status": "ok", "ms": round((time.perf_counter() - t0) * 1000)}
        stages_completed.append("industry_returns_seal")
    except Exception as exc:
        logger.warning("refresh/bake stage B1 error: %s", exc)
        stages["industry_returns_seal"] = {"status": "error", "detail": str(exc)}
        stages_failed.append("industry_returns_seal")

    # Stage B2 — AI summary (reads all prior caches, no external APIs except Gemini)
    t0 = time.perf_counter()
    try:
        await refresh_ai_summary()
        stages["ai_summary"] = {"status": "ok", "ms": round((time.perf_counter() - t0) * 1000)}
        stages_completed.append("ai_summary")
    except Exception as exc:
        logger.warning("refresh/bake stage B2 error: %s", exc)
        stages["ai_summary"] = {"status": "error", "detail": str(exc)}
        stages_failed.append("ai_summary")

    # 4s gap — Gemini free-tier RPM limit; consecutive calls from B2-B6 hit 429 without it
    await asyncio.sleep(4)

    # Stage B3 — daily blog
    t0 = time.perf_counter()
    blog_generated = False
    try:
        await refresh_daily_blog()
        stages["daily_blog"] = {"status": "ok", "ms": round((time.perf_counter() - t0) * 1000)}
        stages_completed.append("daily_blog")
        blog_generated = True
    except Exception as exc:
        logger.warning("refresh/bake stage B3 error: %s", exc)
        stages["daily_blog"] = {"status": "error", "detail": str(exc)}
        stages_failed.append("daily_blog")

    # Stage B4 — blog review (gated on B3)
    if blog_generated:
        await asyncio.sleep(4)
        t0 = time.perf_counter()
        try:
            await refresh_blog_review()
            stages["blog_review"] = {"status": "ok", "ms": round((time.perf_counter() - t0) * 1000)}
            stages_completed.append("blog_review")
        except Exception as exc:
            logger.warning("refresh/bake stage B4 error: %s", exc)
            stages["blog_review"] = {"status": "error", "detail": str(exc)}
            stages_failed.append("blog_review")
    else:
        stages["blog_review"] = {"status": "skipped", "detail": "Stage B3 did not produce a blog"}

    # Stage B5 — correlation article
    await asyncio.sleep(4)
    t0 = time.perf_counter()
    try:
        await refresh_correlation_article()
        stages["correlation_article"] = {"status": "ok", "ms": round((time.perf_counter() - t0) * 1000)}
        stages_completed.append("correlation_article")
    except Exception as exc:
        logger.warning("refresh/bake stage B5 error: %s", exc)
        stages["correlation_article"] = {"status": "error", "detail": str(exc)}
        stages_failed.append("correlation_article")

    # Stage B6 — story picker (single most extreme pair)
    await asyncio.sleep(4)
    t0 = time.perf_counter()
    try:
        await refresh_story_article()
        stages["story_article"] = {"status": "ok", "ms": round((time.perf_counter() - t0) * 1000)}
        stages_completed.append("story_article")
    except Exception as exc:
        logger.warning("refresh/bake stage B6 error: %s", exc)
        stages["story_article"] = {"status": "error", "detail": str(exc)}
        stages_failed.append("story_article")

    bake_status = "bake_failed" if not stages_completed else ("bake_partial" if stages_failed else "bake_ok")
    write_checkpoint("bake", bake_status, stages_completed, stages_failed)
    logger.info("POST /refresh/bake complete status=%s", bake_status)

    return {
        "status": bake_status,
        "trading_date": today,
        "fetch_checkpoint": checkpoint.get("status"),
        "stages": stages,
        "total_ms": round((time.perf_counter() - overall_start) * 1000),
    }


# ── POST /refresh/intraday — Short-TTL refresh (noon + EOD, Mon-Fri) ─────────
@app.post("/refresh/intraday")
async def refresh_intraday(
    request: Request,
    skip_gemini: bool = Query(default=False, description="Skip Gemini sector analysis (EOD run)"),
) -> dict:
    """Refresh short-TTL endpoints only. Called at 12:00 PM ET and 4:15 PM ET Mon-Fri.

    Skips industry (24h TTL), earnings (6h TTL), and ai_summary (to-midnight TTL).
    Pass skip_gemini=true for the EOD run to avoid a 3rd daily Gemini call.
    """
    _verify_scheduler(request)
    logger.info("POST /refresh/intraday skip_gemini=%s", skip_gemini)
    stages: dict[str, dict] = {}
    overall_start = time.perf_counter()

    # Stage 1 — Concurrent: macro + news + morning (morning likely cache hit, 8h TTL)
    t0 = time.perf_counter()
    try:
        await asyncio.gather(
            get_morning_brief(),
            get_macro_pulse(),
            get_news_sentiment(),
        )
        stages["market_data"] = {"status": "ok", "ms": round((time.perf_counter() - t0) * 1000)}
    except Exception as exc:
        logger.warning("refresh/intraday stage 1 error: %s", exc)
        stages["market_data"] = {"status": "error", "detail": str(exc)}

    # Stage 2 — Concurrent: sector rotation + screener
    t0 = time.perf_counter()
    try:
        await asyncio.gather(
            get_sector_rotation(force_rule_based=skip_gemini),
            get_screener_data(),
        )
        stages["sector_screener"] = {
            "status": "ok",
            "ms": round((time.perf_counter() - t0) * 1000),
            "gemini_used": not skip_gemini,
        }
    except Exception as exc:
        logger.warning("refresh/intraday stage 2 error: %s", exc)
        stages["sector_screener"] = {"status": "error", "detail": str(exc)}

    # Stage 3 — Backend2 scan only (fibonacci 4h TTL still valid from morning)
    t0 = time.perf_counter()
    async with httpx.AsyncClient(timeout=35) as b2_client:
        scan_result = await _warm_backend2(b2_client, "/scan")
    stages["backend2_scan"] = {
        "status": scan_result["status"],
        "ms": round((time.perf_counter() - t0) * 1000),
    }

    total_ms = round((time.perf_counter() - overall_start) * 1000)
    logger.info("POST /refresh/intraday complete total_ms=%d", total_ms)
    return {"status": "refreshed", "stages": stages, "total_ms": total_ms}


# ── POST /refresh/midday-yf — A4 yfinance-primary midday refresh (12:00 PM ET) ─
@app.post("/refresh/midday-yf")
async def refresh_midday_yf(request: Request) -> dict:
    """A4 yfinance-primary midday refresh: batches all industry ETF quotes in one
    yf.download() call, avoiding the per-symbol Finnhub fan-out that causes
    correlated 429s (incident-2026-05-21).

    Flow:
        1. Single yf.download() batch for all ~50 industry ETFs
        2. Finnhub gap-fill only for symbols the batch missed
        3. Validate completeness — never promote an empty dataset
        4. Write to gcp3_cache with 'midday_yf_quotes' key (6h TTL)
        5. Write refresh_state:midday-yf checkpoint

    Returns data_status block (expected/available/failed/partial) so the frontend
    can render a freshness badge instead of silently serving stale data.
    """
    _verify_scheduler(request)
    logger.info("POST /refresh/midday-yf started")

    if not is_trading_day(trading_date()):
        logger.info("refresh/midday-yf: skipping — not a trading day")
        return {"status": "skipped", "reason": "not_trading_day"}

    overall_start = time.perf_counter()
    today = str(trading_date())

    all_etfs: list[str] = sorted({etf for sector_dict in INDUSTRIES.values() for etf in sector_dict.values()})
    expected = len(all_etfs)

    try:
        quotes = await get_quotes_yf_batch(all_etfs)
    except Exception as exc:
        logger.error("refresh/midday-yf: batch+gap-fill failed entirely: %s", exc)
        write_checkpoint("midday-yf", "fetch_failed", [], ["yf_batch"])
        raise HTTPException(status_code=503, detail=f"midday-yf: all sources failed: {exc}")

    available = len(quotes)
    failed_syms = [s for s in all_etfs if s not in quotes]
    partial = bool(failed_syms)

    if available == 0:
        logger.error("refresh/midday-yf: zero quotes returned — refusing to promote")
        write_checkpoint("midday-yf", "fetch_failed", [], ["yf_batch"])
        raise HTTPException(status_code=503, detail="midday-yf: batch returned zero quotes")

    data_status = {
        "expected": expected,
        "available": available,
        "failed": len(failed_syms),
        "partial": partial,
        "failed_symbols": failed_syms,
    }

    from firestore import set_cache
    set_cache(
        "midday_yf_quotes",
        {"quotes": quotes, "data_status": data_status, "trading_date": today},
        ttl_hours=6,
    )

    status = "fetch_partial" if partial else "fetch_ok"
    write_checkpoint(
        "midday-yf",
        status,
        stages_completed=["yf_batch"],
        stages_failed=(["gaps"] if partial else []),
        extra={"data_status": data_status},
    )

    total_ms = round((time.perf_counter() - overall_start) * 1000)
    logger.info(
        "POST /refresh/midday-yf complete status=%s available=%d/%d total_ms=%d",
        status, available, expected, total_ms,
    )
    return {
        "status": status,
        "trading_date": today,
        "data_status": data_status,
        "total_ms": total_ms,
    }


# ── GET /midday-quotes — Serve the latest midday-yf snapshot ──────────────────
@app.get("/midday-quotes")
async def get_midday_quotes() -> dict:
    """Return the latest yfinance-primary midday quote snapshot.

    Returns the cached midday_yf_quotes document, which includes the full
    data_status block so the frontend can render freshness badges.
    Raises 503 if no midday snapshot exists yet for today.
    """
    from firestore import get_cache, read_checkpoint
    cached = get_cache("midday_yf_quotes")
    if cached is None:
        raise HTTPException(status_code=503, detail="No midday-yf snapshot available yet")
    checkpoint = read_checkpoint("midday-yf")
    return {
        **cached,
        "checkpoint_status": checkpoint.get("status") if checkpoint else None,
        "checkpoint_written_at": (
            checkpoint.get("written_at").isoformat()
            if checkpoint and checkpoint.get("written_at")
            else None
        ),
    }


# ── POST /refresh/ai-summary — Legacy endpoint (kept for backwards compat) ───
@app.post("/refresh/ai-summary")
async def refresh_ai_summary_endpoint(request: Request) -> dict:
    """Legacy single-endpoint refresh. Prefer /refresh/all for full warm-up."""
    _verify_scheduler(request)
    logger.info("POST /refresh/ai-summary (legacy) triggered")
    try:
        data = await refresh_ai_summary()
        return {"status": "refreshed", "date": data.get("date")}
    except Exception as exc:
        logger.exception("POST /refresh/ai-summary failed: %s", exc)
        raise HTTPException(status_code=503, detail="Refresh failed")


# ── Industry Returns (kept — still used by /industry-returns page directly) ───
@app.get("/industry-returns")
async def industry_returns(request: Request) -> dict:
    logger.info("GET /industry-returns from %s", request.client)
    try:
        data = await get_industry_returns()
        logger.info("GET /industry-returns success")
        return data
    except Exception as exc:
        logger.exception("GET /industry-returns failed: %s", exc)
        raise HTTPException(status_code=503, detail="Service temporarily unavailable")


# ── Admin: Seed / delta-update permanent ETF price history ───────────────────
@app.post("/admin/seed-etf-history")
async def seed_etf_history_endpoint(
    request: Request,
    force: bool = False,
    symbols: str | None = None,
) -> dict:
    """Seed or delta-update permanent ETF history for all 50 industries.

    - First run: fetches full yfinance history (max), stores in etf_history/*.
    - Subsequent runs: appends only new trading days (3mo fetch, delta filter).
    - Returns per-ETF row counts.

    Query params:
        force: If true, deletes existing etf_history/{SYMBOL} docs first so the
            full-history reseed runs. Use only when audit-etf-history flagged
            corruption and a delta append cannot recover.
        symbols: Optional comma-separated symbol list to restrict the operation
            (e.g. ?symbols=HACK,CLOU,IGV). Empty/omitted = all tracked ETFs.

    Trigger manually once after deploy, then optionally add to /refresh/all.
    """
    _verify_scheduler(request)
    sym_list = [s.strip().upper() for s in symbols.split(",") if s.strip()] if symbols else None
    logger.info(
        "POST /admin/seed-etf-history triggered force=%s symbols=%s",
        force, sym_list or "all",
    )
    try:
        results = await seed_etf_history(force=force, symbols=sym_list)
        total = sum(results.values())
        logger.info("seed-etf-history complete: %d ETFs, %d total rows", len(results), total)
        return {
            "status": "ok",
            "force": force,
            "symbols": sym_list or "all",
            "etfs": len(results),
            "total_rows": total,
            "detail": results,
        }
    except Exception as exc:
        logger.exception("POST /admin/seed-etf-history failed: %s", exc)
        raise HTTPException(status_code=503, detail=str(exc))


# ── Admin: Audit ETF history vs fresh yfinance ─────────────────────────────
@app.post("/admin/audit-etf-history")
async def audit_etf_history_endpoint(
    request: Request,
    drift_threshold_pct: float = 1.0,
) -> dict:
    """Compare each stored ETF's latest close against a fresh yfinance pull.

    Surfaces silent etf_history corruption. Use the returned drifting_symbols
    list directly with POST /admin/seed-etf-history?force=true&symbols=<list>
    to remediate.

    Query params:
        drift_threshold_pct: Symbols whose stored vs yfinance latest close
            differ by more than this percentage are flagged. Default 1.0%.
    """
    _verify_scheduler(request)
    logger.info(
        "POST /admin/audit-etf-history triggered threshold=%.2f%%",
        drift_threshold_pct,
    )
    try:
        return await audit_etf_history(drift_threshold_pct=drift_threshold_pct)
    except Exception as exc:
        logger.exception("POST /admin/audit-etf-history failed: %s", exc)
        raise HTTPException(status_code=503, detail=str(exc))


# ═══════════════════════════════════════════════════════════════════════════════
# CONSOLIDATED ENDPOINTS (API Consolidation — 17 → 8)
# ═══════════════════════════════════════════════════════════════════════════════

def _latest_feed_health() -> dict | None:
    """Newest tracker-feed run summary (feed_health collection), None when unreadable.

    Additive observability: lets callers show "feed red since <date>" without
    workflow-log access. A read failure must never break the endpoint.
    """
    try:
        from firestore import db as get_db

        snaps = (
            get_db()
            .collection("feed_health")
            .order_by("__name__", direction="DESCENDING")
            .limit(1)
            .stream()
        )
        for snap in snaps:
            doc = snap.to_dict() or {}
            doc["date"] = snap.id
            return doc
    except Exception as exc:
        logger.warning("feed_health read failed (endpoint unaffected): %s", exc)
    return None


# ── /industry-intel: replaces /industry-tracker + /industry-quotes ────────────
@app.get("/industry-intel")
async def industry_intel(
    request: Request,
    view: str = Query(default="full", description="'compact' returns only sector/etf/price/change_pct"),
) -> dict:
    """Today's industry-level market intelligence.

    Merges live quotes, sector heatmap, and leaders/laggards into one payload.
    Replaces /industry-tracker and /industry-quotes. Adds `served_from_cache`,
    `stale`/`served_from` markers on degraded builds, and the newest
    tracker-feed run summary under `feed`.
    """
    logger.info("GET /industry-intel view=%s from %s", view, request.client)
    try:
        data = await get_industry_data()
        if view == "compact":
            data = _compact_quotes(data)
        else:
            data = {**data, "feed": _latest_feed_health()}
        logger.info("GET /industry-intel success")
        return data
    except Exception as exc:
        logger.exception("GET /industry-intel failed: %s", exc)
        raise HTTPException(status_code=503, detail="Service temporarily unavailable")


# ── /signals: replaces /technical-signals, adds ?scope=industries ─────────────
@app.get("/signals")
async def signals(
    request: Request,
    symbol: Optional[str] = Query(default=None, description="Single ticker, e.g. AAPL"),
    scope: Optional[str] = Query(default=None, description="'industries' returns industry-level signal aggregation"),
) -> dict:
    """Signals hub: per-ticker AI signals and/or industry-level signal aggregation.

    GET /signals                  → all ticker signals
    GET /signals?symbol=AAPL      → single ticker
    GET /signals?scope=industries → industry-level signal summary (bullish/bearish counts)
    """
    logger.info("GET /signals symbol=%s scope=%s from %s", symbol, scope, request.client)
    try:
        if scope == "industries":
            ticker_signals, industry_data = await asyncio.gather(
                get_technical_signals(symbol),
                get_industry_data(),
            )
            sector_summary = _compute_industry_signal_summary(industry_data)
            data = {**ticker_signals, "industry_signals": sector_summary}
        else:
            data = await get_technical_signals(symbol)
        logger.info("GET /signals success")
        return data
    except Exception as exc:
        logger.exception("GET /signals failed: %s", exc)
        raise HTTPException(status_code=503, detail="Service temporarily unavailable")


def _compute_industry_signal_summary(industry_data: dict) -> dict:
    """Aggregate industry ETF data into per-sector signal counts.

    Uses change_pct as a simple directional proxy: >0 = bullish, <0 = bearish.
    Full MA/RSI computation would require etf_store price history (future enhancement).
    """
    by_sector: dict[str, dict] = {}
    for name, info in industry_data.get("industries", {}).items():
        sector = info.get("sector", "Unknown")
        change_pct = info.get("change_pct") or 0.0
        bucket = by_sector.setdefault(sector, {"bullish": 0, "bearish": 0, "neutral": 0, "industries": []})
        direction = "bullish" if change_pct > 0 else ("bearish" if change_pct < 0 else "neutral")
        bucket[direction] += 1
        bucket["industries"].append({
            "industry": name,
            "etf": info.get("etf"),
            "change_pct": change_pct,
            "direction": direction,
        })
    return by_sector


# ── /market-overview: replaces /morning-brief + /ai-summary + /news-sentiment + /market-summary ──
@app.get("/market-overview")
async def market_overview(
    request: Request,
    sections: Optional[str] = Query(
        default=None,
        description="Comma-separated subset: brief,ai_summary,sentiment,history",
    ),
    days: int = Query(default=7, ge=1, le=30, description="History days for the 'history' section"),
) -> dict:
    """Daily market narrative combining morning brief, AI summary, news sentiment, and history.

    GET /market-overview                           → all sections
    GET /market-overview?sections=brief,sentiment  → specific sections only
    """
    logger.info("GET /market-overview sections=%s from %s", sections, request.client)

    requested = set(sections.split(",")) if sections else {"brief", "ai_summary", "sentiment", "history"}

    tasks: dict[str, object] = {}
    if "brief" in requested:
        tasks["brief"] = get_morning_brief()
    if "ai_summary" in requested:
        tasks["ai_summary"] = get_ai_summary()
    if "sentiment" in requested:
        tasks["sentiment"] = get_news_sentiment()
    if "history" in requested:
        tasks["history"] = get_market_summary(days)

    try:
        keys = list(tasks.keys())
        results = await asyncio.gather(*tasks.values(), return_exceptions=True)
        payload: dict = {"sections_included": keys}
        for key, result in zip(keys, results):
            if isinstance(result, Exception):
                logger.warning("market-overview section %s failed: %s", key, result)
                payload[key] = {"error": str(result)}
            else:
                payload[key] = result
        logger.info("GET /market-overview success sections=%s", keys)
        return payload
    except Exception as exc:
        logger.exception("GET /market-overview failed: %s", exc)
        raise HTTPException(status_code=503, detail="Service temporarily unavailable")


# ── /content: replaces /daily-blog + /blog-review + /correlation-article ─────
@app.get("/content")
async def content(
    request: Request,
    type: Optional[str] = Query(
        default=None,
        description="Content type: 'blog', 'review', 'correlation', or 'story'. Omit for all.",
    ),
) -> dict:
    """Content feed: AI-generated articles via ?type=blog|review|correlation|story.

    GET /content?type=blog         → was /daily-blog
    GET /content?type=review       → was /blog-review
    GET /content?type=correlation  → was /correlation-article
    GET /content?type=story        → single extreme-pair deep-dive
    GET /content                   → latest of each type
    """
    logger.info("GET /content type=%s from %s", type, request.client)
    try:
        if type == "blog":
            return await get_daily_blog()
        if type == "review":
            return await get_blog_review()
        if type == "correlation":
            return await get_correlation_article()
        if type == "story":
            return await get_story_article()

        # No type param — return all four concurrently
        blog, review, correlation, story = await asyncio.gather(
            get_daily_blog(),
            get_blog_review(),
            get_correlation_article(),
            get_story_article(),
            return_exceptions=True,
        )
        return {
            "blog": blog if not isinstance(blog, Exception) else {"error": str(blog)},
            "review": review if not isinstance(review, Exception) else {"error": str(review)},
            "correlation": correlation if not isinstance(correlation, Exception) else {"error": str(correlation)},
            "story": story if not isinstance(story, Exception) else {"error": str(story)},
        }
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except Exception as exc:
        logger.exception("GET /content failed: %s", exc)
        raise HTTPException(status_code=503, detail="Service temporarily unavailable")


# ── /signals/{ticker} — Multi-timeframe signal matrix ────────────────────────
@app.get("/signals/{ticker}")
async def ticker_signal_matrix(ticker: str, request: Request) -> dict:
    """Per-ticker multi-timeframe signal matrix (Weakness #3).

    Returns TimeframeMatrix with signals for 1D/5D/1M/3M/6M/1Y timeframes,
    alignment score, and divergence pattern.
    """
    logger.info("GET /signals/%s from %s", ticker, request.client)
    try:
        from datetime import date as _date
        from feature_store import get_features
        from signals.multi_timeframe import build_timeframe_matrix

        from history_client import daily_history

        timeframes = ["1D", "5D", "1M", "3M", "6M", "1Y"]
        feature_names = ["bollinger", "volume", "rsi", "macd", "sector_relative"]

        # Fetch 2 years of daily closes once; slice per timeframe to compute period returns
        _tf_lookback = {"1D": 2, "5D": 7, "1M": 23, "3M": 65, "6M": 130, "1Y": 253}
        hist_2y = await asyncio.to_thread(daily_history, ticker, "2y")
        closes_2y = hist_2y["Close"].dropna()

        def _period_return(closes, lookback: int) -> float:
            if len(closes) < lookback + 1:
                return 0.0
            return round((float(closes.iloc[-1]) / float(closes.iloc[-lookback - 1]) - 1) * 100, 4)

        tf_results = await asyncio.gather(
            *[get_features(ticker, _date.today(), feature_names, timeframe=tf) for tf in timeframes],
            return_exceptions=True,
        )
        features_by_tf = {}
        for tf, result in zip(timeframes, tf_results):
            change_pct = _period_return(closes_2y, _tf_lookback.get(tf, 2))
            if isinstance(result, Exception):
                logger.error("GET /signals/%s feature fetch failed tf=%s error=%s", ticker, tf, result)
                features_by_tf[tf] = {"change_pct": change_pct}
            else:
                features_by_tf[tf] = {**result, "change_pct": change_pct}
        matrix = await build_timeframe_matrix(ticker, features_by_tf)
        return matrix.model_dump()
    except Exception as exc:
        logger.exception("GET /signals/%s failed: %s", ticker, exc)
        raise HTTPException(status_code=503, detail="Service temporarily unavailable")


# ── GET /api/portfolio/health — deterministic health score ───────────────────
@app.get("/api/portfolio/health")
async def portfolio_health(tickers: str = Query("", description="Comma-separated ticker list")) -> dict:
    """Stateless, ticker-keyed portfolio health score.

    Intentionally takes no Clerk session — this is a pure function of the
    ticker list (see get_portfolio_analysis's own `portfolio:{tickers}:{date}`
    cache key). The caller (nuwrrrld-portal) resolves the user's own watchlist
    from Neon and passes it here; this endpoint has no concept of "whose"
    portfolio it is, only "which tickers." Falls back to a hardcoded 10-symbol
    default set if `tickers` is empty — callers must not present that default
    to a user as their own portfolio.
    """
    symbols = [s.strip().upper() for s in tickers.split(",") if s.strip()]
    logger.info("GET /api/portfolio/health tickers=%s", symbols or "DEFAULT_PORTFOLIO")
    try:
        raw = await get_portfolio_analysis(symbols or None)
        return to_health_contract(raw)
    except Exception as exc:
        logger.exception("GET /api/portfolio/health failed: %s", exc)
        raise HTTPException(status_code=503, detail="Service temporarily unavailable")


# ── /debug/calibration — Calibration reliability diagram data ────────────────
@app.get("/debug/calibration")
async def debug_calibration(request: Request) -> dict:
    """Latest calibration model metadata from GCS."""
    logger.info("GET /debug/calibration from %s", request.client)
    try:
        model = load_from_gcs(version=1)
        if model is None:
            return {"status": "no_model", "detail": "No calibration model found in GCS"}
        return {
            "status": "ok",
            "version": model.version,
            "n_samples": model.n_samples,
            "ece_before": model.ece_before,
            "ece_after": model.ece_after,
            "A": model.A,
            "B": model.B,
        }
    except Exception as exc:
        logger.exception("GET /debug/calibration failed: %s", exc)
        raise HTTPException(status_code=503, detail="Service temporarily unavailable")


# ── /debug/costs — Daily LLM cost stats ──────────────────────────────────────
@app.get("/debug/costs")
async def debug_costs(request: Request) -> dict:
    """Today's LLM cost breakdown by endpoint."""
    logger.info("GET /debug/costs from %s", request.client)
    try:
        stats = get_daily_stats()
        top = top_endpoints_by_cost(n=5)
        return {"daily_stats": stats, "top_endpoints": top}
    except Exception as exc:
        logger.exception("GET /debug/costs failed: %s", exc)
        raise HTTPException(status_code=503, detail="Service temporarily unavailable")


# ── /debug/evals — Latest eval run report ────────────────────────────────────
@app.get("/debug/evals")
async def debug_evals(request: Request) -> dict:
    """Run a quick baseline eval over the last 20 screener signals and return results."""
    logger.info("GET /debug/evals from %s", request.client)
    try:
        from evals.harness import EvalHarness
        from evals.variants.baseline_rule import BaselineRuleVariant
        from evals.metrics import PredictionRecord
        import hashlib, math

        # Fetch recent screener quotes and build dummy eval records (no forward returns yet)
        screener_data = await get_screener_data()
        quotes = list(screener_data.get("quotes", {}).values())[:20]

        records: list[PredictionRecord] = []
        variant = BaselineRuleVariant()
        for q in quotes:
            rec = variant.predict(q.get("symbol", "?"), date.today(), {
                "change_pct": q.get("change_pct", 0),
                "price": q.get("price", 0),
                "high": q.get("high", q.get("price", 0)),
                "low": q.get("low", q.get("price", 0)),
                "forward_return_5d": 0.0,
                "regime": "unknown",
            })
            records.append(rec)

        if not records:
            return {"status": "no_records", "detail": "No screener quotes available"}

        harness = EvalHarness(records=records)
        result = harness.run_variant(variant)
        return {
            "status": "ok",
            "variant": result.variant_name,
            "n_records": result.n_records,
            "note": "forward_return_5d=0 for all — schema/consistency metrics only until prediction ledger is populated",
            "schema_validity_rate": result.schema_validity_rate,
            "consistency": result.consistency,
            "run_at": result.run_at,
        }
    except Exception as exc:
        logger.exception("GET /debug/evals failed: %s", exc)
        raise HTTPException(status_code=503, detail="Service temporarily unavailable")


# ── Stripe: checkout session ──────────────────────────────────────────────────

class CheckoutRequest(BaseModel):
    email: str
    success_url: str = "https://financial.nuwrrrld.com/checkout/success"
    cancel_url: str = "https://financial.nuwrrrld.com/checkout/cancel"


@app.post("/checkout-session")
async def create_checkout_session(body: CheckoutRequest, request: Request):
    """Create a Stripe Checkout session for the $10/mo subscription.

    Called by the mobile app after the user taps "Subscribe". Returns a
    hosted Checkout URL the app opens in an in-app browser.

    clerk_user_id is derived from the verified Clerk session token, never
    trusted from the request body — otherwise any caller could attribute a
    paid subscription to an arbitrary account.
    """
    clerk_user_id = _verify_clerk_session(request)
    if not stripe.api_key:
        raise HTTPException(status_code=503, detail="Stripe not configured")
    if not _STRIPE_PRICE_ID:
        raise HTTPException(status_code=503, detail="STRIPE_PRICE_ID not configured")

    try:
        session = stripe.checkout.Session.create(
            payment_method_types=["card"],
            mode="subscription",
            line_items=[{"price": _STRIPE_PRICE_ID, "quantity": 1}],
            customer_email=body.email,
            metadata={"clerk_user_id": clerk_user_id},
            success_url=body.success_url + "?session_id={CHECKOUT_SESSION_ID}",
            cancel_url=body.cancel_url,
        )
        logger.info("checkout.session.created user=%s session=%s", clerk_user_id, session.id)
        return {"url": session.url, "session_id": session.id}
    except stripe.StripeError as exc:
        logger.error("stripe checkout failed user=%s error=%s", clerk_user_id, exc)
        raise HTTPException(status_code=502, detail="Checkout session creation failed")


# ── Stripe: webhook ───────────────────────────────────────────────────────────

@app.post("/webhooks/stripe")
async def stripe_webhook(request: Request):
    """Verify and process Stripe webhook events.

    Requires STRIPE_WEBHOOK_SECRET env var. Persists subscription state
    to Firestore under /users/{clerk_user_id}/subscription/current.
    """
    payload = await request.body()
    sig_header = request.headers.get("stripe-signature", "")

    if not _STRIPE_WEBHOOK_SECRET:
        logger.error("STRIPE_WEBHOOK_SECRET not set — webhook rejected")
        raise HTTPException(status_code=500, detail="Webhook secret not configured")

    try:
        event = stripe.Webhook.construct_event(payload, sig_header, _STRIPE_WEBHOOK_SECRET)
    except stripe.SignatureVerificationError:
        logger.warning("stripe webhook signature verification failed")
        raise HTTPException(status_code=400, detail="Invalid signature")
    except ValueError:
        # construct_event raises ValueError on a malformed/non-JSON body, which
        # would otherwise surface as an unhandled 500 and make Stripe retry a
        # payload that can never parse.
        logger.warning("stripe webhook payload was not valid JSON")
        raise HTTPException(status_code=400, detail="Invalid payload")

    etype = event["type"]
    data = event["data"]["object"]
    logger.info("stripe.webhook event=%s", etype)

    if etype == "checkout.session.completed":
        clerk_user_id = data.get("metadata", {}).get("clerk_user_id")
        if clerk_user_id:
            firestore_db().collection("users").document(clerk_user_id)\
                .collection("subscription").document("current").set({
                    "status": "active",
                    "plan": "pro_10_monthly",
                    "stripe_customer_id": data.get("customer"),
                    "stripe_subscription_id": data.get("subscription"),
                    "activated_at": datetime.now(timezone.utc).isoformat(),
                })
            logger.info("subscription.activated user=%s customer=%s", clerk_user_id, data.get("customer"))

    elif etype == "customer.subscription.updated":
        customer_id = data.get("customer")
        new_status = data.get("status")
        # Find user doc by stripe_customer_id
        docs = firestore_db().collection_group("subscription")\
            .where("stripe_customer_id", "==", customer_id).limit(1).stream()
        for doc in docs:
            doc.reference.update({"status": new_status, "updated_at": datetime.now(timezone.utc).isoformat()})
            logger.info("subscription.updated customer=%s status=%s", customer_id, new_status)

    elif etype == "customer.subscription.deleted":
        customer_id = data.get("customer")
        docs = firestore_db().collection_group("subscription")\
            .where("stripe_customer_id", "==", customer_id).limit(1).stream()
        for doc in docs:
            doc.reference.update({"status": "canceled", "canceled_at": datetime.now(timezone.utc).isoformat()})
            logger.info("subscription.canceled customer=%s", customer_id)

    elif etype == "invoice.payment_failed":
        logger.warning("invoice.payment_failed customer=%s", data.get("customer"))

    return {"ok": True}


# ── Stripe: billing portal ────────────────────────────────────────────────────

class BillingPortalRequest(BaseModel):
    return_url: str = "https://financial.nuwrrrld.com"


@app.post("/billing-portal")
async def billing_portal(body: BillingPortalRequest, request: Request):
    """Create a Stripe Billing Portal session for self-serve subscription management.

    stripe_customer_id is looked up server-side from the caller's own
    subscription doc (keyed by the verified Clerk session), never trusted
    from the request body — otherwise any caller could open another user's
    billing portal by supplying their Stripe customer ID.
    """
    clerk_user_id = _verify_clerk_session(request)
    if not stripe.api_key:
        raise HTTPException(status_code=503, detail="Stripe not configured")

    sub_doc = firestore_db().collection("users").document(clerk_user_id)\
        .collection("subscription").document("current").get()
    if not sub_doc.exists or not sub_doc.to_dict().get("stripe_customer_id"):
        raise HTTPException(status_code=404, detail="No subscription found for this account")
    stripe_customer_id = sub_doc.to_dict()["stripe_customer_id"]

    try:
        session = stripe.billing_portal.Session.create(
            customer=stripe_customer_id,
            return_url=body.return_url,
        )
        return {"url": session.url}
    except stripe.StripeError as exc:
        logger.error("stripe billing portal failed customer=%s error=%s", stripe_customer_id, exc)
        raise HTTPException(status_code=502, detail="Billing portal session creation failed")


if __name__ == "__main__":
    # Local dev entry point. Prod (Cloud Run / Docker) starts uvicorn via the
    # container CMD, not this block. Pair with CACHE_BACKEND=sqlite to run without
    # any GCP project or Firestore access — see run_local.sh.
    import uvicorn

    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=int(os.getenv("PORT", "8080")),
        reload=bool(os.getenv("RELOAD")),
    )
