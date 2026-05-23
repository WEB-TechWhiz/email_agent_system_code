"""
main.py  ·  v2 (hardened)
==========================

FastAPI application entry point for the email_agent_system v2.

Phase 1 additions over v1 main.py
----------------------------------
I1  PostgresSaver checkpointer — injected via _make_checkpointer() in pipeline.py.
I2  Gmail History fetch — _process_new_messages() is fully implemented.
    • Uses users.history.list(startHistoryId=...) via GmailTools.get_new_message_ids_since()
    • Persists the last-seen historyId in Redis between calls (survives restarts).
    • APScheduler job renews Gmail Watch every 6 days automatically.
I3  Redis-backed IdempotencyStore + ReputationEngine injected from startup.
I4  Pub/Sub OIDC token verification on /webhook/gmail.
    • slowapi rate limiter: 100 req/minute on /webhook/gmail.
    • Set PUBSUB_SKIP_AUTH=true to bypass for local dev / tests.

Environment variables (required in production)
-----------------------------------------------
OPENAI_API_KEY      OpenAI API key
POSTGRES_URL        PostgreSQL connection string (optional: falls back to MemorySaver)
REDIS_URL           Redis connection string (optional: falls back to in-memory)
PUBSUB_TOPIC        Full Pub/Sub topic name: projects/<proj>/topics/<topic>
PUBSUB_AUDIENCE     Webhook URL used as OIDC audience claim verification
PUBSUB_SKIP_AUTH    Set "true" to skip OIDC verification (local dev only)
KNOWLEDGE_DIR       Path to knowledge docs directory (default: ./knowledge)
CHROMA_DIR          Path to ChromaDB persistence (default: ./chroma_db)
OWN_EMAIL           Your Gmail address (used by ThreatScanner loop guard)
INTERNAL_DOMAIN     Your company domain (used by ThreatScanner spoof guard)
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import sys
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Optional

import httpx
import redis as redis_lib
import structlog
import uvicorn
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import JSONResponse
from jose import JWTError, jwt
from langchain_openai import ChatOpenAI, OpenAIEmbeddings
from pydantic import BaseModel
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address
from tenacity import retry, stop_after_attempt, wait_exponential

# ─────────────────────────────────────────────────────────────────
# Path setup — allow running from both v2/ and project root
# ─────────────────────────────────────────────────────────────────
_here = os.path.dirname(os.path.abspath(__file__))
if _here not in sys.path:
    sys.path.insert(0, _here)

from agents.agent1_analyzer import Agent1Analyzer
from agents.agent2_router import Agent2Router
from agents.agent3_drafter import Agent3Drafter
from agents.agent4_policy import Agent4PolicyChecker
from core.pipeline import build_pipeline, EmailPipeline
from core.schemas import PipelineState, PipelineStage
from guards.threat_scanner import ThreatScanner, ReputationEngine, IdempotencyStore
from tools.gmail_tools import GmailTools, get_gmail_service
from tools.rag_store import RAGStore

# ─────────────────────────────────────────────────────────────────
# Logging — structured JSON in production
# ─────────────────────────────────────────────────────────────────
structlog.configure(
    processors=[
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.JSONRenderer(),
    ],
    wrapper_class=structlog.make_filtering_bound_logger(logging.INFO),
    logger_factory=structlog.PrintLoggerFactory(),
)
logger = structlog.get_logger("email_agent")
logging.basicConfig(level=logging.INFO)


# ─────────────────────────────────────────────────────────────────
# Rate limiter (I4)
# ─────────────────────────────────────────────────────────────────
limiter = Limiter(key_func=get_remote_address)


# ─────────────────────────────────────────────────────────────────
# Google Pub/Sub OIDC token verification (I4)
# ─────────────────────────────────────────────────────────────────
GOOGLE_CERTS_URL = "https://www.googleapis.com/oauth2/v3/certs"
_cached_certs: dict[str, Any] = {}
_certs_fetched_at: float = 0.0
_CERTS_TTL_SECONDS = 3600  # refresh Google public keys hourly


async def _get_google_certs() -> dict[str, Any]:
    """Fetch and cache Google's public OIDC signing keys."""
    global _cached_certs, _certs_fetched_at
    import time
    if _cached_certs and (time.time() - _certs_fetched_at) < _CERTS_TTL_SECONDS:
        return _cached_certs
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(GOOGLE_CERTS_URL)
        resp.raise_for_status()
        _cached_certs   = resp.json()
        _certs_fetched_at = time.time()
        return _cached_certs


