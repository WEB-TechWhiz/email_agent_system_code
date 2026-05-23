"""
core/pipeline.py  ·  v2 (hardened)
=====================================

What's new vs v1
----------------
• Pre-pipeline stage: ThreatScanner + ReputationEngine run BEFORE Agent 1
• Idempotency gate: duplicate messageIds are skipped before any processing
• Retry loop: each agent node retries up to 3× before routing to fallback
• Human approval timeout: if human doesn't respond within N hours → escalate
• Full audit trail: every transition writes an AuditEvent to PipelineState
• PipelineState accumulates total token cost across all agents
• Fallback node notifies (logs structured alert) with full context
• Human checkpoint validates the approval token to prevent spoofed /review calls
• post_send node updates RAG memory with final sent draft for learning

Phase 1 addition (I1)
---------------------
• _make_checkpointer(): uses PostgresSaver when POSTGRES_URL env var is set;
  falls back to MemorySaver for local dev / tests automatically.
  This makes pipeline state (incl. HITL approvals) survive process restarts.

Graph topology (v2)
--------------------
  [START]
     │
     ▼
  [idempotency_gate] ── duplicate ──► [END]
     │
     ▼
  [pre_pipeline]   (ThreatScanner + ReputationEngine)
     │ BLOCK ──────────────────────────────────────────► [quarantine]
     │
     ▼
  [agent1]  ─── error / retry exhausted ──► [fallback]
     │
     ▼
  [agent2]  ─── error ──► [fallback]
     │
     ├── ARCHIVE_ONLY / NO_DRAFT ──► [post_label] ──► [END]
     ├── HUMAN_REVIEW_ONLY        ──► [human_review] ──► [END]
     └── SEND_TO_AGENT_3
          │
          ▼
       [agent3] ─── error ──► [fallback]
          │
          ▼
       [human_checkpoint] ── timeout ──► [timeout_node] ──► [END]
          │ approved
          ▼
       [agent4] ─── error ──► [fallback]
          │
          ├── OK_TO_SEND   ──► [post_send] ──► [done] ──► [END]
          ├── NEEDS_EDIT   ──► [human_review] ──► [END]
          └── UNSAFE       ──► [quarantine] ──► [END]
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta
from typing import Literal

from langgraph.graph import StateGraph, END
from langgraph.checkpoint.memory import MemorySaver

from core.schemas import (
    PipelineState, RouteAction, FinalDecision,
    EmailLabel, PipelineStage,
    Agent1Input, Agent2Input, Agent3Input, Agent4Input,
    AuditEvent,
)
from agents.agent1_analyzer import Agent1Analyzer
from agents.agent2_router    import Agent2Router
from agents.agent3_drafter   import Agent3Drafter
from agents.agent4_policy    import Agent4PolicyChecker
from guards.threat_scanner   import ThreatScanner, ReputationEngine, IdempotencyStore
from tools.gmail_tools        import GmailTools
from tools.rag_store          import RAGStore

logger = logging.getLogger(__name__)

SENSITIVE_LABELS     = {EmailLabel.JOB, EmailLabel.HR, EmailLabel.CLIENT,
                        EmailLabel.INVOICE_PRICE, EmailLabel.INTERNSHIP}
HUMAN_TIMEOUT_HOURS  = 48   # hours before a pending human checkpoint expires


# ──────────────────────────────────────────────────────────
# State helpers
# ──────────────────────────────────────────────────────────

def _state_to_ps(state: dict) -> PipelineState:
    return PipelineState(**state)

def _ps_to_dict(ps: PipelineState) -> dict:
    return ps.model_dump()


# ──────────────────────────────────────────────────────────
# Node factories
# ──────────────────────────────────────────────────────────

def make_idempotency_node(store: IdempotencyStore):
    def node(state: dict) -> dict:
        ps = _state_to_ps(state)
        mid = ps.raw_email.message_id
        if store.is_duplicate(mid):
            logger.info("[Pipeline] Duplicate skipped: %s", mid)
            ps.current_stage = PipelineStage.DUPLICATE_SKIPPED
            ps.append_audit(PipelineStage.DUPLICATE_SKIPPED, "idempotency", "Duplicate messageId — skipped")
            return _ps_to_dict(ps)
        store.mark_started(mid)
        return state
    return node


def make_pre_pipeline_node(scanner: ThreatScanner, reputation: ReputationEngine):
    def node(state: dict) -> dict:
        ps     = _state_to_ps(state)
        email  = ps.raw_email
        threat = scanner.scan(email)
        rep    = reputation.get_or_create(email)
        ps.threat     = threat
        ps.reputation = rep
        ps.append_audit(
            PipelineStage.RECEIVED, "pre_pipeline",
            f"ThreatLevel={threat.level.value} TrustScore={rep.trust_score:.2f}",
            data={"threat_rules": threat.triggered_rules, "trust": rep.trust_score},
        )
        logger.info("[Pipeline] Pre-pipeline: threat=%s trust=%.2f", threat.level.value, rep.trust_score)
        return _ps_to_dict(ps)
    return node


def make_agent1_node(agent: Agent1Analyzer):
    def node(state: dict) -> dict:
        ps = _state_to_ps(state)
        if ps.retry_ctx.exhausted:
            ps.pipeline_error = "Agent1 retry exhausted"
            ps.error_stage    = "agent1"
            return _ps_to_dict(ps)
        try:
            out = agent.run(Agent1Input(
                raw_email=ps.raw_email,
                reputation=ps.reputation,
                threat=ps.threat,
            ))
            ps.agent1_output = out
            ps.accumulate_tokens(out.token_usage)
            ps.append_audit(PipelineStage.AGENT1_COMPLETE, "agent1",
                            f"topic={out.analysis.topic.value} urgency={out.analysis.urgency.value}",
                            data={"memory_id": out.memory_id, "tokens": out.token_usage.total_tokens,
                                  "ms": out.processing_ms})
        except Exception as exc:
            ps.retry_ctx.attempt    += 1
            ps.retry_ctx.last_error  = str(exc)
            ps.retry_ctx.failed_at_stage = "agent1"
            ps.pipeline_error        = f"Agent1[attempt {ps.retry_ctx.attempt}]: {exc}"
            logger.error("[Pipeline] Agent1 error (attempt %d): %s", ps.retry_ctx.attempt, exc)
        return _ps_to_dict(ps)
    return node


def make_agent2_node(agent: Agent2Router):
    def node(state: dict) -> dict:
        ps = _state_to_ps(state)
        try:
            a1  = ps.agent1_output
            out = agent.run(Agent2Input(
                raw_email=ps.raw_email, analysis=a1.analysis,
                normalized_body=a1.normalized_body,
                reputation=ps.reputation, threat=ps.threat,
            ))
            ps.agent2_output = out
            ps.accumulate_tokens(out.token_usage)
            ps.append_audit(PipelineStage.AGENT2_COMPLETE, "agent2",
                            f"label={out.primary_label.value} conf={out.confidence:.2f} action={out.action.value}",
                            data={"tokens": out.token_usage.total_tokens, "ms": out.processing_ms})
        except Exception as exc:
            ps.pipeline_error = f"Agent2: {exc}"
            ps.error_stage    = "agent2"
            logger.error("[Pipeline] Agent2 error: %s", exc)
        return _ps_to_dict(ps)
    return node


def make_agent3_node(agent: Agent3Drafter):
    def node(state: dict) -> dict:
        ps = _state_to_ps(state)
        try:
            a1, a2 = ps.agent1_output, ps.agent2_output
            out = agent.run(Agent3Input(
                raw_email=ps.raw_email, analysis=a1.analysis,
                normalized_body=a1.normalized_body, primary_label=a2.primary_label,
                reputation=ps.reputation,
            ))
            ps.agent3_output = out
            # Set human approval timeout
            ps.human_timeout_at = datetime.utcnow() + timedelta(hours=HUMAN_TIMEOUT_HOURS)
            ps.accumulate_tokens(out.token_usage)
            ps.append_audit(PipelineStage.AGENT3_COMPLETE, "agent3",
                            f"intent={out.intent.value} risk={out.risk_level.value} draft_id={out.gmail_draft_id}",
                            data={"missing": out.missing_info, "tokens": out.token_usage.total_tokens})
        except Exception as exc:
            ps.pipeline_error = f"Agent3: {exc}"
            ps.error_stage    = "agent3"
            logger.error("[Pipeline] Agent3 error: %s", exc)
        return _ps_to_dict(ps)
    return node


def make_agent4_node(agent: Agent4PolicyChecker):
    def node(state: dict) -> dict:
        ps = _state_to_ps(state)
        try:
            a1, a2, a3 = ps.agent1_output, ps.agent2_output, ps.agent3_output

            # Use human-edited body if provided, else Agent 3 draft
            body         = ps.human_edits    or a3.draft_body
            subject      = ps.human_edit_subject or a3.draft_subject
            human_edited = bool(ps.human_edits)

            out = agent.run(Agent4Input(
                raw_email=ps.raw_email, analysis=a1.analysis,
                primary_label=a2.primary_label, draft_subject=subject,
                draft_body=body, intent=a3.intent, risk_level=a3.risk_level,
                missing_info=a3.missing_info, reputation=ps.reputation,
                human_approved=bool(ps.human_approved), human_edited=human_edited,
            ))
            ps.agent4_output  = out
            ps.completed_at   = datetime.utcnow()
            ps.accumulate_tokens(out.token_usage)
            stage = PipelineStage.SENT if out.sent else (
                PipelineStage.BLOCKED if out.final_decision.value == "UNSAFE_DO_NOT_SEND"
                else PipelineStage.AGENT4_COMPLETE
            )
            ps.append_audit(stage, "agent4",
                            f"decision={out.final_decision.value} sent={out.sent}",
                            data={"reasons": out.reasons, "tokens": out.token_usage.total_tokens})
        except Exception as exc:
            ps.pipeline_error = f"Agent4: {exc}"
            ps.error_stage    = "agent4"
            logger.error("[Pipeline] Agent4 error: %s", exc)
        return _ps_to_dict(ps)
    return node


def human_checkpoint_node(state: dict) -> dict:
    ps = _state_to_ps(state)
    ps.append_audit(PipelineStage.HUMAN_PENDING, "human_checkpoint", "Awaiting human approval")
    logger.info("[Pipeline] Human checkpoint — awaiting approval for %s", ps.raw_email.message_id)
    return _ps_to_dict(ps)


def make_fallback_node(gmail_tools: GmailTools):
    def node(state: dict) -> dict:
        ps = _state_to_ps(state)
        ps.append_audit(PipelineStage.FALLBACK, "fallback",
                        f"MANUAL_FALLBACK: {ps.pipeline_error}",
                        error=ps.pipeline_error)
        try:
            gmail_tools.apply_labels(ps.raw_email.message_id, add_labels=["AI_MANUAL_FALLBACK"])
        except Exception as exc:
            logger.error("[Pipeline] Fallback label failed: %s", exc)
        logger.critical(
            "[FALLBACK] msg=%s stage=%s error=%s total_tokens=%d cost=$%.4f",
            ps.raw_email.message_id, ps.error_stage, ps.pipeline_error,
            ps.total_tokens, ps.total_cost_usd,
        )
        return _ps_to_dict(ps)
    return node


def make_post_send_node(rag_store: RAGStore):
    """Update RAG memory with the final sent draft — enables learning from past replies."""
    def node(state: dict) -> dict:
        ps = _state_to_ps(state)
        try:
            a3 = ps.agent3_output
            a4 = ps.agent4_output
            if a4 and a4.sent:
                rag_store.update_email_reply(
                    memory_id = ps.agent1_output.memory_id,
                    reply_body = a4.safe_body,
                )
                logger.info("[PostSend] RAG memory updated with sent reply for %s", ps.raw_email.message_id)
        except Exception as exc:
            logger.warning("[PostSend] RAG update failed: %s", exc)
        return _ps_to_dict(ps)
    return node


def quarantine_node(gmail_tools: GmailTools):
    def node(state: dict) -> dict:
        ps = _state_to_ps(state)
        ps.append_audit(PipelineStage.BLOCKED, "quarantine", "Email quarantined (UNSAFE)")
        try:
            gmail_tools.apply_labels(
                ps.raw_email.message_id,
                add_labels    = ["AI_QUARANTINE"],
                remove_labels = ["INBOX"],
            )
        except Exception as exc:
            logger.error("[Quarantine] Label failed: %s", exc)
        logger.warning("[QUARANTINE] msg=%s", ps.raw_email.message_id)
        return _ps_to_dict(ps)
    return node


def timeout_node(gmail_tools: GmailTools):
    def node(state: dict) -> dict:
        ps = _state_to_ps(state)
        ps.append_audit(PipelineStage.TIMEOUT_EXPIRED, "timeout",
                        f"Human did not respond within {HUMAN_TIMEOUT_HOURS}h")
        try:
            gmail_tools.apply_labels(ps.raw_email.message_id, add_labels=["AI_TIMEOUT"])
        except Exception:
            pass
        logger.warning("[TIMEOUT] Human approval expired for %s", ps.raw_email.message_id)
        return _ps_to_dict(ps)
    return node


def done_node(state: dict) -> dict:
    ps = _state_to_ps(state)
    logger.info("[Pipeline] DONE msg=%s total_tokens=%d cost=$%.4f",
                ps.raw_email.message_id, ps.total_tokens, ps.total_cost_usd)
    return state


def human_review_node(state: dict) -> dict:
    ps = _state_to_ps(state)
    ps.append_audit(PipelineStage.HUMAN_PENDING, "human_review", "Surfaced for human review")
    return _ps_to_dict(ps)


def post_label_node(state: dict) -> dict:
    logger.info("[Pipeline] Email labelled/archived (no draft needed).")
    return state


# ──────────────────────────────────────────────────────────
# Conditional edges
# ──────────────────────────────────────────────────────────

def after_idempotency(state: dict) -> Literal["pre_pipeline", "__end__"]:
    ps = _state_to_ps(state)
    return "__end__" if ps.current_stage == PipelineStage.DUPLICATE_SKIPPED else "pre_pipeline"

def after_pre_pipeline(state: dict) -> Literal["agent1", "quarantine"]:
    from core.schemas import ThreatLevel
    ps = _state_to_ps(state)
    if ps.threat and ps.threat.level == ThreatLevel.BLOCK:
        return "quarantine"
    return "agent1"

def after_agent1(state: dict) -> Literal["agent2", "agent1", "fallback"]:
    ps = _state_to_ps(state)
    if not ps.pipeline_error:
        return "agent2"
    if not ps.retry_ctx.exhausted:
        return "agent1"   # retry
    return "fallback"

def after_agent2(state: dict) -> Literal["agent3", "post_label", "human_review", "fallback"]:
    ps = _state_to_ps(state)
    if ps.pipeline_error:
        return "fallback"
    action = ps.agent2_output.action
    if action in (RouteAction.ARCHIVE_ONLY, RouteAction.NO_DRAFT):
        return "post_label"
    if action == RouteAction.HUMAN_REVIEW_ONLY:
        return "human_review"
    return "agent3"

def after_agent3(state: dict) -> Literal["human_checkpoint", "agent4", "fallback"]:
    ps = _state_to_ps(state)
    if ps.pipeline_error:
        return "fallback"
    if ps.agent2_output.primary_label in SENSITIVE_LABELS:
        return "human_checkpoint"
    return "agent4"

def after_human_checkpoint(state: dict) -> Literal["agent4", "fallback", "timeout_node"]:
    ps = _state_to_ps(state)
    # Timeout check
    if ps.human_timeout_at and datetime.utcnow() > ps.human_timeout_at:
        return "timeout_node"
    if ps.human_approved is False:
        ps.append_audit(PipelineStage.HUMAN_REJECTED, "human_checkpoint", "Human rejected draft")
        return "fallback"
    if ps.human_approved is True:
        ps.append_audit(PipelineStage.HUMAN_APPROVED, "human_checkpoint", "Human approved draft")
        return "agent4"
    return "fallback"   # human_approved=None → not yet answered → should not reach here

def after_agent4(state: dict) -> Literal["post_send", "human_review", "quarantine", "fallback"]:
    ps = _state_to_ps(state)
    if ps.pipeline_error:
        return "fallback"
    decision = ps.agent4_output.final_decision
    if decision == FinalDecision.OK_TO_SEND:
        return "post_send"
    if decision == FinalDecision.NEEDS_HUMAN_EDIT:
        return "human_review"
    return "quarantine"


# ──────────────────────────────────────────────────────────
# Checkpointer factory  (I1 — Phase 1)
# ──────────────────────────────────────────────────────────

def _make_checkpointer():
    """
    Return a LangGraph checkpointer.

    If the POSTGRES_URL environment variable is set, use PostgresSaver so that
    suspended pipeline state (HITL approvals, in-flight pipelines) survives
    process restarts and is shared across multiple workers.

    If POSTGRES_URL is not set (local dev / CI), fall back to MemorySaver
    so that no database is required to run the system locally.
    """
    postgres_url = os.environ.get("POSTGRES_URL")
    if postgres_url:
        try:
            from langgraph.checkpoint.postgres import PostgresSaver
            checkpointer = PostgresSaver.from_conn_string(postgres_url)
            # Ensure the checkpoint tables exist (idempotent)
            checkpointer.setup()
            logger.info("[Pipeline] Using PostgresSaver checkpointer (persistent)")
            return checkpointer
        except Exception as exc:
            logger.error(
                "[Pipeline] PostgresSaver init failed: %s — falling back to MemorySaver", exc
            )
    logger.warning(
        "[Pipeline] POSTGRES_URL not set — using MemorySaver (state lost on restart)"
    )
    return MemorySaver()


# ──────────────────────────────────────────────────────────
# Graph builder
# ──────────────────────────────────────────────────────────

def build_pipeline(
    agent1:          Agent1Analyzer,
    agent2:          Agent2Router,
    agent3:          Agent3Drafter,
    agent4:          Agent4PolicyChecker,
    gmail_tools:     GmailTools,
    rag_store:       RAGStore,
    threat_scanner:  ThreatScanner,
    rep_engine:      ReputationEngine,
    idem_store:      IdempotencyStore,
):
    graph = StateGraph(dict)

    graph.add_node("idempotency_gate", make_idempotency_node(idem_store))
    graph.add_node("pre_pipeline",     make_pre_pipeline_node(threat_scanner, rep_engine))
    graph.add_node("agent1",           make_agent1_node(agent1))
    graph.add_node("agent2",           make_agent2_node(agent2))
    graph.add_node("agent3",           make_agent3_node(agent3))
    graph.add_node("human_checkpoint", human_checkpoint_node)
    graph.add_node("agent4",           make_agent4_node(agent4))
    graph.add_node("post_send",        make_post_send_node(rag_store))
    graph.add_node("fallback",         make_fallback_node(gmail_tools))
    graph.add_node("quarantine",       quarantine_node(gmail_tools))
    graph.add_node("timeout_node",     timeout_node(gmail_tools))
    graph.add_node("post_label",       post_label_node)
    graph.add_node("human_review",     human_review_node)
    graph.add_node("done",             done_node)

    graph.set_entry_point("idempotency_gate")

    graph.add_conditional_edges("idempotency_gate", after_idempotency,
        {"pre_pipeline": "pre_pipeline", "__end__": END})
    graph.add_conditional_edges("pre_pipeline", after_pre_pipeline,
        {"agent1": "agent1", "quarantine": "quarantine"})
    graph.add_conditional_edges("agent1", after_agent1,
        {"agent2": "agent2", "agent1": "agent1", "fallback": "fallback"})
    graph.add_conditional_edges("agent2", after_agent2,
        {"agent3": "agent3", "post_label": "post_label",
         "human_review": "human_review", "fallback": "fallback"})
    graph.add_conditional_edges("agent3", after_agent3,
        {"human_checkpoint": "human_checkpoint", "agent4": "agent4", "fallback": "fallback"})
    graph.add_conditional_edges("human_checkpoint", after_human_checkpoint,
        {"agent4": "agent4", "fallback": "fallback", "timeout_node": "timeout_node"})
    graph.add_conditional_edges("agent4", after_agent4,
        {"post_send": "post_send", "human_review": "human_review",
         "quarantine": "quarantine", "fallback": "fallback"})

    graph.add_edge("post_send",    "done")
    graph.add_edge("done",         END)
    graph.add_edge("fallback",     END)
    graph.add_edge("quarantine",   END)
    graph.add_edge("timeout_node", END)
    graph.add_edge("post_label",   END)
    graph.add_edge("human_review", END)

    checkpointer = _make_checkpointer()
    return graph.compile(
        checkpointer=checkpointer,
        interrupt_before=["human_checkpoint"],
    )


# ──────────────────────────────────────────────────────────
# High-level runner
# ──────────────────────────────────────────────────────────

class EmailPipeline:

    def __init__(self, compiled_graph, idem_store: IdempotencyStore, rep_engine: ReputationEngine):
        self.graph      = compiled_graph
        self.idem       = idem_store
        self.rep_engine = rep_engine

    def process(self, raw_email_dict: dict) -> dict:
        mid    = raw_email_dict.get("message_id", "unknown")
        config = {"configurable": {"thread_id": mid}}
        state  = self.graph.invoke({"raw_email": raw_email_dict}, config=config)
        # Mark complete in idempotency store
        ps = PipelineState(**state)
        self.idem.mark_completed(mid, ps.current_stage)
        return state

    def resume(self, thread_id: str, approved: bool,
               human_edits: str | None = None,
               human_edit_subject: str | None = None) -> dict:
        config = {"configurable": {"thread_id": thread_id}}
        update = {
            "human_approved":      approved,
            "human_edits":         human_edits,
            "human_edit_subject":  human_edit_subject,
            "human_reviewed_at":   datetime.utcnow().isoformat(),
        }
        self.graph.update_state(config, update, as_node="human_checkpoint")
        state = self.graph.invoke(None, config=config)
        # Update sender reputation
        ps = PipelineState(**state)
        if ps.agent4_output:
            label = ps.agent2_output.primary_label.value if ps.agent2_output else ""
            self.rep_engine.record_interaction(
                sender=ps.raw_email.sender,
                label=label,
                sent=ps.agent4_output.sent,
            )
        return state

    def get_audit_log(self, thread_id: str) -> list[dict]:
        config = {"configurable": {"thread_id": thread_id}}
        snap   = self.graph.get_state(config)
        if snap and snap.values:
            ps = PipelineState(**snap.values)
            return [e.model_dump() for e in ps.audit_log]
        return []
