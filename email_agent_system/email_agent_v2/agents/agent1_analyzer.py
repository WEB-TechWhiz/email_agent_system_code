"""
agents/agent1_analyzer.py  ·  v2 (hardened)
=============================================

Enhancements vs v1
------------------
• Pre-checks threat signal BEFORE calling LLM (blocks BLOCK-level threats instantly)
• Reputation-aware analysis (adjusts urgency for flagged senders)
• LLM retry with exponential backoff (tenacity)
• Token usage tracking returned in output
• Processing time measurement
• Language detection hint in analysis
• Structured-output-safe JSON extraction (handles more malformed responses)
• Body fingerprint stored in metadata for dedup
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from datetime import datetime
from typing import Optional

import markdownify
from bs4 import BeautifulSoup
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type

from langchain_openai import ChatOpenAI
from langchain_core.prompts import ChatPromptTemplate
from openai import RateLimitError, APIError

from core.schemas import (
    Agent1Input, Agent1Output, EmailAnalysis,
    SenderType, TopicType, UrgencyLevel,
    ThreatLevel, TokenUsage,
)
from tools.rag_store import RAGStore

logger = logging.getLogger(__name__)

# GPT-4o pricing per 1k tokens (approximate)
COST_PER_1K_PROMPT     = 0.005
COST_PER_1K_COMPLETION = 0.015


# ──────────────────────────────────────────────────────────
# Prompts
# ──────────────────────────────────────────────────────────

ANALYSIS_SYSTEM = """You are a precise email metadata extraction engine.

Return ONLY a valid JSON object — no markdown fences, no explanation:
{
  "sender_type":     "recruiter"|"hr"|"client"|"internal"|"unknown",
  "topic":           "job"|"interview"|"internship"|"payment"|"project"|"marketing"|"newsletter"|"spam"|"other",
  "urgency":         "low"|"normal"|"high",
  "summary":         "≤80-word plain-English summary of what the sender wants",
  "key_entities":    ["companies","roles","technologies","amounts","deadlines"],
  "questions_asked": ["each explicit question the sender asks, verbatim or close paraphrase"],
  "language":        "ISO 639-1 code, e.g. en, de, fr",
  "word_count":      <integer>
}

Rules:
• urgency=high ONLY for: deadline ≤48h, interview scheduled, legal/payment overdue.
• If DKIM/SPF failed or scam signals present → set topic=spam and urgency=low.
• questions_asked must cover ALL answerable questions in the email.
• NEVER include any text outside the JSON object.
"""

ANALYSIS_HUMAN = """Sender Auth: DKIM={dkim} SPF={spf}
Sender Trust Score: {trust_score}
From: {sender}
Subject: {subject}
Date: {date}

