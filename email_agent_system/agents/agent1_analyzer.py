"""
agents/agent1_analyzer.py
==========================
Agent 1 – Deep Inbox Analyzer & Memory Writer

Responsibilities
----------------
1. Normalize raw email (HTML → Markdown).
2. Extract structured analysis (sender_type, topic, urgency, summary, entities).
3. Write the normalized email + metadata into RAG vector memory.
4. Return analysis + memory_id to the pipeline.

This is the ONLY agent that writes to RAG memory.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime

import markdownify
from bs4 import BeautifulSoup

from langchain_openai import ChatOpenAI
from langchain.prompts import ChatPromptTemplate
from langchain.output_parsers import PydanticOutputParser

from core.schemas import (
    Agent1Input, Agent1Output, EmailAnalysis,
    SenderType, TopicType, UrgencyLevel,
)
from tools.rag_store import RAGStore

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────
# System prompt
# ─────────────────────────────────────────────

ANALYSIS_SYSTEM = """You are an intelligent email analysis engine.
Your job is to deeply understand an incoming email and extract structured metadata.

Return a JSON object with EXACTLY these fields:
{
  "sender_type": one of ["recruiter","hr","client","internal","unknown"],
  "topic":       one of ["job","interview","internship","payment","project","marketing","newsletter","spam","other"],
  "urgency":     one of ["low","normal","high"],
  "summary":     "≤80-word plain-English summary of what the sender wants",
  "key_entities": ["list of companies, roles, technologies, dollar amounts, deadlines"],
  "questions_asked": ["verbatim questions the sender asked that need a reply"]
}

Rules:
- Be conservative: if unsure between recruiter/hr, pick the more specific one.
- urgency=high only when: deadline mentioned, interview scheduled, legal/payment issue.
- Return ONLY the JSON object, no markdown fences, no extra text.
"""

ANALYSIS_HUMAN = """From: {sender}
Subject: {subject}
Date: {date}

Email Body:
{body}"""


# ─────────────────────────────────────────────
# HTML → Markdown normalizer
# ─────────────────────────────────────────────

def normalize_email_body(html_body: str, plain_body: str | None = None) -> str:
    """
    Convert HTML email to clean Markdown.
    Falls back to plain text if HTML parsing produces too little content.
    """
    if html_body:
        # Strip tracking pixels and style/script tags
        soup = BeautifulSoup(html_body, "html.parser")
        for tag in soup(["script", "style", "img", "head"]):
            tag.decompose()
        cleaned_html = str(soup)
        md = markdownify.markdownify(cleaned_html, heading_style="ATX", strip=["a"])

        # Remove excessive blank lines
        md = re.sub(r"\n{3,}", "\n\n", md).strip()
        if len(md) > 50:
            return md

    if plain_body:
        return plain_body.strip()

    return "[No readable body found]"


# ─────────────────────────────────────────────
# Agent 1 class
# ─────────────────────────────────────────────

class Agent1Analyzer:
    """
    Stateless agent.  Call `run(input)` for each email.
    The LLM call is isolated so it can be swapped or mocked in tests.
    """

    def __init__(self, llm: ChatOpenAI, rag_store: RAGStore):
        self.llm       = llm
        self.rag_store = rag_store

        self.prompt = ChatPromptTemplate.from_messages([
            ("system", ANALYSIS_SYSTEM),
            ("human",  ANALYSIS_HUMAN),
        ])
        self.chain = self.prompt | self.llm

    # ─────────────────────────────────────────
    # Public API
    # ─────────────────────────────────────────

    def run(self, input: Agent1Input) -> Agent1Output:
        email = input.raw_email

        # Step 1 – Normalize
        normalized_body = normalize_email_body(email.body_html, email.body_text)
        logger.info("[Agent1] Normalized email %s (%d chars)", email.message_id, len(normalized_body))

        # Step 2 – LLM analysis
        analysis = self._analyze(email.sender, email.subject, str(email.date), normalized_body)
        logger.info("[Agent1] Analysis complete: %s / %s / %s", analysis.sender_type, analysis.topic, analysis.urgency)

        # Step 3 – Write to RAG (Agent 1 is the ONLY writer)
        memory_id = self.rag_store.store_email(
            normalized_body = normalized_body,
            message_id      = email.message_id,
            thread_id       = email.thread_id,
            sender          = email.sender,
            subject         = email.subject,
            label           = "",              # label not known yet; updated after Agent 2
            sender_type     = analysis.sender_type.value,
            topic           = analysis.topic.value,
            urgency         = analysis.urgency.value,
            date            = str(email.date),
        )

        # Step 4 – Build output
        metadata = {
            "message_id": email.message_id,
            "thread_id":  email.thread_id,
            "sender":     email.sender,
            "subject":    email.subject,
            "date":       str(email.date),
        }

        return Agent1Output(
            analysis        = analysis,
            memory_id       = memory_id,
            normalized_body = normalized_body,
            metadata        = metadata,
        )

    # ─────────────────────────────────────────
    # Private helpers
    # ─────────────────────────────────────────

    def _analyze(self, sender: str, subject: str, date: str, body: str) -> EmailAnalysis:
        """Call the LLM and parse structured JSON into EmailAnalysis."""
        # Truncate very long emails to stay within token limits
        truncated_body = body[:4000] if len(body) > 4000 else body

        response = self.chain.invoke({
            "sender":  sender,
            "subject": subject,
            "date":    date,
            "body":    truncated_body,
        })

        raw_json = response.content.strip()

        # Strip accidental markdown fences
        raw_json = re.sub(r"^```json\s*", "", raw_json)
        raw_json = re.sub(r"```\s*$",      "", raw_json)

        data = json.loads(raw_json)
        return EmailAnalysis(
            sender_type    = SenderType(data.get("sender_type", "unknown")),
            topic          = TopicType(data.get("topic", "other")),
            urgency        = UrgencyLevel(data.get("urgency", "normal")),
            summary        = data.get("summary", ""),
            key_entities   = data.get("key_entities", []),
            questions_asked= data.get("questions_asked", []),
        )