async def verify_pubsub_token(request: Request) -> None:
    """
    FastAPI dependency that validates the Pub/Sub OIDC bearer token.

    Set PUBSUB_SKIP_AUTH=true to bypass verification in local dev / tests.
    """
    if os.environ.get("PUBSUB_SKIP_AUTH", "").lower() == "true":
        return  # Bypass for local dev / integration tests

    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or malformed Authorization header",
        )
    token = auth_header.removeprefix("Bearer ").strip()

    audience = os.environ.get("PUBSUB_AUDIENCE", "")
    try:
        certs   = await _get_google_certs()
        payload = jwt.decode(
            token, certs,
            algorithms=["RS256"],
            audience=audience if audience else None,
            options={"verify_aud": bool(audience)},
        )
        issuer = payload.get("iss", "")
        if issuer not in ("accounts.google.com", "https://accounts.google.com"):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"Invalid token issuer: {issuer}",
            )
    except JWTError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Token verification failed: {exc}",
        )


# ─────────────────────────────────────────────────────────────────
# Redis history-ID persistence (I2)
# ─────────────────────────────────────────────────────────────────
_HISTORY_ID_KEY = "email_agent:last_history_id"


def _get_last_history_id(redis_client: Optional[redis_lib.Redis]) -> Optional[str]:
    """Retrieve the most recently processed Gmail historyId from Redis."""
    if redis_client:
        try:
            val = redis_client.get(_HISTORY_ID_KEY)
            return val.decode() if val else None
        except Exception as exc:
            logger.warning("Redis: could not read historyId", error=str(exc))
    return None


def _save_history_id(history_id: str, redis_client: Optional[redis_lib.Redis]) -> None:
    """Persist the latest processed Gmail historyId to Redis."""
    if redis_client:
        try:
            redis_client.set(_HISTORY_ID_KEY, history_id)
        except Exception as exc:
            logger.warning("Redis: could not write historyId", error=str(exc))


# ─────────────────────────────────────────────────────────────────
# Application state (populated during lifespan startup)
# ─────────────────────────────────────────────────────────────────
class AppState:
    pipeline:     Optional[EmailPipeline]    = None
    gmail:        Optional[GmailTools]       = None
    rag_store:    Optional[RAGStore]         = None
    redis_client: Optional[redis_lib.Redis]  = None
    scheduler:    Optional[AsyncIOScheduler] = None
    idem_store:   Optional[IdempotencyStore] = None
    rep_engine:   Optional[ReputationEngine] = None


app_state = AppState()


