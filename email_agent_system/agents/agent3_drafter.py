"""
agents/agent3_drafter.py
=========================
Agent 3 – RAG-Powered Draft Writer

Responsibilities
----------------
1. Retrieve relevant context from RAG (similar emails + knowledge docs).
2. Generate a contextually grounded reply draft.
3. Save the draft to Gmail (not sent yet).
4. Return structured output including risk_level and missing_info.

Only called when Agent 2 routes action == SEND_TO_AGENT_3.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Optional

from langchain_openai import ChatOpenAI
from langchain.prompts import ChatPromptTemplate

from core.schemas import (
    Agent3Input, Agent3Output,
    DraftIntent, RiskLevel, RetrievedContext,
    EmailLabel,
)
from tools.rag_store import RAGStore
from tools.gmail_tools import GmailTools

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────
# Per-label drafting instructions
# ─────────────────────────────────────────────

LABEL_INSTRUCTIONS: dict[EmailLabel, str] = {
    EmailLabel.JOB: (
        "Reply to this job inquiry. Mention relevant experience, availability, "
        "and express genuine interest. Reference specifics from the job description. "
        "If salary/location details are missing, politely ask. Do NOT invent specifics "
        "not found in the context."
    ),
    EmailLabel.HR: (
        "Reply formally and precisely. Answer every question asked. "
        "If you cannot confirm something (e.g., exact start date), state that explicitly. "
        "Maintain a professional, cooperative tone."
    ),
    EmailLabel.CLIENT: (
        "Reply professionally. Address the client's needs, mention relevant past work "
        "from context, and reference your pricing/scope if relevant. "
        "Be warm but clear about deliverables and timelines."
    ),
    EmailLabel.INVOICE_PRICE: (
        "Handle pricing/payment professionally. Reference your standard rates from context. "
        "If a custom quote is needed, say so explicitly. "
        "Never agree to a price not found in your pricing documents."
    ),
    EmailLabel.INTERNSHIP: (
        "Reply warmly and professionally. Mention relevant programs, availability, "
        "and any stipend/compensation expectations from context. "
        "Ask for missing details (duration, role, tech stack) if not mentioned."
    ),
    EmailLabel.COMPANY_INTERNAL: (
        "Reply concisely and professionally to this internal email. "
        "Keep tone collegial and on-point."
    ),
}

# ─────────────────────────────────────────────
# Prompt templates
# ─────────────────────────────────────────────

DRAFT_SYSTEM = """You are an expert email assistant drafting replies on behalf of your owner.

STRICT RULES:
1. Use ONLY facts from the EMAIL and CONTEXT sections below.  
2. If a required piece of information is missing from context, explicitly list it in missing_info.  
3. NEVER invent salaries, dates, company names, projects, or promises not in context.  
4. Maintain the owner's professional voice.  
5. Return ONLY a JSON object, no markdown, no extra text.

JSON schema:
{{
  "subject":       "Re: <original subject>",
  "body":          "<full email reply text>",
  "intent":        one of ["respond","ask_more_info","decline"],
  "risk_level":    one of ["low","medium","high"],
  "missing_info":  ["<list of facts needed but not found in context>"]
}}

risk_level guide:
  low    – routine reply, no commitments, no sensitive data.
  medium – makes a commitment, references pricing, or involves a new client.
  high   – legal implications, large sums, personal guarantees, or red flags detected.
"""

DRAFT_HUMAN = """## LABEL: {label}
## DRAFTING INSTRUCTION: {instruction}

## ORIGINAL EMAIL
From: {sender}
Subject: {subject}
Date: {date}

{normalized_body}

## CONTEXT (past emails + knowledge docs)
{context_block}

## OWNER'S QUESTIONS THAT NEED ANSWERS
{questions_asked}

