"""
main.py
=======
FastAPI application that:
  1. Receives Gmail push notification webhooks.
  2. Fetches the full email and runs it through the 4-agent pipeline.
  3. Exposes a /review endpoint for human approve/reject actions.
  4. Provides a /health and /status endpoint.

Run with:
  uvicorn main:app --host 0.0.0.0 --port 8000 --reload
"""

from __future__ import annotations

import base64
import json
import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, BackgroundTasks, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from langchain_openai import ChatOpenAI

from core.schemas import RawEmail
from core.pipeline import build_pipeline, EmailPipeline
from agents.agent1_analyzer import Agent1Analyzer
from agents.agent2_router    import Agent2Router
from agents.agent3_drafter   import Agent3Drafter
from agents.agent4_policy    import Agent4PolicyChecker
from tools.gmail_tools        import get_gmail_service, GmailTools
from tools.rag_store          import RAGStore

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────
# App state (initialized on startup)
# ─────────────────────────────────────────────

class AppState:
    pipeline:     EmailPipeline | None = None
    gmail_tools:  GmailTools    | None = None
    rag_store:    RAGStore      | None = None


app_state = AppState()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup: initialize LLM, tools, RAG store, and pipeline graph."""
    logger.info("Starting Email Agent System...")

    openai_key = os.environ["OPENAI_API_KEY"]

    # LLM (shared across agents, each agent controls its own prompt)
    llm = ChatOpenAI(model="gpt-4o", temperature=0, openai_api_key=openai_key)

    # Gmail
    gmail_service        = get_gmail_service()
    app_state.gmail_tools = GmailTools(gmail_service)

    # RAG store
    app_state.rag_store = RAGStore(
        persist_directory = os.getenv("CHROMA_DIR", "./chroma_db"),
        openai_api_key    = openai_key,
    )

    # Load knowledge docs (CV, policies, pricing) at startup
    _load_knowledge_docs(app_state.rag_store)

    # Agents
    agent1 = Agent1Analyzer(llm, app_state.rag_store)
    agent2 = Agent2Router(llm, app_state.gmail_tools)
    agent3 = Agent3Drafter(llm, app_state.rag_store, app_state.gmail_tools)
    agent4 = Agent4PolicyChecker(llm, app_state.gmail_tools)

    # Pipeline graph
    compiled = build_pipeline(agent1, agent2, agent3, agent4, app_state.gmail_tools)
    app_state.pipeline = EmailPipeline(compiled)

    logger.info("Email Agent System ready.")
    yield

    logger.info("Shutting down.")


app = FastAPI(title="Email Agent System", version="1.0.0", lifespan=lifespan)


# ─────────────────────────────────────────────
# Knowledge doc loader
# ─────────────────────────────────────────────

def _load_knowledge_docs(rag_store: RAGStore) -> None:
    """
    Load static knowledge documents into the RAG store.
    Replace the placeholder content with real file reads in production.
    """
    docs = [
        {
            "source":   "my_cv.md",
            "doc_type": "cv",
            "content":  _read_file_or_placeholder("knowledge/my_cv.md", "CV placeholder"),
        },
        {
            "source":   "pricing.md",
            "doc_type": "pricing",
            "content":  _read_file_or_placeholder("knowledge/pricing.md", "Pricing placeholder"),
        },
        {
            "source":   "policies.md",
            "doc_type": "policy",
            "content":  _read_file_or_placeholder("knowledge/policies.md", "Policy placeholder"),
        },
    ]
    for doc in docs:
        rag_store.load_knowledge_doc(**doc)
        logger.info("Loaded knowledge doc: %s", doc["source"])


def _read_file_or_placeholder(path: str, fallback: str) -> str:
    try:
        with open(path, "r") as f:
            return f.read()
    except FileNotFoundError:
        logger.warning("Knowledge file not found: %s. Using placeholder.", path)
        return fallback


# ─────────────────────────────────────────────
# Request / Response models
# ─────────────────────────────────────────────

class GmailPushNotification(BaseModel):
    """Pub/Sub push message format from Gmail watch()."""
    message: dict
    subscription: str


class HumanReviewRequest(BaseModel):
    thread_id:   str
    approved:    bool
    human_edits: str | None = None


class StatusResponse(BaseModel):
    status: str
    agents: list[str]
    rag_ready: bool


# ─────────────────────────────────────────────
# Routes
# ─────────────────────────────────────────────

@app.get("/health")
async def health():
    return {"status": "ok", "timestamp": datetime.utcnow().isoformat()}


@app.get("/status", response_model=StatusResponse)
async def status():
    return StatusResponse(
        status    = "running" if app_state.pipeline else "not_ready",
        agents    = ["Agent1Analyzer", "Agent2Router", "Agent3Drafter", "Agent4PolicyChecker"],
        rag_ready = app_state.rag_store is not None,
    )


@app.post("/webhook/gmail")
async def gmail_webhook(notification: GmailPushNotification, background_tasks: BackgroundTasks):
    """
    Gmail Pub/Sub push notification endpoint.
    Pub/Sub delivers base64-encoded data in notification.message.data.
    """
    try:
        raw_data = base64.b64decode(notification.message.get("data", "")).decode("utf-8")
        data     = json.loads(raw_data)
    except Exception as exc:
        logger.warning("Failed to decode Pub/Sub message: %s", exc)
        # Return 200 to prevent Pub/Sub retry storm
        return JSONResponse({"status": "ignored", "reason": str(exc)}, status_code=200)

    email_address = data.get("emailAddress", "")
    history_id    = data.get("historyId", "")
    logger.info("Gmail push received: email=%s historyId=%s", email_address, history_id)

    # Fetch and process new messages in background
    background_tasks.add_task(_process_new_messages, history_id)
    return JSONResponse({"status": "accepted"}, status_code=200)


@app.post("/review")
async def human_review(request: HumanReviewRequest, background_tasks: BackgroundTasks):
    """
    Called by the human (via bot/UI) to approve or reject a draft.
    Resumes the paused LangGraph pipeline.
    """
    if not app_state.pipeline:
        raise HTTPException(503, "Pipeline not ready")

    logger.info("Human review: thread=%s approved=%s", request.thread_id, request.approved)
    background_tasks.add_task(
        _resume_pipeline,
        request.thread_id,
        request.approved,
        request.human_edits,
    )
    return {"status": "queued", "thread_id": request.thread_id}


@app.post("/process/test")
async def process_test_email(raw_email: dict):
    """
    Development endpoint: submit a raw email dict directly.
    Useful for testing without needing a Gmail webhook.
    """
    if not app_state.pipeline:
        raise HTTPException(503, "Pipeline not ready")

    try:
        result = app_state.pipeline.process(raw_email)
        return {"status": "ok", "pipeline_state": result}
    except Exception as exc:
        logger.error("Test processing error: %s", exc)
        raise HTTPException(500, str(exc))


# ─────────────────────────────────────────────
# Background tasks
# ─────────────────────────────────────────────

async def _process_new_messages(history_id: str) -> None:
    """Fetch new Gmail messages since history_id and run each through the pipeline."""
    try:
        gmail = app_state.gmail_tools
        pipeline = app_state.pipeline

        # In production: use users.history.list(startHistoryId=history_id) to get new messageIds
        # Simplified: just illustrate the flow
        logger.info("Processing new messages from historyId=%s", history_id)

        # Placeholder: fetch messages from history (see Gmail API docs for full impl)
        # for message_id in new_message_ids:
        #     raw_msg = gmail.get_message(message_id)
        #     raw_email = _parse_gmail_message(raw_msg, gmail)
        #     pipeline.process(raw_email.dict())

    except Exception as exc:
        logger.error("Error processing new messages: %s", exc)


async def _resume_pipeline(thread_id: str, approved: bool, human_edits: str | None) -> None:
    """Resume a paused pipeline after human decision."""
    try:
        result = app_state.pipeline.resume(thread_id, approved, human_edits)
        logger.info("Pipeline resumed for thread %s: %s", thread_id, approved)
    except Exception as exc:
        logger.error("Pipeline resume error for thread %s: %s", thread_id, exc)


def _parse_gmail_message(message: dict, gmail_tools: GmailTools) -> RawEmail:
    """Convert raw Gmail API message dict into a RawEmail schema object."""
    headers     = gmail_tools.get_headers(message)
    html, plain = gmail_tools.extract_body(message)

    return RawEmail(
        message_id   = message["id"],
        thread_id    = message["threadId"],
        sender       = headers.get("From", ""),
        recipients   = [headers.get("To", "")],
        subject      = headers.get("Subject", "(No Subject)"),
        body_html    = html,
        body_text    = plain,
        date         = datetime.utcnow(),   # parse headers.get("Date") in production
        gmail_labels = message.get("labelIds", []),
    )


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
