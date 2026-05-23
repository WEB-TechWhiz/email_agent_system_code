"""
agents/agent2_router.py
========================
Agent 2 – Label & Routing Master

Responsibilities
----------------
1. Classify the email into a strict label set with confidence score.
2. Determine the route action (archive / no-draft / agent3 / human-only).
3. Apply the computed label to the Gmail message via Gmail API.
4. Optionally archive SPAM/NEWSLETTER automatically.

Label set (from schemas):
  JOB, HR, CLIENT, INVOICE_PRICE, INTERNSHIP, COMPANY_INTERNAL,
  NEWSLETTER, PROMO, SPAM, UNCERTAIN
"""

from __future__ import annotations

import json
import logging
import re

from langchain_openai import ChatOpenAI
from langchain.prompts import ChatPromptTemplate

from core.schemas import (
    Agent2Input, Agent2Output,
    EmailLabel, RouteAction,
)
from tools.gmail_tools import GmailTools

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────
# Label definitions (fed to LLM as few-shot)
# ─────────────────────────────────────────────

LABEL_DEFINITIONS = """
JOB              : Recruiters, job postings, hiring managers reaching out with roles.
HR               : HR departments, onboarding, employment contracts, benefits, payroll.
CLIENT           : Existing or potential clients discussing projects, deliverables, feedback.
INVOICE_PRICE    : Invoices, quotes, pricing discussions, payment requests, billing.
INTERNSHIP       : Internship offers, university programs, stipend discussions.
COMPANY_INTERNAL : Emails from within your own organization (colleagues, boss, company notices).
NEWSLETTER       : Subscribed newsletters, digests, roundups.
PROMO            : Promotional/marketing emails, deals, product announcements.
SPAM             : Unsolicited junk, phishing attempts, clearly irrelevant mass emails.
UNCERTAIN        : Doesn't fit cleanly into any category above, or is ambiguous.
"""

CLASSIFY_SYSTEM = f"""You are an email classification engine.
Classify the email into exactly ONE of these labels based on the definitions:
{LABEL_DEFINITIONS}

Return ONLY a JSON object with these fields:
{{
  "primary_label": "<label>",
  "confidence": <float 0.0-1.0>,
  "reason": "<1-sentence explanation>"
}}

Rules:
- confidence < 0.8 → set primary_label to "UNCERTAIN".
- If email looks like phishing or scam → SPAM.
- When in doubt → UNCERTAIN.
- Return ONLY the JSON, no markdown, no extra text.
"""

CLASSIFY_HUMAN = """Sender Type: {sender_type}
Topic: {topic}
Urgency: {urgency}
Summary: {summary}

Subject: {subject}
From: {sender}

Body excerpt:
{body_excerpt}"""


# ─────────────────────────────────────────────
# Label → Gmail label name mapping
# ─────────────────────────────────────────────

GMAIL_LABEL_NAMES: dict[EmailLabel, list[str]] = {
    EmailLabel.JOB:              ["AI_JOBS"],
    EmailLabel.HR:               ["AI_HR"],
    EmailLabel.CLIENT:           ["AI_CLIENT"],
    EmailLabel.INVOICE_PRICE:    ["AI_INVOICE"],
    EmailLabel.INTERNSHIP:       ["AI_INTERNSHIP"],
    EmailLabel.COMPANY_INTERNAL: ["AI_INTERNAL"],
    EmailLabel.NEWSLETTER:       ["AI_NEWSLETTER"],
    EmailLabel.PROMO:            ["AI_PROMO"],
    EmailLabel.SPAM:             ["AI_SPAM"],
    EmailLabel.UNCERTAIN:        ["AI_NEEDS_REVIEW"],
}

# Labels that always skip auto-draft
NO_DRAFT_LABELS = {EmailLabel.NEWSLETTER, EmailLabel.PROMO, EmailLabel.SPAM, EmailLabel.UNCERTAIN}

# Labels that require human review before send (never auto-send)
HUMAN_REQUIRED_LABELS = {
    EmailLabel.JOB, EmailLabel.HR, EmailLabel.CLIENT,
    EmailLabel.INVOICE_PRICE, EmailLabel.INTERNSHIP,
}


# ─────────────────────────────────────────────
# Routing matrix
# ─────────────────────────────────────────────