Now draft the reply JSON:"""


# ─────────────────────────────────────────────
# Context formatter
# ─────────────────────────────────────────────

def _format_context(emails: list[dict], docs: list[dict]) -> str:
    """Turn retrieved chunks into a numbered context block for the prompt."""
    parts = []

    if emails:
        parts.append("### Past Similar Emails")
        for i, e in enumerate(emails[:5], 1):
            meta = e.get("metadata", {})
            parts.append(
                f"[Email {i}] Subject: {meta.get('subject','?')} | "
                f"From: {meta.get('sender','?')} | Label: {meta.get('label','?')}\n"
                f"{e['content'][:800]}"
            )

    if docs:
        parts.append("\n### Knowledge Documents")
        for i, d in enumerate(docs[:3], 1):
            meta = d.get("metadata", {})
            parts.append(
                f"[Doc {i}] {meta.get('source','?')} ({meta.get('doc_type','?')})\n"
                f"{d['content'][:800]}"
            )

    return "\n\n".join(parts) if parts else "No relevant context found."


# ─────────────────────────────────────────────
# Agent 3 class
# ─────────────────────────────────────────────

class Agent3Drafter:

    def __init__(self, llm: ChatOpenAI, rag_store: RAGStore, gmail_tools: GmailTools):
        self.llm         = llm
        self.rag_store   = rag_store
        self.gmail_tools = gmail_tools

        self.prompt = ChatPromptTemplate.from_messages([
            ("system", DRAFT_SYSTEM),
            ("human",  DRAFT_HUMAN),
        ])
        self.chain = self.prompt | self.llm

    # ─────────────────────────────────────────
    # Public API
    # ─────────────────────────────────────────

    def run(self, input: Agent3Input) -> Agent3Output:
        email    = input.raw_email
        analysis = input.analysis
        label    = input.primary_label

        # Step 1 – Retrieve RAG context
        query = f"{email.subject} {analysis.summary} {' '.join(analysis.key_entities)}"
        similar_emails, knowledge_docs, scores = self.rag_store.retrieve_all_context(
            query       = query,
            label       = label.value,
            email_top_k = 5,
            doc_top_k   = 3,
        )
        context_block = _format_context(similar_emails, knowledge_docs)
        logger.info("[Agent3] Retrieved %d emails + %d docs for context", len(similar_emails), len(knowledge_docs))

        # Step 2 – Generate draft
        instruction = LABEL_INSTRUCTIONS.get(label, "Reply professionally and helpfully.")
        draft_data  = self._generate_draft(
            label           = label.value,
            instruction     = instruction,
            sender          = email.sender,
            subject         = email.subject,
            date            = str(email.date),
            normalized_body = input.normalized_body,
            context_block   = context_block,
            questions_asked = "\n".join(f"- {q}" for q in analysis.questions_asked) or "None",
        )

        draft_subject = draft_data.get("subject", f"Re: {email.subject}")
        draft_body    = draft_data.get("body", "")
        intent        = DraftIntent(draft_data.get("intent", "respond"))
        risk_level    = RiskLevel(draft_data.get("risk_level", "medium"))
        missing_info  = draft_data.get("missing_info", [])

        logger.info("[Agent3] Draft intent=%s risk=%s missing=%d items", intent, risk_level, len(missing_info))

        # Step 3 – Save as Gmail draft
        gmail_draft_id: Optional[str] = None
        try:
            draft_obj = self.gmail_tools.create_draft(
                to        = email.sender,
                subject   = draft_subject,
                body      = draft_body,
                thread_id = email.thread_id,
            )
            gmail_draft_id = draft_obj.get("id")
            logger.info("[Agent3] Gmail draft saved: %s", gmail_draft_id)
        except Exception as exc:
            logger.warning("[Agent3] Could not save Gmail draft: %s", exc)

        # Step 4 – Build output
        retrieved_context = RetrievedContext(
            similar_emails   = similar_emails,
            relevant_docs    = knowledge_docs,
            retrieval_scores = scores,
        )

        return Agent3Output(
            draft_subject  = draft_subject,
            draft_body     = draft_body,
            intent         = intent,
            risk_level     = risk_level,
            missing_info   = missing_info,
            context_used   = retrieved_context,
            gmail_draft_id = gmail_draft_id,
        )

    # ─────────────────────────────────────────
    # Private helpers
    # ─────────────────────────────────────────

    def _generate_draft(self, **kwargs) -> dict:
        """Invoke LLM and parse JSON draft response."""
        response = self.chain.invoke(kwargs)
        raw = response.content.strip()
        raw = re.sub(r"^```json\s*", "", raw)
        raw = re.sub(r"```\s*$",      "", raw)

        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            logger.error("[Agent3] Failed to parse LLM response as JSON:\n%s", raw[:500])
            return {
                "subject":      f"Re: {kwargs.get('subject','')}",
                "body":         raw,
                "intent":       "respond",
                "risk_level":   "high",
                "missing_info": ["LLM returned non-JSON response — manual review required"],
            }
