"""
core/schemas.py
===============
Pydantic schemas for every agent input/output and shared state.
These are the single source of truth for the entire pipeline.
"""

from __future__ import annotations
from enum import Enum
from typing import Any, Optional
from pydantic import BaseModel, Field
from datetime import datetime


# ─────────────────────────────────────────────
# Enums
# ─────────────────────────────────────────────

class SenderType(str, Enum):
    RECRUITER    = "recruiter"
    HR           = "hr"
    CLIENT       = "client"
    INTERNAL     = "internal"
    UNKNOWN      = "unknown"

class TopicType(str, Enum):
    JOB          = "job"
    INTERVIEW    = "interview"
    INTERNSHIP   = "internship"
    PAYMENT      = "payment"
    PROJECT      = "project"
    MARKETING    = "marketing"
    NEWSLETTER   = "newsletter"
    SPAM         = "spam"
    OTHER        = "other"

class UrgencyLevel(str, Enum):
    LOW    = "low"
    NORMAL = "normal"
    HIGH   = "high"

class EmailLabel(str, Enum):
    JOB              = "JOB"
    HR               = "HR"
    CLIENT           = "CLIENT"
    INVOICE_PRICE    = "INVOICE_PRICE"
    INTERNSHIP       = "INTERNSHIP"
    COMPANY_INTERNAL = "COMPANY_INTERNAL"
    NEWSLETTER       = "NEWSLETTER"
    PROMO            = "PROMO"
    SPAM             = "SPAM"
    UNCERTAIN        = "UNCERTAIN"

class RouteAction(str, Enum):
    ARCHIVE_ONLY      = "ARCHIVE_ONLY"
    NO_DRAFT          = "NO_DRAFT"
    SEND_TO_AGENT_3   = "SEND_TO_AGENT_3"
    HUMAN_REVIEW_ONLY = "HUMAN_REVIEW_ONLY"

class DraftIntent(str, Enum):
    RESPOND       = "respond"
    ASK_MORE_INFO = "ask_more_info"
    DECLINE       = "decline"

class RiskLevel(str, Enum):
    LOW    = "low"
    MEDIUM = "medium"
    HIGH   = "high"

class FinalDecision(str, Enum):
    OK_TO_SEND        = "OK_TO_SEND"
    NEEDS_HUMAN_EDIT  = "NEEDS_HUMAN_EDIT"
    UNSAFE_DO_NOT_SEND = "UNSAFE_DO_NOT_SEND"


# ─────────────────────────────────────────────
# Raw Email (webhook payload)
# ─────────────────────────────────────────────

class RawEmail(BaseModel):
    message_id:  str
    thread_id:   str
    sender:      str
    recipients:  list[str]
    subject:     str
    body_html:   str
    body_text:   Optional[str] = None
    date:        datetime
    gmail_labels: list[str] = Field(default_factory=list)
    attachments:  list[str] = Field(default_factory=list)


# ─────────────────────────────────────────────
# Agent 1 – Deep Inbox Analyzer
# ─────────────────────────────────────────────

class Agent1Input(BaseModel):
    raw_email: RawEmail

class EmailAnalysis(BaseModel):
    sender_type:     SenderType
    topic:           TopicType
    urgency:         UrgencyLevel
    summary:         str          = Field(description="≤80-word plain-English summary")
    key_entities:    list[str]    = Field(default_factory=list, description="Company, role, tech, amounts")
    questions_asked: list[str]    = Field(default_factory=list)

class Agent1Output(BaseModel):
    analysis:        EmailAnalysis
    memory_id:       str            = Field(description="Vector DB record ID")
    normalized_body: str            = Field(description="Clean Markdown text for downstream agents")
    metadata:        dict[str, Any] = Field(default_factory=dict)


# ─────────────────────────────────────────────
# Agent 2 – Label & Routing Master
# ─────────────────────────────────────────────

class Agent2Input(BaseModel):
    raw_email:       RawEmail
    analysis:        EmailAnalysis
    normalized_body: str

class Agent2Output(BaseModel):
    primary_label: EmailLabel
    confidence:    float          = Field(ge=0.0, le=1.0)
    action:        RouteAction
    gmail_label_ids: list[str]   = Field(default_factory=list, description="IDs applied via Gmail API")
    reason:          str          = Field(description="Short justification for label + action")


# ─────────────────────────────────────────────
# Agent 3 – RAG-Powered Draft Writer
# ─────────────────────────────────────────────

class RetrievedContext(BaseModel):
    similar_emails:    list[dict[str, Any]] = Field(default_factory=list)
    relevant_docs:     list[dict[str, Any]] = Field(default_factory=list)
    retrieval_scores:  list[float]          = Field(default_factory=list)

class Agent3Input(BaseModel):
    raw_email:       RawEmail
    analysis:        EmailAnalysis
    normalized_body: str
    primary_label:   EmailLabel

class Agent3Output(BaseModel):
    draft_subject:  str
    draft_body:     str
    intent:         DraftIntent
    risk_level:     RiskLevel
    missing_info:   list[str]       = Field(default_factory=list)
    context_used:   RetrievedContext
    gmail_draft_id: Optional[str]   = None


# ─────────────────────────────────────────────
# Agent 4 – Policy Checker & Sender
# ─────────────────────────────────────────────

class PolicyCheckResult(BaseModel):
    requirements_covered:  list[str] = Field(default_factory=list)
    requirements_missing:  list[str] = Field(default_factory=list)
    policy_violations:     list[str] = Field(default_factory=list)
    red_flags:             list[str] = Field(default_factory=list)

class Agent4Input(BaseModel):
    raw_email:       RawEmail
    analysis:        EmailAnalysis
    primary_label:   EmailLabel
    draft_subject:   str
    draft_body:      str
    intent:          DraftIntent
    risk_level:      RiskLevel
    missing_info:    list[str]

class Agent4Output(BaseModel):
    final_decision: FinalDecision
    reasons:        list[str]
    safe_body:      str            = Field(description="Possibly cleaned/edited draft body")
    safe_subject:   str
    policy_check:   PolicyCheckResult
    sent:           bool = False
    gmail_message_id: Optional[str] = None


# ─────────────────────────────────────────────
# LangGraph Shared State
# ─────────────────────────────────────────────

class PipelineState(BaseModel):
    """Mutable state passed through the LangGraph nodes."""
    raw_email:        RawEmail
    agent1_output:    Optional[Agent1Output]  = None
    agent2_output:    Optional[Agent2Output]  = None
    agent3_output:    Optional[Agent3Output]  = None
    agent4_output:    Optional[Agent4Output]  = None
    human_approved:   Optional[bool]          = None
    human_edits:      Optional[str]           = None
    pipeline_error:   Optional[str]           = None
    created_at:       datetime                = Field(default_factory=datetime.utcnow)

    class Config:
        arbitrary_types_allowed = True