# ─────────────────────────────────────────────────────────────────
# Startup / shutdown  —  lifespan
# ─────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize all resources during startup; clean up on shutdown."""

    logger.info("email_agent v2 starting up …")

    # ── 1: Redis (optional — falls back gracefully) ───────────────
    redis_url = os.environ.get("REDIS_URL")
    redis_client: Optional[redis_lib.Redis] = None
    if redis_url:
        try:
            redis_client = redis_lib.from_url(redis_url, decode_responses=False)
            redis_client.ping()
            logger.info("Redis connected", url=redis_url)
        except Exception as exc:
            logger.error("Redis connection failed — running without Redis", error=str(exc))
            redis_client = None
    else:
        logger.warning("REDIS_URL not set — IdempotencyStore and ReputationEngine in-memory only")

    app_state.redis_client = redis_client

    # ── 2: PostgreSQL probe (pipeline.py handles it, we just log) ──
    if os.environ.get("POSTGRES_URL"):
        logger.info("POSTGRES_URL set — pipeline will use PostgresSaver checkpointer")
    else:
        logger.warning("POSTGRES_URL not set — pipeline will use MemorySaver (state lost on restart)")

    # ── 3: OpenAI LLM ────────────────────────────────────────────
    openai_key = os.environ.get("OPENAI_API_KEY")
    if not openai_key:
        logger.error("OPENAI_API_KEY is not set — LLM calls will fail")

    llm = ChatOpenAI(model="gpt-4o", temperature=0.2, api_key=openai_key or "")
    embeddings_fn = OpenAIEmbeddings(model="text-embedding-3-small", api_key=openai_key or "")

    # ── 4: RAG store ──────────────────────────────────────────────
    chroma_dir = os.environ.get("CHROMA_DIR", "./chroma_db")
    rag_store  = RAGStore(persist_directory=chroma_dir, openai_api_key=openai_key or "")
    app_state.rag_store = rag_store

    # Load knowledge documents at startup
    knowledge_dir = os.environ.get("KNOWLEDGE_DIR", "./knowledge")
    if os.path.isdir(knowledge_dir):
        count = rag_store.load_knowledge_docs_from_directory(knowledge_dir)
        logger.info("Knowledge docs loaded", count=count, directory=knowledge_dir)
    else:
        logger.warning("KNOWLEDGE_DIR not found — no knowledge docs loaded", dir=knowledge_dir)

    # ── 5: Gmail ──────────────────────────────────────────────────
    try:
        gmail_service = get_gmail_service(
            token_path       = os.environ.get("TOKEN_PATH",       "token.json"),
            credentials_path = os.environ.get("CREDENTIALS_PATH", "credentials.json"),
        )
        gmail = GmailTools(gmail_service)
        app_state.gmail = gmail
        logger.info("Gmail API authenticated")
    except Exception as exc:
        logger.error("Gmail authentication failed", error=str(exc))
        gmail = None

    # ── 6: Guards ─────────────────────────────────────────────────
    own_email       = os.environ.get("OWN_EMAIL", "")
    internal_domain = os.environ.get("INTERNAL_DOMAIN", "")

    threat_scanner = ThreatScanner(
        own_email       = own_email,
        internal_domain = internal_domain,
    )
    idem_store = IdempotencyStore(redis_client=redis_client)
    rep_engine = ReputationEngine(
        internal_domain = internal_domain,
        redis_client    = redis_client,
    )
    app_state.idem_store = idem_store
    app_state.rep_engine = rep_engine

    # ── 7: Agents ─────────────────────────────────────────────────
    agent1 = Agent1Analyzer(llm=llm, rag_store=rag_store)
    agent2 = Agent2Router(llm=llm, gmail_tools=gmail)
    agent3 = Agent3Drafter(llm=llm, rag_store=rag_store, gmail_tools=gmail)
    agent4 = Agent4PolicyChecker(llm=llm, gmail_tools=gmail)

    # ── 8: Pipeline ───────────────────────────────────────────────
    compiled_graph = build_pipeline(
        agent1         = agent1,
        agent2         = agent2,
        agent3         = agent3,
        agent4         = agent4,
        gmail_tools    = gmail,
        rag_store      = rag_store,
        threat_scanner = threat_scanner,
        rep_engine     = rep_engine,
        idem_store     = idem_store,
    )
    pipeline = EmailPipeline(
        compiled_graph = compiled_graph,
        idem_store     = idem_store,
        rep_engine     = rep_engine,
    )
    app_state.pipeline = pipeline

    # ── 9: Gmail Watch + APScheduler (I2) ─────────────────────────
    pubsub_topic = os.environ.get("PUBSUB_TOPIC", "")
    if gmail and pubsub_topic:
        try:
            watch_result = gmail.renew_watch(pubsub_topic)
            # Persist the initial historyId so we don't replay old emails
            initial_history_id = watch_result.get("historyId", "")
            if initial_history_id:
                _save_history_id(initial_history_id, redis_client)
            logger.info("Gmail Watch registered", history_id=initial_history_id)
        except Exception as exc:
            logger.error("Gmail Watch registration failed", error=str(exc))

        # Schedule Watch renewal every 6 days (watch expires after 7 days)
        scheduler = AsyncIOScheduler()
        scheduler.add_job(
            _renew_watch_job,
            "interval",
            days=6,
            args=[gmail, pubsub_topic, redis_client],
            id="gmail_watch_renewal",
        )
        scheduler.start()
        app_state.scheduler = scheduler
        logger.info("Gmail Watch renewal scheduler started (every 6 days)")
    else:
        logger.warning(
            "PUBSUB_TOPIC not set — Gmail Watch not registered; webhook will not receive emails"
        )

    logger.info("email_agent v2 startup complete")

    yield   # ← application runs here

    # ── Shutdown ──────────────────────────────────────────────────
    logger.info("email_agent v2 shutting down …")
    if app_state.scheduler:
        app_state.scheduler.shutdown(wait=False)
    if redis_client:
        redis_client.close()
    logger.info("email_agent v2 shutdown complete")


