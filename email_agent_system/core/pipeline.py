"""
core/pipeline.py
=================
LangGraph orchestrator that wires Agent 1 → 2 → 3 → 4 with
conditional routing, human-in-the-loop checkpoints, and
MANUAL_FALLBACK error handling.

Graph topology
--------------

  [START]
     │
     ▼
  [agent1]  ─── error ──► [fallback]
     │
     ▼
  [agent2]  ─── error ──► [fallback]
     │
     ├── ARCHIVE_ONLY / NO_DRAFT ──► [post_label]
     ├── HUMAN_REVIEW_ONLY        ──► [human_review]
     └── SEND_TO_AGENT_3
          │
          ▼
       [agent3]  ─── error ──► [fallback]
          │
          ▼
       [human_checkpoint]   (interrupt here for sensitive labels)
          │
          ├── rejected ──► [fallback]
          └── approved
               │
               ▼
            [agent4]  ─── error ──► [fallback]
               │
               ├── OK_TO_SEND        ──► [done]
               ├── NEEDS_HUMAN_EDIT  ──► [human_review]
               └── UNSAFE            ──► [blocked]
"""

from __future__ import annotations

import logging
from typing import Any, Literal

from langgraph.graph import StateGraph, END
from langgraph.checkpoint.memory import MemorySaver

from core.schemas import (
    PipelineState, RouteAction, FinalDecision,
    EmailLabel, Agent1Input, Agent2Input,
    Agent3Input, Agent4Input,
)
from agents.agent1_analyzer import Agent1Analyzer
from agents.agent2_router    import Agent2Router
from agents.agent3_drafter   import Agent3Drafter
from agents.agent4_policy    import Agent4PolicyChecker
from tools.gmail_tools        import GmailTools

logger = logging.getLogger(__name__)

# Labels that trigger a human checkpoint BEFORE Agent 4
SENSITIVE_LABELS = {
    EmailLabel.JOB, EmailLabel.HR, EmailLabel.CLIENT,
    EmailLabel.INVOICE_PRICE, EmailLabel.INTERNSHIP,
}


# ─────────────────────────────────────────────
# Node functions
# ─────────────────────────────────────────────

def make_agent1_node(agent: Agent1Analyzer):
    def agent1_node(state: dict) -> dict:
        try:
            ps    = PipelineState(**state)
            out   = agent.run(Agent1Input(raw_email=ps.raw_email))
            return {**state, "agent1_output": out.dict()}
        except Exception as exc:
            logger.error("[Pipeline] Agent1 error: %s", exc)
            return {**state, "pipeline_error": f"Agent1: {exc}"}
    return agent1_node


def make_agent2_node(agent: Agent2Router):
    def agent2_node(state: dict) -> dict:
        try:
            ps  = PipelineState(**state)
            a1  = ps.agent1_output
            out = agent.run(Agent2Input(
                raw_email       = ps.raw_email,
                analysis        = a1.analysis,
                normalized_body = a1.normalized_body,
            ))
            return {**state, "agent2_output": out.dict()}
        except Exception as exc:
            logger.error("[Pipeline] Agent2 error: %s", exc)
            return {**state, "pipeline_error": f"Agent2: {exc}"}
    return agent2_node


def make_agent3_node(agent: Agent3Drafter):
    def agent3_node(state: dict) -> dict:
        try:
            ps  = PipelineState(**state)
            a1  = ps.agent1_output
            a2  = ps.agent2_output
            out = agent.run(Agent3Input(
                raw_email       = ps.raw_email,
                analysis        = a1.analysis,
                normalized_body = a1.normalized_body,
                primary_label   = a2.primary_label,
            ))
            return {**state, "agent3_output": out.dict()}
        except Exception as exc:
            logger.error("[Pipeline] Agent3 error: %s", exc)
            return {**state, "pipeline_error": f"Agent3: {exc}"}
    return agent3_node


