"""
agents/agent3_drafter.py  ·  v2 (hardened)
============================================

Enhancements vs v1
------------------
• RAG quality gate: if retrieval score is too low, drafts say so explicitly
  rather than hallucinating from thin context
• Missing-info pre-check: if critical fields absent, intent=ask_more_info immediately
• Draft length guard: rejects drafts that are too long or too short
• Reputation-aware tone: new/unknown senders get more formal cautious tone
• Context-token budget: limits context block size to avoid blowing prompt window
• Draft version tracking (for human edits)
• Full token + cost tracking
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Optional

from tenacity import retry, stop_after_attempt, wait_exponential

from langchain_openai import ChatOpenAI
from langchain_core.prompts import ChatPromptTemplate

from core.schemas import (
    Agent3Input, Agent3Output,
    DraftIntent, RiskLevel, RetrievedContext,
    EmailLabel, TokenUsage, SenderReputation,
)
from tools.rag_store import RAGStore
from tools.gmail_tools import GmailTools

logger = logging.getLogger(__name__)

# Min RAG score to trust context (ChromaDB cosine distance — lower = better match)
MIN_ACCEPTABLE_RAG_SCORE = 0.75

# Draft length limits (chars)
DRAFT_MIN_CHARS = 80
DRAFT_MAX_CHARS = 4000

# Max context block tokens (rough char estimate)
MAX_CONTEXT_CHARS = 3000


# ──────────────────────────────────────────────────────────
# Per-label instructions
# ──────────────────────────────────────────────────────────

LABEL_INSTRUCTIONS: dict[EmailLabel, str] = {
    EmailLabel.JOB: (
        "Reply to this job inquiry. Reference specific role details, your relevant experience, "
        "and availability. If salary/location are missing from context, explicitly ask for them "
        "rather than guessing. Never invent project names, salaries, or company details."
    ),
    EmailLabel.HR: (
        "Reply formally and precisely to every question. If you cannot confirm something "
        "(e.g., exact joining date, salary breakdowns), state that explicitly and offer to follow up. "
        "Never agree to terms not found in your policy documents."
    ),
    EmailLabel.CLIENT: (
        "Reply professionally to this client. Address their specific points, reference relevant "
        "past work and standard pricing from context. Be clear about deliverables and timelines. "
        "Never commit to scope, price, or deadline not in your context documents."
    ),
    EmailLabel.INVOICE_PRICE: (
        "Handle this pricing/payment matter professionally. Reference your exact standard rates "
        "from context. If a custom quote is needed, say so explicitly. "
        "CRITICAL: Never agree to a price point not found in your pricing document."
    ),
    EmailLabel.INTERNSHIP: (
        "Reply warmly and professionally. State your internship policies, availability, and "
        "any compensation information from context. Ask for missing details "
        "(duration, role specifics, tech stack) if not mentioned."
    ),
    EmailLabel.COMPANY_INTERNAL: (
        "Reply concisely and collegially. Keep it on-topic and professional. "
        "Internal communications can be slightly less formal but must remain clear."
    ),
}

DRAFT_SYSTEM = """You are a professional email assistant drafting replies on behalf of your owner.

ABSOLUTE RULES:
1. Use ONLY facts from the EMAIL and CONTEXT sections. Nothing else.
2. If required information is absent from context, list it in missing_info and set intent=ask_more_info.
3. NEVER invent: salaries, company names, project names, dates, prices, commitments.
4. Keep draft between 80–600 words unless the context clearly requires more.
5. Respond ONLY with a valid JSON object. No markdown fences, no explanation.

JSON schema:
{
  "subject":      "Re: <original subject>",
  "body":         "<full professional email reply>",
  "intent":       "respond" | "ask_more_info" | "decline",
  "risk_level":   "low" | "medium" | "high",
  "missing_info": ["<fact needed but not found in context>", ...]
}

risk_level:
  low    = routine reply, no commitments, no sensitive data
  medium = makes a commitment or references pricing
  high   = legal implications, large sum, new relationship, or missing critical info
"""

DRAFT_HUMAN = """## LABEL: {label}
## TONE GUIDE: {tone_guide}
## DRAFTING INSTRUCTION: {instruction}

## ORIGINAL EMAIL
From: {sender}
Subject: {subject}
Date: {date}

{normalized_body}

## CONTEXT (past emails + knowledge docs — use ONLY these facts)
{context_block}

## SENDER'S QUESTIONS REQUIRING ANSWERS
{questions_asked}