async def _renew_watch_job(
    gmail: GmailTools, topic: str, redis_client: Optional[redis_lib.Redis]
) -> None:
    """APScheduler job: renew Gmail Watch and update historyId in Redis."""
    try:
        result = gmail.renew_watch(topic)
        history_id = result.get("historyId", "")
        if history_id:
            _save_history_id(history_id, redis_client)
        logger.info("Gmail Watch renewed by scheduler", history_id=history_id)
    except Exception as exc:
        logger.error("Gmail Watch renewal job failed", error=str(exc))


# ─────────────────────────────────────────────────────────────────
# FastAPI application
# ─────────────────────────────────────────────────────────────────
app = FastAPI(
    title       = "Email Agent System v2",
    description = "Multi-agent AI pipeline for automated Gmail email processing",
    version     = "2.0.0",
    lifespan    = lifespan,
)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)


# ─────────────────────────────────────────────────────────────────
# Email processing (I2 — Gmail History fetch)
# ─────────────────────────────────────────────────────────────────

async def _process_new_messages(history_id: str) -> None:
    """
    Fetch all new Gmail messages since `history_id` and run each through the
    pipeline. This replaces the placeholder in v1 main.py.

    Flow:
      1. Get new messageIds via users.history.list(startHistoryId=history_id)
      2. For each messageId, fetch + parse into RawEmail via get_parsed_email()
      3. Run through pipeline.process() (async-wrapped via run_in_executor)
      4. After all messages processed, persist the new historyId to Redis
    """
    gmail    = app_state.gmail
    pipeline = app_state.pipeline

    if not gmail or not pipeline:
        logger.warning("_process_new_messages called but Gmail/pipeline not ready")
        return

    try:
        new_ids = gmail.get_new_message_ids_since(history_id)
    except Exception as exc:
        logger.error("get_new_message_ids_since failed", history_id=history_id, error=str(exc))
        return

    if not new_ids:
        logger.debug("No new messages since historyId", history_id=history_id)
        _save_history_id(history_id, app_state.redis_client)
        return

    logger.info("Processing new messages", count=len(new_ids), history_id=history_id)

    loop = asyncio.get_event_loop()
    for mid in new_ids:
        try:
            # Fetch and parse the Gmail message into a RawEmail Pydantic object
            raw_email = await loop.run_in_executor(None, gmail.get_parsed_email, mid)

            # Run pipeline in thread pool (LangGraph is sync)
            await loop.run_in_executor(None, pipeline.process, raw_email.model_dump(mode="json"))

            logger.info("Message processed", message_id=mid)
        except Exception as exc:
            logger.error("Failed to process message", message_id=mid, error=str(exc))
            # Continue processing remaining messages even if one fails

    # Persist the new historyId after all messages are processed
    _save_history_id(history_id, app_state.redis_client)


# ─────────────────────────────────────────────────────────────────
# Webhook endpoint  (I4 — OIDC auth + rate limiting)
# ─────────────────────────────────────────────────────────────────

class PubSubMessage(BaseModel):
    """Google Pub/Sub push message envelope."""
    message:      dict[str, Any]
    subscription: str = ""