def make_agent4_node(agent: Agent4PolicyChecker):
    def agent4_node(state: dict) -> dict:
        try:
            ps  = PipelineState(**state)
            a1  = ps.agent1_output
            a2  = ps.agent2_output
            a3  = ps.agent3_output

            # If human edited the draft, use their version
            body = ps.human_edits if ps.human_edits else a3.draft_body

            out = agent.run(Agent4Input(
                raw_email     = ps.raw_email,
                analysis      = a1.analysis,
                primary_label = a2.primary_label,
                draft_subject = a3.draft_subject,
                draft_body    = body,
                intent        = a3.intent,
                risk_level    = a3.risk_level,
                missing_info  = a3.missing_info,
            ))
            return {**state, "agent4_output": out.dict()}
        except Exception as exc:
            logger.error("[Pipeline] Agent4 error: %s", exc)
            return {**state, "pipeline_error": f"Agent4: {exc}"}
    return agent4_node


def human_checkpoint_node(state: dict) -> dict:
    """
    LangGraph interrupt point.  The graph pauses here; resumption is
    triggered externally via pipeline.resume(thread_id, approved=True/False,
    human_edits="optional edited body").
    """
    # This is a no-op node; the actual interrupt is configured in the graph builder.
    logger.info("[Pipeline] Human checkpoint reached — awaiting approval.")
    return state


def fallback_node(gmail_tools: GmailTools):
    def _node(state: dict) -> dict:
        try:
            ps = PipelineState(**state)
            gmail_tools.apply_labels(
                ps.raw_email.message_id,
                add_labels=["MANUAL_FALLBACK"],
            )
            logger.warning(
                "[Pipeline] MANUAL_FALLBACK applied to %s. Error: %s",
                ps.raw_email.message_id,
                ps.pipeline_error,
            )
        except Exception as exc:
            logger.error("[Pipeline] Fallback label application failed: %s", exc)
        return state
    return _node


def done_node(state: dict) -> dict:
    logger.info("[Pipeline] Done – email processed successfully.")
    return state


def human_review_node(state: dict) -> dict:
    logger.info("[Pipeline] Email surfaced for human review.")
    return state


def blocked_node(state: dict) -> dict:
    logger.warning("[Pipeline] Email BLOCKED as UNSAFE_DO_NOT_SEND.")
    return state


def post_label_node(state: dict) -> dict:
    logger.info("[Pipeline] Email labelled + archived (no draft needed).")
    return state


# ─────────────────────────────────────────────
# Conditional edge functions
# ─────────────────────────────────────────────

def after_agent1(state: dict) -> Literal["agent2", "fallback"]:
    ps = PipelineState(**state)
    return "fallback" if ps.pipeline_error else "agent2"


def after_agent2(state: dict) -> Literal["agent3", "post_label", "human_review", "fallback"]:
    ps = PipelineState(**state)
    if ps.pipeline_error:
        return "fallback"
    action = ps.agent2_output.action
    if action == RouteAction.ARCHIVE_ONLY or action == RouteAction.NO_DRAFT:
        return "post_label"
    if action == RouteAction.HUMAN_REVIEW_ONLY:
        return "human_review"
    return "agent3"


def after_agent3(state: dict) -> Literal["human_checkpoint", "agent4", "fallback"]:
    ps = PipelineState(**state)
    if ps.pipeline_error:
        return "fallback"
    label = ps.agent2_output.primary_label
    if label in SENSITIVE_LABELS:
        return "human_checkpoint"
    return "agent4"


def after_human_checkpoint(state: dict) -> Literal["agent4", "fallback"]:
    ps = PipelineState(**state)
    if ps.human_approved is False:
        return "fallback"
    return "agent4"


def after_agent4(state: dict) -> Literal["done", "human_review", "blocked", "fallback"]:
    ps = PipelineState(**state)
    if ps.pipeline_error:
        return "fallback"
    decision = ps.agent4_output.final_decision
    if decision == FinalDecision.OK_TO_SEND:
        return "done"
    if decision == FinalDecision.NEEDS_HUMAN_EDIT:
        return "human_review"
    return "blocked"