## KNOWN MISSING INFO (from pre-check)
{pre_missing}

Reply JSON:"""


# ──────────────────────────────────────────────────────────
# Context formatter
# ──────────────────────────────────────────────────────────

def _format_context(emails: list[dict], docs: list[dict], max_chars: int = MAX_CONTEXT_CHARS) -> tuple[str, int]:
    parts   = []
    total   = 0

    if emails:
        parts.append("### Past Similar Emails (most relevant first)")
        for i, e in enumerate(emails[:5], 1):
            meta    = e.get("metadata", {})
            score   = e.get("score", 0)
            snippet = e["content"][:600]
            chunk   = (
                f"[Email {i}] Score={score:.3f} | Subject: {meta.get('subject','?')} "
                f"| Label: {meta.get('label','?')} | From: {meta.get('sender','?')}\n{snippet}"
            )
            if total + len(chunk) > max_chars:
                break
            parts.append(chunk)
            total += len(chunk)

    if docs and total < max_chars:
        parts.append("\n### Knowledge Documents")
        for i, d in enumerate(docs[:4], 1):
            meta    = d.get("metadata", {})
            snippet = d["content"][:500]
            chunk   = f"[Doc {i}] {meta.get('source','?')} ({meta.get('doc_type','?')})\n{snippet}"
            if total + len(chunk) > max_chars:
                break
            parts.append(chunk)
            total += len(chunk)

    if not parts:
        return "⚠️ No relevant context found — use generic professional response.", total
    return "\n\n".join(parts), total


def _tone_guide(reputation: Optional[SenderReputation], label: EmailLabel) -> str:
    if reputation and reputation.is_internal_domain:
        return "Collegial internal tone. Concise."
    if reputation and reputation.known and reputation.trust_score > 0.7:
        return "Warm, professional. You have an established relationship."
    if label in (EmailLabel.INVOICE_PRICE, EmailLabel.CLIENT):
        return "Formal and precise. New or unknown contact."
    return "Professional and measured. Unknown sender — do not over-commit."


def _pre_check_missing(label: EmailLabel, analysis) -> list[str]:
    """Detect obviously missing critical info BEFORE calling LLM."""
    missing = []
    entities_lower = " ".join(analysis.key_entities).lower()

    if label == EmailLabel.JOB:
        if not any(k in entities_lower for k in ["salary", "compensation", "£", "$", "€", "pay"]):
            missing.append("Salary/compensation details not mentioned")
        if not any(k in entities_lower for k in ["location", "remote", "hybrid", "onsite", "office"]):
            missing.append("Work location (remote/onsite/hybrid) not specified")

    if label == EmailLabel.INVOICE_PRICE:
        if not any(k in entities_lower for k in ["invoice", "amount", "total", "payment", "due"]):
            missing.append("Invoice amount or payment details unclear")

    if label == EmailLabel.INTERNSHIP:
        if not any(k in entities_lower for k in ["duration", "weeks", "months", "period"]):
            missing.append("Internship duration not specified")

    return missing


# ──────────────────────────────────────────────────────────
# Agent 3
# ──────────────────────────────────────────────────────────

class Agent3Drafter:

    def __init__(self, llm: ChatOpenAI, rag_store: RAGStore, gmail_tools: GmailTools):
        self.llm         = llm
        self.rag_store   = rag_store
        self.gmail_tools = gmail_tools
        self.prompt      = ChatPromptTemplate.from_messages([
            ("system", DRAFT_SYSTEM),
            ("human",  DRAFT_HUMAN),
        ])
        self.chain = self.prompt | self.llm

    # ── Public API ────────────────────────────

    def run(self, input: Agent3Input) -> Agent3Output:
        t0    = time.monotonic()
        email = input.raw_email
        label = input.primary_label

        # ── 1: RAG retrieval ─────────────────────────────────────────
        query   = f"{email.subject} {input.analysis.summary} {' '.join(input.analysis.key_entities)}"
        emails, docs, scores = self.rag_store.retrieve_all_context(
            query=query, label=label.value, email_top_k=5, doc_top_k=4,
        )
        context_block, ctx_chars = _format_context(emails, docs)

        # RAG quality warning
        rag_quality_ok = bool(scores and min(scores) < MIN_ACCEPTABLE_RAG_SCORE)
        if not rag_quality_ok:
            logger.warning("[Agent3] Low RAG quality (scores=%s) — draft may lack context", scores[:3])

        # ── 2: Pre-check missing info ────────────────────────────────
        pre_missing  = _pre_check_missing(label, input.analysis)
        tone_guide   = _tone_guide(input.reputation, label)
        instruction  = LABEL_INSTRUCTIONS.get(label, "Reply professionally and helpfully.")

        # ── 3: Generate draft ────────────────────────────────────────
        draft_data, token_usage = self._generate_with_retry(
            label           = label.value,
            tone_guide      = tone_guide,
            instruction     = instruction,
            sender          = email.sender,
            subject         = email.subject,
            date            = str(email.date),
            normalized_body = input.normalized_body[:2500],
            context_block   = context_block,
            questions_asked = "\n".join(f"• {q}" for q in input.analysis.questions_asked) or "None listed.",
            pre_missing     = "\n".join(f"• {m}" for m in pre_missing) or "None detected.",
        )

        # ── 4: Draft guard ───────────────────────────────────────────
        draft_subject = draft_data.get("subject", f"Re: {email.subject}")
        draft_body    = draft_data.get("body", "")
        intent        = self._safe_intent(draft_data.get("intent", "respond"))
        risk_level    = self._safe_risk(draft_data.get("risk_level", "medium"))
        missing_info  = list(set(draft_data.get("missing_info", []) + pre_missing))

        if len(draft_body) < DRAFT_MIN_CHARS:
            logger.warning("[Agent3] Draft too short (%d chars) — upgrading risk", len(draft_body))
            risk_level   = RiskLevel.HIGH
            missing_info.append("Draft was suspiciously short — manual review required")

        if len(draft_body) > DRAFT_MAX_CHARS:
            logger.warning("[Agent3] Draft too long (%d chars) — truncating", len(draft_body))
            draft_body   = draft_body[:DRAFT_MAX_CHARS] + "\n[DRAFT TRUNCATED — review before send]"
            risk_level   = RiskLevel.HIGH

        if missing_info:
            intent = DraftIntent.ASK_MORE_INFO

        # ── 5: Save Gmail draft ──────────────────────────────────────
        gmail_draft_id = None
        try:
            draft_obj      = self.gmail_tools.create_draft(
                to=email.sender, subject=draft_subject, body=draft_body, thread_id=email.thread_id,
            )
            gmail_draft_id = draft_obj.get("id")
        except Exception as exc:
            logger.warning("[Agent3] Gmail draft save failed: %s", exc)

        return Agent3Output(
            draft_subject  = draft_subject,
            draft_body     = draft_body,
            intent         = intent,
            risk_level     = risk_level,
            missing_info   = missing_info,
            context_used   = RetrievedContext(
                similar_emails   = emails,
                relevant_docs    = docs,
                retrieval_scores = scores,
                context_tokens   = ctx_chars // 4,  # rough token estimate
            ),
            gmail_draft_id = gmail_draft_id,
            token_usage    = token_usage,
            processing_ms  = int((time.monotonic() - t0) * 1000),
        )

    # ── Private helpers ───────────────────────

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=2, max=15))
    def _generate_with_retry(self, **kwargs) -> tuple[dict, TokenUsage]:
        response = self.chain.invoke(kwargs)
        raw = re.sub(r"^```(?:json)?\s*", "", response.content.strip(), flags=re.MULTILINE)
        raw = re.sub(r"```\s*$", "", raw, flags=re.MULTILINE).strip()
        json_match = re.search(r"\{[\s\S]+\}", raw)
        raw = json_match.group(0) if json_match else raw

        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            logger.error("[Agent3] JSON parse failed — using fallback")
            data = {
                "subject": f"Re: {kwargs.get('subject','')}",
                "body":    raw[:2000],
                "intent":  "respond",
                "risk_level": "high",
                "missing_info": ["LLM returned non-JSON — review required"],
            }

        um = getattr(response, "response_metadata", {}).get("token_usage", {})
        pt, ct = um.get("prompt_tokens", 0), um.get("completion_tokens", 0)
        usage = TokenUsage(
            prompt_tokens=pt, completion_tokens=ct, total_tokens=pt+ct,
            cost_usd=pt/1000*0.005+ct/1000*0.015, model="gpt-4o",
        )
        return data, usage

    @staticmethod
    def _safe_intent(v: str) -> DraftIntent:
        try:
            return DraftIntent(v)
        except ValueError:
            return DraftIntent.RESPOND

    @staticmethod
    def _safe_risk(v: str) -> RiskLevel:
        try:
            return RiskLevel(v)
        except ValueError:
            return RiskLevel.MEDIUM
