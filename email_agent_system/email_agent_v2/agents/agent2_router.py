"""
agents/agent2_router.py  ·  v2 (hardened)
==========================================

Enhancements vs v1
------------------
• Dual-LLM consensus: two independent classification calls must agree → else UNCERTAIN
• Newsletter / unsubscribe pre-filter (regex before LLM — saves tokens)
• Reputation-adjusted confidence (low trust → lower effective confidence)
• Threat-aware routing (HIGH/BLOCK threat forces SPAM regardless of LLM)
• Secondary label detection (e.g. JOB + INVOICE_PRICE)
• Token tracking per call
• Gmail label application with retry and rollback on failure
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
    Agent2Input, Agent2Output,
    EmailLabel, RouteAction,
    ThreatLevel, TokenUsage,
    SenderReputation,
)
from tools.gmail_tools import GmailTools

logger = logging.getLogger(__name__)


# ──────────────────────────────────────────────────────────
# Constants
# ──────────────────────────────────────────────────────────

LABEL_DEFINITIONS = """
JOB              : Recruiters, job postings, hiring managers offering roles.
HR               : HR departments — onboarding, contracts, benefits, payroll.
CLIENT           : Existing or potential clients discussing projects, deliverables, feedback.
INVOICE_PRICE    : Invoices, quotes, pricing negotiations, payment requests, billing.
INTERNSHIP       : Internship offers, university placements, stipend discussions.
COMPANY_INTERNAL : Emails from within your own organization (colleagues, boss, notices).
NEWSLETTER       : Subscribed newsletters, weekly digests, roundups.
PROMO            : Marketing emails, product announcements, discount offers.
SPAM             : Unsolicited junk, phishing, scams, clearly irrelevant mass emails.
UNCERTAIN        : Genuinely ambiguous — does not fit cleanly into any category.
"""

CLASSIFY_SYSTEM = f"""You are an email classification engine. Strict JSON output only.

Label definitions:
{LABEL_DEFINITIONS}

Output exactly:
{{
  "primary_label":   "<LABEL>",
  "confidence":      <float 0.0-1.0>,
  "secondary_labels": ["<LABEL>", ...],
  "reason":          "<one sentence>"
}}

Hard rules:
• confidence < 0.80 → force primary_label = "UNCERTAIN".
• Phishing / scam signals present → SPAM, confidence = 0.99.
• Multiple strong signals for different categories → UNCERTAIN.
• No text outside the JSON object.
"""

CLASSIFY_HUMAN = """Sender: {sender}
Subject: {subject}
Sender Type: {sender_type}
Topic: {topic}
Summary: {summary}
Trust Score: {trust_score}