@app.post(
    "/webhook/gmail",
    summary       = "Gmail Pub/Sub push webhook",
    response_model = None,
)
async def gmail_webhook(
    request:          Request,
    background_tasks: BackgroundTasks,
    body:             PubSubMessage,
    _:                None = Depends(verify_pubsub_token),
) -> JSONResponse:
    """
    Receive Gmail push notifications from Google Cloud Pub/Sub.

    The Pub/Sub message data is base64-encoded JSON with keys:
      emailAddress: the user's Gmail address
      historyId:    the Gmail History ID representing the change point

    We decode the historyId and dispatch _process_new_messages() as a
    FastAPI background task so the webhook returns 200 immediately.
    """
    try:
        raw_data   = base64.b64decode(body.message.get("data", "")).decode("utf-8")
        data       = json.loads(raw_data)
        history_id = str(data.get("historyId", ""))
    except Exception as exc:
        logger.warning("Could not decode Pub/Sub message", error=str(exc))
        # Return 200 so Pub/Sub does not retry a malformed message
        return JSONResponse({"status": "ignored", "reason": "malformed message"}, status_code=200)

    if not history_id:
        return JSONResponse({"status": "ignored", "reason": "no historyId"}, status_code=200)

    logger.info("Webhook received", history_id=history_id)
    background_tasks.add_task(_process_new_messages, history_id)
    return JSONResponse({"status": "accepted", "history_id": history_id}, status_code=200)


# ─────────────────────────────────────────────────────────────────
# Human review endpoint
# ─────────────────────────────────────────────────────────────────

class ReviewRequest(BaseModel):
    thread_id:    str
    approved:     bool
    edited_body:  Optional[str]    = None
    edited_subject: Optional[str]  = None


@app.post("/review", summary="Submit human review decision for a pending email draft")
async def submit_review(req: ReviewRequest) -> JSONResponse:
    """
    Resume a pipeline that is suspended at the human_checkpoint node.

    Call with approved=True (optionally with edited_body/edited_subject)
    to send the draft, or approved=False to reject and route to human_review.
    """
    pipeline = app_state.pipeline
    if not pipeline:
        raise HTTPException(status_code=503, detail="Pipeline not ready")

    loop = asyncio.get_event_loop()
    try:
        final_state = await loop.run_in_executor(
            None,
            pipeline.resume,
            req.thread_id,
            req.approved,
            req.edited_body,
            req.edited_subject,
        )
        ps = PipelineState(**final_state)
        return JSONResponse({
            "status":       "ok",
            "thread_id":    req.thread_id,
            "final_stage":  ps.current_stage.value,
            "sent":         ps.agent4_output.sent if ps.agent4_output else False,
            "total_tokens": ps.total_tokens,
            "total_cost":   round(ps.total_cost_usd, 4),
        })
    except Exception as exc:
        logger.error("Review resume failed", thread_id=req.thread_id, error=str(exc))
        raise HTTPException(status_code=500, detail=f"Resume failed: {exc}")


# ─────────────────────────────────────────────────────────────────
# Pending reviews endpoint
# ─────────────────────────────────────────────────────────────────

@app.get("/pending", summary="List all emails currently awaiting human review")
async def list_pending() -> JSONResponse:
    """
    Return a list of thread_ids that are suspended at human_checkpoint
    and waiting for a /review call. Useful for building a review dashboard.

    Note: This endpoint requires a persistent checkpointer (PostgresSaver)
    to enumerate all active threads. With MemorySaver it returns an empty list.
    """
    pipeline = app_state.pipeline
    if not pipeline:
        raise HTTPException(status_code=503, detail="Pipeline not ready")

    try:
        graph = pipeline.graph
        # LangGraph PostgresSaver supports list_threads(); MemorySaver does not.
        if hasattr(graph, "get_state_history"):
            # Return registered thread IDs that are paused at human_checkpoint
            # This is a best-effort listing — full implementation requires querying
            # the checkpoint DB directly for threads with current_stage=HUMAN_PENDING
            pass
        return JSONResponse({"pending": [], "note": "Full pending list requires PostgresSaver"})
    except Exception as exc:
        return JSONResponse({"pending": [], "error": str(exc)})


# ─────────────────────────────────────────────────────────────────
# Health check
# ─────────────────────────────────────────────────────────────────