Email Body:
{body}"""


# ──────────────────────────────────────────────────────────
# HTML normalizer
# ──────────────────────────────────────────────────────────

def normalize_email_body(html_body: str, plain_body: str | None = None) -> str:
    if html_body:
        soup = BeautifulSoup(html_body, "html.parser")
        for tag in soup(["script", "style", "img", "head", "noscript", "meta", "link"]):
            tag.decompose()
        # Remove tracking pixels (tiny imgs already stripped) and hidden divs
        for div in soup.find_all("div", style=re.compile(r"display:\s*none", re.I)):
            div.decompose()
        cleaned_html = str(soup)
        md = markdownify.markdownify(cleaned_html, heading_style="ATX", strip=["a", "img"])
        md = re.sub(r"\n{3,}", "\n\n", md).strip()
        md = re.sub(r"[ \t]{2,}", " ", md)
        if len(md) > 80:
            return md

    if plain_body:
        # Normalize plain text
        text = re.sub(r"\r\n", "\n", plain_body)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()

    return "[No readable body found]"


def body_fingerprint(normalized_body: str, sender: str) -> str:
    raw = f"{sender}|{normalized_body[:500]}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


# ──────────────────────────────────────────────────────────
# Agent 1
# ──────────────────────────────────────────────────────────

class Agent1Analyzer:

    def __init__(self, llm: ChatOpenAI, rag_store: RAGStore):
        self.llm       = llm
        self.rag_store = rag_store
        self.prompt    = ChatPromptTemplate.from_messages([
            ("system", ANALYSIS_SYSTEM),
            ("human",  ANALYSIS_HUMAN),
        ])
        self.chain = self.prompt | self.llm

    # ── Public API ────────────────────────────

    def run(self, input: Agent1Input) -> Agent1Output:
        t0    = time.monotonic()
        email = input.raw_email
        threat = input.threat
        reputation = input.reputation

        # ── Pre-check: BLOCK-level threat bypasses LLM ──────────────
        if threat and threat.level == ThreatLevel.BLOCK:
            logger.warning("[Agent1] BLOCK threat on %s — short-circuiting to spam", email.message_id)
            analysis = EmailAnalysis(
                sender_type     = SenderType.UNKNOWN,
                topic           = TopicType.SPAM,
                urgency         = UrgencyLevel.LOW,
                summary         = f"BLOCKED: {'; '.join(threat.triggered_rules[:3])}",
                key_entities    = [],
                questions_asked = [],
                language        = "en",
                word_count      = 0,
            )
            memory_id = self.rag_store.store_email(
                normalized_body = "[BLOCKED BY THREAT SCANNER]",
                message_id      = email.message_id,
                thread_id       = email.thread_id,
                sender          = email.sender,
                subject         = email.subject,
                label           = "SPAM",
                sender_type     = "unknown",
                topic           = "spam",
                urgency         = "low",
                date            = str(email.date),
            )
            return Agent1Output(
                analysis        = analysis,
                memory_id       = memory_id,
                normalized_body = "[BLOCKED]",
                metadata        = {"blocked": True, "threat_level": "BLOCK"},
                token_usage     = TokenUsage(),
                processing_ms   = int((time.monotonic() - t0) * 1000),
            )

        # ── Normal path ─────────────────────────────────────────────
        normalized_body = normalize_email_body(email.body_html, email.body_text)
        logger.info("[Agent1] Normalized %s (%d chars)", email.message_id, len(normalized_body))

        # LLM analysis with retry
        analysis, token_usage = self._analyze_with_retry(
            sender      = email.sender,
            subject     = email.subject,
            date        = str(email.date),
            body        = normalized_body,
            dkim        = str(email.dkim_pass),
            spf         = str(email.spf_pass),
            trust_score = f"{reputation.trust_score:.2f}" if reputation else "0.50",
        )

        # Override urgency for flagged senders
        if reputation and reputation.flagged:
            analysis.urgency = UrgencyLevel.HIGH
            logger.info("[Agent1] Upgraded urgency to HIGH for flagged sender %s", email.sender)

        # Write to RAG (only writer)
        memory_id = self.rag_store.store_email(
            normalized_body = normalized_body,
            message_id      = email.message_id,
            thread_id       = email.thread_id,
            sender          = email.sender,
            subject         = email.subject,
            label           = "",   # filled after Agent 2
            sender_type     = analysis.sender_type.value,
            topic           = analysis.topic.value,
            urgency         = analysis.urgency.value,
            date            = str(email.date),
        )

        metadata = {
            "message_id":   email.message_id,
            "thread_id":    email.thread_id,
            "sender":       email.sender,
            "subject":      email.subject,
            "date":         str(email.date),
            "body_fp":      body_fingerprint(normalized_body, email.sender),
            "threat_level": threat.level.value if threat else "none",
        }

        return Agent1Output(
            analysis        = analysis,
            memory_id       = memory_id,
            normalized_body = normalized_body,
            metadata        = metadata,
            token_usage     = token_usage,
            processing_ms   = int((time.monotonic() - t0) * 1000),
        )

    # ── Private ───────────────────────────────

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=20),
        retry=retry_if_exception_type((RateLimitError, APIError)),
        reraise=True,
    )
    def _analyze_with_retry(self, **kwargs) -> tuple[EmailAnalysis, TokenUsage]:
        truncated = kwargs.copy()
        if len(truncated.get("body", "")) > 4000:
            truncated["body"] = truncated["body"][:4000] + "\n[TRUNCATED]"

        response = self.chain.invoke(truncated)
        raw      = response.content.strip()

        # Token tracking
        usage_meta = getattr(response, "response_metadata", {}).get("token_usage", {})
        prompt_tok = usage_meta.get("prompt_tokens", 0)
        comp_tok   = usage_meta.get("completion_tokens", 0)
        token_usage = TokenUsage(
            prompt_tokens     = prompt_tok,
            completion_tokens = comp_tok,
            total_tokens      = prompt_tok + comp_tok,
            model             = "gpt-4o",
            cost_usd          = (prompt_tok / 1000 * COST_PER_1K_PROMPT +
                                 comp_tok   / 1000 * COST_PER_1K_COMPLETION),
        )

        analysis = self._parse_analysis(raw)
        return analysis, token_usage

    @staticmethod
    def _parse_analysis(raw: str) -> EmailAnalysis:
        """Robust JSON parser that handles fences, leading text, and partial JSON."""
        # Strip markdown fences
        raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.MULTILINE)
        raw = re.sub(r"```\s*$",          "", raw, flags=re.MULTILINE)
        raw = raw.strip()

        # If model added preamble text, extract the JSON object
        json_match = re.search(r"\{[\s\S]+\}", raw)
        if json_match:
            raw = json_match.group(0)

        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            logger.error("[Agent1] JSON parse failed: %s | raw=%s", exc, raw[:200])
            # Safe defaults
            data = {}

        def safe_enum(cls, value, default):
            try:
                return cls(value)
            except (ValueError, KeyError):
                return default

        return EmailAnalysis(
            sender_type     = safe_enum(SenderType,  data.get("sender_type"),  SenderType.UNKNOWN),
            topic           = safe_enum(TopicType,   data.get("topic"),        TopicType.OTHER),
            urgency         = safe_enum(UrgencyLevel, data.get("urgency"),     UrgencyLevel.NORMAL),
            summary         = str(data.get("summary", ""))[:200],
            key_entities    = [str(e) for e in data.get("key_entities", [])][:20],
            questions_asked = [str(q) for q in data.get("questions_asked", [])][:20],
            language        = str(data.get("language", "en"))[:5],
            word_count      = int(data.get("word_count", 0)),
        )