def compute_route_action(label: EmailLabel, confidence: float) -> RouteAction:
    """Deterministic routing logic (no LLM needed)."""
    if confidence < 0.8 or label == EmailLabel.UNCERTAIN:
        return RouteAction.HUMAN_REVIEW_ONLY
    if label == EmailLabel.SPAM:
        return RouteAction.ARCHIVE_ONLY
    if label in NO_DRAFT_LABELS:
        return RouteAction.NO_DRAFT
    return RouteAction.SEND_TO_AGENT_3


# ─────────────────────────────────────────────
# Agent 2 class
# ─────────────────────────────────────────────

class Agent2Router:

    def __init__(self, llm: ChatOpenAI, gmail_tools: GmailTools):
        self.llm         = llm
        self.gmail_tools = gmail_tools

        self.prompt = ChatPromptTemplate.from_messages([
            ("system", CLASSIFY_SYSTEM),
            ("human",  CLASSIFY_HUMAN),
        ])
        self.chain = self.prompt | self.llm

    # ─────────────────────────────────────────
    # Public API
    # ─────────────────────────────────────────

    def run(self, input: Agent2Input) -> Agent2Output:
        email    = input.raw_email
        analysis = input.analysis

        # Step 1 – LLM classification
        label, confidence, reason = self._classify(
            sender_type  = analysis.sender_type.value,
            topic        = analysis.topic.value,
            urgency      = analysis.urgency.value,
            summary      = analysis.summary,
            subject      = email.subject,
            sender       = email.sender,
            body_excerpt = input.normalized_body[:2000],
        )
        logger.info("[Agent2] Label=%s conf=%.2f action→%s", label, confidence, "")

        # Step 2 – Determine route
        action = compute_route_action(label, confidence)
        logger.info("[Agent2] Route action: %s", action)

        # Step 3 – Apply Gmail labels
        labels_to_add = GMAIL_LABEL_NAMES.get(label, ["AI_NEEDS_REVIEW"])
        applied_ids   = []
        try:
            result = self.gmail_tools.apply_labels(
                message_id = email.message_id,
                add_labels = labels_to_add,
            )
            applied_ids = result.get("labelIds", [])
        except Exception as exc:
            logger.warning("[Agent2] Failed to apply Gmail labels: %s", exc)

        # Step 4 – Auto-archive SPAM / NEWSLETTER
        if action in (RouteAction.ARCHIVE_ONLY, RouteAction.NO_DRAFT):
            try:
                self.gmail_tools.archive_message(email.message_id)
                logger.info("[Agent2] Archived %s", email.message_id)
            except Exception as exc:
                logger.warning("[Agent2] Archive failed: %s", exc)

        return Agent2Output(
            primary_label  = label,
            confidence     = confidence,
            action         = action,
            gmail_label_ids= applied_ids,
            reason         = reason,
        )

    # ─────────────────────────────────────────
    # Private helpers
    # ─────────────────────────────────────────

    def _classify(
        self,
        sender_type:  str,
        topic:        str,
        urgency:      str,
        summary:      str,
        subject:      str,
        sender:       str,
        body_excerpt: str,
    ) -> tuple[EmailLabel, float, str]:
        """Call LLM classifier and return (label, confidence, reason)."""
        response = self.chain.invoke({
            "sender_type":  sender_type,
            "topic":        topic,
            "urgency":      urgency,
            "summary":      summary,
            "subject":      subject,
            "sender":       sender,
            "body_excerpt": body_excerpt,
        })

        raw = response.content.strip()
        raw = re.sub(r"^```json\s*", "", raw)
        raw = re.sub(r"```\s*$",      "", raw)

        data = json.loads(raw)

        label_str  = data.get("primary_label", "UNCERTAIN").upper()
        confidence = float(data.get("confidence", 0.5))
        reason     = data.get("reason", "")

        # Validate label; fall back to UNCERTAIN if unknown
        try:
            label = EmailLabel(label_str)
        except ValueError:
            label      = EmailLabel.UNCERTAIN
            confidence = 0.0
            reason     = f"Unknown label '{label_str}' returned by LLM"

        # Enforce confidence gate
        if confidence < 0.8:
            label  = EmailLabel.UNCERTAIN
            reason = f"Low confidence ({confidence:.2f}): {reason}"

        return label, confidence, reason