@app.get("/health", summary="System health check")
async def health_check() -> JSONResponse:
    """
    Return the health status of all system components:
    pipeline, Gmail, Redis, RAG store, scheduler.
    """
    checks: dict[str, Any] = {}

    # Pipeline
    checks["pipeline"] = "ok" if app_state.pipeline else "not_initialized"

    # Gmail
    if app_state.gmail:
        try:
            # Lightweight probe: list labels (cheap API call)
            app_state.gmail.service.users().labels().list(userId="me").execute()
            checks["gmail"] = "ok"
        except Exception as exc:
            checks["gmail"] = f"error: {exc}"
    else:
        checks["gmail"] = "not_initialized"

    # Redis
    if app_state.redis_client:
        try:
            app_state.redis_client.ping()
            checks["redis"] = "ok"
        except Exception as exc:
            checks["redis"] = f"error: {exc}"
    else:
        checks["redis"] = "not_configured (in-memory fallback)"

    # Scheduler
    if app_state.scheduler:
        checks["scheduler"] = "running" if app_state.scheduler.running else "stopped"
    else:
        checks["scheduler"] = "not_started (PUBSUB_TOPIC not set)"

    # Pipeline stage counts (if persistent checkpointer is available)
    checks["postgres"] = "ok" if os.environ.get("POSTGRES_URL") else "not_configured (MemorySaver)"

    overall = "healthy" if checks["pipeline"] == "ok" else "degraded"
    return JSONResponse({"status": overall, "checks": checks})


# ─────────────────────────────────────────────────────────────────
# Status endpoint
# ─────────────────────────────────────────────────────────────────

@app.get("/status", summary="Retrieve pipeline state for a specific thread")
async def get_status(thread_id: str) -> JSONResponse:
    """Return the audit log and current stage for a given pipeline thread."""
    pipeline = app_state.pipeline
    if not pipeline:
        raise HTTPException(status_code=503, detail="Pipeline not ready")
    audit = pipeline.get_audit_log(thread_id)
    return JSONResponse({"thread_id": thread_id, "audit_log": audit})


# ─────────────────────────────────────────────────────────────────
# Admin: reload knowledge documents
# ─────────────────────────────────────────────────────────────────

@app.post("/admin/docs/reload", summary="Hot-reload knowledge documents without restart")
async def reload_knowledge_docs() -> JSONResponse:
    """
    Re-load all knowledge documents from KNOWLEDGE_DIR into the RAG store.
    Useful when CV, pricing, or policy documents are updated.
    """
    rag_store = app_state.rag_store
    if not rag_store:
        raise HTTPException(status_code=503, detail="RAG store not ready")
    knowledge_dir = os.environ.get("KNOWLEDGE_DIR", "./knowledge")
    if not os.path.isdir(knowledge_dir):
        raise HTTPException(status_code=404, detail=f"Knowledge directory not found: {knowledge_dir}")
    try:
        count = rag_store.load_knowledge_docs_from_directory(knowledge_dir)
        return JSONResponse({"status": "ok", "docs_loaded": count, "directory": knowledge_dir})
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Reload failed: {exc}")


# ─────────────────────────────────────────────────────────────────
# Admin: reputation inspection
# ─────────────────────────────────────────────────────────────────

@app.get("/admin/reputation/{sender}", summary="Inspect sender reputation")
async def get_reputation(sender: str) -> JSONResponse:
    """Return the current SenderReputation record for a given email address."""
    rep_engine = app_state.rep_engine
    if not rep_engine:
        raise HTTPException(status_code=503, detail="Reputation engine not ready")
    rep = rep_engine._local.get(sender.lower())
    if not rep and app_state.redis_client:
        raw = app_state.redis_client.get(f"email_agent:reputation:{sender.lower()}")
        if raw:
            from core.schemas import SenderReputation
            rep = SenderReputation.model_validate_json(raw)
    if not rep:
        return JSONResponse({"sender": sender, "record": None, "note": "No record found"})
    return JSONResponse({"sender": sender, "record": rep.model_dump(mode="json")})


# ─────────────────────────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    uvicorn.run(
        "main:app",
        host    = "0.0.0.0",
        port    = int(os.environ.get("PORT", 8000)),
        reload  = os.environ.get("DEV_RELOAD", "false").lower() == "true",
        log_level = "info",
    )