# ─────────────────────────────────────────────
# Graph builder
# ─────────────────────────────────────────────

def build_pipeline(
    agent1:       Agent1Analyzer,
    agent2:       Agent2Router,
    agent3:       Agent3Drafter,
    agent4:       Agent4PolicyChecker,
    gmail_tools:  GmailTools,
) -> StateGraph:
    """
    Construct and compile the LangGraph StateGraph.
    Returns the compiled graph ready for .invoke() or .stream().
    """
    graph = StateGraph(dict)

    # Register nodes
    graph.add_node("agent1",           make_agent1_node(agent1))
    graph.add_node("agent2",           make_agent2_node(agent2))
    graph.add_node("agent3",           make_agent3_node(agent3))
    graph.add_node("human_checkpoint", human_checkpoint_node)
    graph.add_node("agent4",           make_agent4_node(agent4))
    graph.add_node("fallback",         fallback_node(gmail_tools))
    graph.add_node("post_label",       post_label_node)
    graph.add_node("human_review",     human_review_node)
    graph.add_node("blocked",          blocked_node)
    graph.add_node("done",             done_node)

    # Entry point
    graph.set_entry_point("agent1")

    # Conditional edges
    graph.add_conditional_edges("agent1",           after_agent1,           {"agent2": "agent2", "fallback": "fallback"})
    graph.add_conditional_edges("agent2",           after_agent2,           {"agent3": "agent3", "post_label": "post_label", "human_review": "human_review", "fallback": "fallback"})
    graph.add_conditional_edges("agent3",           after_agent3,           {"human_checkpoint": "human_checkpoint", "agent4": "agent4", "fallback": "fallback"})
    graph.add_conditional_edges("human_checkpoint", after_human_checkpoint, {"agent4": "agent4", "fallback": "fallback"})
    graph.add_conditional_edges("agent4",           after_agent4,           {"done": "done", "human_review": "human_review", "blocked": "blocked", "fallback": "fallback"})

    # Terminal nodes
    graph.add_edge("fallback",     END)
    graph.add_edge("post_label",   END)
    graph.add_edge("human_review", END)
    graph.add_edge("blocked",      END)
    graph.add_edge("done",         END)

    # Interrupt BEFORE human_checkpoint so the graph suspends for approval
    checkpointer = MemorySaver()
    return graph.compile(
        checkpointer=checkpointer,
        interrupt_before=["human_checkpoint"],
    )


# ─────────────────────────────────────────────
# Convenience runner
# ─────────────────────────────────────────────

class EmailPipeline:
    """High-level wrapper around the compiled LangGraph."""

    def __init__(self, compiled_graph):
        self.graph = compiled_graph

    def process(self, raw_email_dict: dict, thread_id: str | None = None) -> dict:
        """
        Run the pipeline for a new incoming email.
        Returns the final state dict.
        thread_id is the LangGraph checkpoint thread (not Gmail thread).
        """
        config = {"configurable": {"thread_id": thread_id or raw_email_dict.get("message_id", "default")}}
        initial_state = {"raw_email": raw_email_dict}
        final_state   = self.graph.invoke(initial_state, config=config)
        return final_state

    def resume(
        self,
        thread_id:    str,
        approved:     bool,
        human_edits:  str | None = None,
    ) -> dict:
        """
        Resume a paused graph after human approves/rejects at the checkpoint.
        Call this from your webhook / bot handler.
        """
        config = {"configurable": {"thread_id": thread_id}}

        # Update state with human decision
        self.graph.update_state(
            config,
            {"human_approved": approved, "human_edits": human_edits},
            as_node="human_checkpoint",
        )
        # Continue execution
        final_state = self.graph.invoke(None, config=config)
        return final_state