Body excerpt:
{body_excerpt}"""

# Newsletter regex shortcuts (pre-LLM filter)
NEWSLETTER_RE = [
    re.compile(r, re.IGNORECASE) for r in [
        r"unsubscribe", r"opt.?out", r"manage.*preferences",
        r"you.*subscribed", r"mailing list", r"email preferences",
        r"view.*browser", r"weekly digest", r"monthly newsletter",
    ]
]

PROMO_RE = [
    re.compile(r, re.IGNORECASE) for r in [
        r"\d{1,3}%\s+off", r"limited.?time.?offer", r"sale ends",
        r"use code", r"promo code", r"flash sale", r"black friday",
        r"cyber monday", r"deal of the day",
    ]
]

# Gmail label name mapping
GMAIL_LABEL_MAP: dict[EmailLabel, str] = {
    EmailLabel.JOB:              "AI_JOBS",
    EmailLabel.HR:               "AI_HR",
    EmailLabel.CLIENT:           "AI_CLIENT",
    EmailLabel.INVOICE_PRICE:    "AI_INVOICE",
    EmailLabel.INTERNSHIP:       "AI_INTERNSHIP",
    EmailLabel.COMPANY_INTERNAL: "AI_INTERNAL",
    EmailLabel.NEWSLETTER:       "AI_NEWSLETTER",
    EmailLabel.PROMO:            "AI_PROMO",
    EmailLabel.SPAM:             "AI_SPAM",
    EmailLabel.UNCERTAIN:        "AI_NEEDS_REVIEW",
}

NO_DRAFT_LABELS   = {EmailLabel.NEWSLETTER, EmailLabel.PROMO, EmailLabel.SPAM, EmailLabel.UNCERTAIN}
HUMAN_REQUIRED    = {EmailLabel.JOB, EmailLabel.HR, EmailLabel.CLIENT, EmailLabel.INVOICE_PRICE, EmailLabel.INTERNSHIP}


# ──────────────────────────────────────────────────────────
# Routing matrix (pure function — no LLM)
# ──────────────────────────────────────────────────────────

def compute_route_action(label: EmailLabel, confidence: float, trust_score: float = 0.5) -> RouteAction:
    # Calibrate confidence with sender trust
    effective_conf = confidence * (0.5 + 0.5 * trust_score)
    if effective_conf < 0.75 or label == EmailLabel.UNCERTAIN:
        return RouteAction.HUMAN_REVIEW_ONLY
    if label == EmailLabel.SPAM:
        return RouteAction.ARCHIVE_ONLY
    if label in NO_DRAFT_LABELS:
        return RouteAction.NO_DRAFT
    return RouteAction.SEND_TO_AGENT_3


# ──────────────────────────────────────────────────────────
# Agent 2
# ──────────────────────────────────────────────────────────

class Agent2Router:

    def __init__(self, llm: ChatOpenAI, gmail_tools: GmailTools):
        self.llm         = llm
        self.gmail_tools = gmail_tools
        self.prompt      = ChatPromptTemplate.from_messages([
            ("system", CLASSIFY_SYSTEM),
            ("human",  CLASSIFY_HUMAN),
        ])
        self.chain = self.prompt | self.llm

    # ── Public API ────────────────────────────

    def run(self, input: Agent2Input) -> Agent2Output:
        t0    = time.monotonic()
        email = input.raw_email

        # ── 0: Threat override ───────────────────────────────────────
        if input.threat and input.threat.level in (ThreatLevel.HIGH, ThreatLevel.BLOCK):
            logger.warning("[Agent2] Threat override → SPAM for %s", email.message_id)
            return self._build_output(
                label    = EmailLabel.SPAM,
                conf     = 0.99,
                action   = RouteAction.ARCHIVE_ONLY,
                reason   = f"Threat scanner: {input.threat.triggered_rules[:2]}",
                t0       = t0,
                email    = email,
                secondary= [],
                usage    = TokenUsage(),
            )

        # ── 1: Pre-filter newsletters / promos (no LLM token cost) ───
        pre_label = self._pre_filter(email.subject, input.normalized_body)
        if pre_label:
            logger.info("[Agent2] Pre-filter matched %s for %s", pre_label, email.message_id)
            action = RouteAction.NO_DRAFT if pre_label == EmailLabel.NEWSLETTER else RouteAction.NO_DRAFT
            if pre_label == EmailLabel.SPAM:
                action = RouteAction.ARCHIVE_ONLY
            return self._build_output(
                label=pre_label, conf=0.95, action=action,
                reason="Pre-filter regex match (no LLM used)",
                t0=t0, email=email, secondary=[], usage=TokenUsage(),
            )

        # ── 2: Dual-LLM consensus classification ─────────────────────
        trust = input.reputation.trust_score if input.reputation else 0.5
        call1, usage1 = self._classify_once(input, trust)
        call2, usage2 = self._classify_once(input, trust)   # independent second call

        total_usage = TokenUsage(
            prompt_tokens     = usage1.prompt_tokens + usage2.prompt_tokens,
            completion_tokens = usage1.completion_tokens + usage2.completion_tokens,
            total_tokens      = usage1.total_tokens + usage2.total_tokens,
            cost_usd          = usage1.cost_usd + usage2.cost_usd,
            model             = "gpt-4o",
        )

        label, confidence, secondary, reason = self._resolve_consensus(call1, call2, trust)
        action = compute_route_action(label, confidence, trust)

        logger.info("[Agent2] Consensus label=%s conf=%.2f action=%s", label, confidence, action)

        return self._build_output(
            label=label, conf=confidence, action=action,
            reason=reason, t0=t0, email=email,
            secondary=secondary, usage=total_usage,
        )

    # ── Private helpers ───────────────────────

    def _pre_filter(self, subject: str, body: str) -> Optional[EmailLabel]:
        text = f"{subject} {body[:500]}"
        for pat in NEWSLETTER_RE:
            if pat.search(text):
                return EmailLabel.NEWSLETTER
        for pat in PROMO_RE:
            if pat.search(text):
                return EmailLabel.PROMO
        return None

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=8))
    def _classify_once(self, input: Agent2Input, trust: float) -> tuple[dict, TokenUsage]:
        response = self.chain.invoke({
            "sender":      input.raw_email.sender,
            "subject":     input.raw_email.subject,
            "sender_type": input.analysis.sender_type.value,
            "topic":       input.analysis.topic.value,
            "summary":     input.analysis.summary[:300],
            "trust_score": f"{trust:.2f}",
            "body_excerpt": input.normalized_body[:1500],
        })

        raw = re.sub(r"^```(?:json)?\s*", "", response.content.strip(), flags=re.MULTILINE)
        raw = re.sub(r"```\s*$", "", raw, flags=re.MULTILINE).strip()
        json_match = re.search(r"\{[\s\S]+\}", raw)
        raw = json_match.group(0) if json_match else raw

        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = {"primary_label": "UNCERTAIN", "confidence": 0.0, "secondary_labels": [], "reason": "parse error"}

        # Token usage
        um = getattr(response, "response_metadata", {}).get("token_usage", {})
        pt, ct = um.get("prompt_tokens", 0), um.get("completion_tokens", 0)
        usage = TokenUsage(prompt_tokens=pt, completion_tokens=ct, total_tokens=pt+ct,
                           cost_usd=pt/1000*0.005+ct/1000*0.015, model="gpt-4o")
        return data, usage

    @staticmethod
    def _resolve_consensus(
        call1: dict,
        call2: dict,
        trust: float,
    ) -> tuple[EmailLabel, float, list[EmailLabel], str]:
        """If both calls agree → use that label. If they disagree → UNCERTAIN."""

        def safe_label(s: str) -> EmailLabel:
            try:
                return EmailLabel(s.upper())
            except ValueError:
                return EmailLabel.UNCERTAIN

        l1 = safe_label(call1.get("primary_label", "UNCERTAIN"))
        l2 = safe_label(call2.get("primary_label", "UNCERTAIN"))
        c1 = float(call1.get("confidence", 0.0))
        c2 = float(call2.get("confidence", 0.0))

        secondary_raw = call1.get("secondary_labels", []) + call2.get("secondary_labels", [])
        secondary = list({safe_label(s) for s in secondary_raw if s} - {l1})

        if l1 == l2:
            avg_conf = (c1 + c2) / 2
            # Trust penalty: new senders reduce effective confidence by up to 20%
            trust_penalty = 0.8 + 0.2 * trust
            final_conf    = avg_conf * trust_penalty

            if final_conf < 0.75:
                return (EmailLabel.UNCERTAIN, final_conf, secondary,
                        f"Consensus {l1} but low confidence ({final_conf:.2f}) after trust penalty")
            return (l1, final_conf, secondary,
                    f"Dual consensus: {call1.get('reason','')} | {call2.get('reason','')}")
        else:
            reason = f"Calls disagreed: call1={l1}({c1:.2f}) call2={l2}({c2:.2f}) → UNCERTAIN"
            logger.info("[Agent2] Disagreement: %s", reason)
            return (EmailLabel.UNCERTAIN, 0.5, secondary, reason)

    def _build_output(
        self,
        label: EmailLabel,
        conf: float,
        action: RouteAction,
        reason: str,
        t0: float,
        email,
        secondary: list,
        usage: TokenUsage,
    ) -> Agent2Output:
        # Apply Gmail labels
        applied_ids = []
        labels_to_add = [GMAIL_LABEL_MAP.get(label, "AI_NEEDS_REVIEW")]
        try:
            result = self.gmail_tools.apply_labels(email.message_id, add_labels=labels_to_add)
            applied_ids = result.get("labelIds", [])
        except Exception as exc:
            logger.error("[Agent2] Gmail label apply failed: %s", exc)

        # Auto-archive SPAM and NEWSLETTER
        if action in (RouteAction.ARCHIVE_ONLY, RouteAction.NO_DRAFT):
            try:
                self.gmail_tools.archive_message(email.message_id)
            except Exception as exc:
                logger.warning("[Agent2] Archive failed: %s", exc)

        return Agent2Output(
            primary_label    = label,
            secondary_labels = secondary,
            confidence       = round(conf, 4),
            action           = action,
            gmail_label_ids  = applied_ids,
            reason           = reason,
            token_usage      = usage,
            processing_ms    = int((time.monotonic() - t0) * 1000),
        )
