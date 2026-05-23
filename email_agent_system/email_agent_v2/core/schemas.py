"""
core/schemas.py  ·  v2 (hardened)
==================================
Every Pydantic model used across the pipeline.

What's new vs v1
----------------
• IdempotencyRecord   – dedup guard (prevents double-processing same messageId)
• AuditEvent          – append-only audit trail entry written at every stage
• RetryContext        – retry counter + backoff metadata per pipeline run
• SenderReputation    – trust score derived from past interactions
• ThreatSignal        – structured scam/phishing detection output
• PipelineState       – expanded with audit_log, retry_ctx, idempotency_key, timeout fields
• Agent outputs gain  – processing_ms, token_usage, model_version fields
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, Optional
from pydantic import BaseModel, Field, ConfigDict, field_validator
import uuid


# ──────────────────────────────────────────────────────────
# Enums
# ──────────────────────────────────────────────────────────

class SenderType(str, Enum):
    RECRUITER = "recruiter"
    HR        = "hr"
    CLIENT    = "client"
    INTERNAL  = "internal"
    UNKNOWN   = "unknown"

class TopicType(str, Enum):
    JOB        = "job"
    INTERVIEW  = "interview"
    INTERNSHIP = "internship"
    PAYMENT    = "payment"
    PROJECT    = "project"
    MARKETING  = "marketing"
    NEWSLETTER = "newsletter"
    SPAM       = "spam"
    OTHER      = "other"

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
    OK_TO_SEND         = "OK_TO_SEND"
    NEEDS_HUMAN_EDIT   = "NEEDS_HUMAN_EDIT"
    UNSAFE_DO_NOT_SEND = "UNSAFE_DO_NOT_SEND"

class ThreatLevel(str, Enum):
    NONE   = "none"
    LOW    = "low"
    MEDIUM = "medium"
    HIGH   = "high"
    BLOCK  = "block"     # immediate block, no LLM needed

class PipelineStage(str, Enum):
    RECEIVED           = "received"
    AGENT1_COMPLETE    = "agent1_complete"
    AGENT2_COMPLETE    = "agent2_complete"
    AGENT3_COMPLETE    = "agent3_complete"
    HUMAN_PENDING      = "human_pending"
    HUMAN_APPROVED     = "human_approved"
    HUMAN_REJECTED     = "human_rejected"
    AGENT4_COMPLETE    = "agent4_complete"
    SENT               = "sent"
    BLOCKED            = "blocked"
    FALLBACK           = "fallback"
    DUPLICATE_SKIPPED  = "duplicate_skipped"
    TIMEOUT_EXPIRED    = "timeout_expired"


# ──────────────────────────────────────────────────────────
# Core Email
# ──────────────────────────────────────────────────────────

class RawEmail(BaseModel):
    message_id:   str
    thread_id:    str
    sender:       str
    recipients:   list[str]
    subject:      str
    body_html:    str
    date:         datetime
    sender_domain: str = ""           # extracted from sender for reputation checks
    body_text:    Optional[str] = None
    gmail_labels: list[str] = Field(default_factory=list)
    attachments:  list[str] = Field(default_factory=list)
    reply_to:     Optional[str] = None
    in_reply_to:  Optional[str] = None   # for thread detection
    dkim_pass:    bool = False            # DKIM authentication result
    spf_pass:     bool = False            # SPF authentication result

    @field_validator("sender_domain", mode="before")
    @classmethod
    def extract_domain(cls, v, info):
        if not v and "sender" in info.data:
            sender = info.data["sender"]
            if "@" in sender:
                return sender.split("@")[-1].strip(">").lower()
        return v


# ──────────────────────────────────────────────────────────
# Idempotency & Dedup
# ──────────────────────────────────────────────────────────

class IdempotencyRecord(BaseModel):
    """Stored in Redis/DB to prevent double-processing the same messageId."""
    message_id:  str
    pipeline_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    started_at:  datetime = Field(default_factory=datetime.utcnow)
    completed:   bool = False
    final_stage: Optional[PipelineStage] = None


# ──────────────────────────────────────────────────────────
# Audit Trail
# ──────────────────────────────────────────────────────────

class AuditEvent(BaseModel):
    """Immutable audit event appended at every stage transition."""
    stage:       PipelineStage
    message_id:  str
    agent:       str                          # "agent1" | "agent2" | etc.
    decision:    str                          # human-readable decision made
    event_id:    str = Field(default_factory=lambda: str(uuid.uuid4()))
    timestamp:   datetime = Field(default_factory=datetime.utcnow)
    data:        dict[str, Any] = Field(default_factory=dict)
    error:       Optional[str] = None
    duration_ms: Optional[int] = None


# ──────────────────────────────────────────────────────────
# Retry Context
# ──────────────────────────────────────────────────────────

class RetryContext(BaseModel):
    attempt:          int = 0
    max_attempts:     int = 3
    last_error:       Optional[str] = None
    failed_at_stage:  Optional[str] = None
    next_retry_at:    Optional[datetime] = None

    @property
    def exhausted(self) -> bool:
        return self.attempt >= self.max_attempts


# ──────────────────────────────────────────────────────────
# Sender Reputation
# ──────────────────────────────────────────────────────────

class SenderReputation(BaseModel):
    """Derived from past interactions stored in the DB."""
    sender:           str
    domain:           str
    known:            bool = False
    interaction_count: int = 0
    last_seen:        Optional[datetime] = None
    avg_response_days: Optional[float] = None
    trust_score:      float = 0.5       # 0.0 (untrusted) → 1.0 (fully trusted)
    flagged:          bool = False      # manually flagged by user
    is_internal_domain: bool = False


# ──────────────────────────────────────────────────────────
# Threat Detection
# ──────────────────────────────────────────────────────────

class ThreatSignal(BaseModel):
    """Output of the pre-LLM rule-based threat scanner."""
    level:          ThreatLevel = ThreatLevel.NONE
    triggered_rules: list[str] = Field(default_factory=list)
    scam_keywords:  list[str] = Field(default_factory=list)
    suspicious_links: list[str] = Field(default_factory=list)
    auth_failures:  list[str] = Field(default_factory=list)   # DKIM/SPF fails
    dkim_pass:      bool = True
    spf_pass:       bool = True


# ──────────────────────────────────────────────────────────
# LLM Usage Tracking
# ──────────────────────────────────────────────────────────

class TokenUsage(BaseModel):
    prompt_tokens:     int = 0
    completion_tokens: int = 0
    total_tokens:      int = 0
    model:             str = ""
    cost_usd:          float = 0.0   # estimated


# ──────────────────────────────────────────────────────────
# Agent 1
# ──────────────────────────────────────────────────────────

class EmailAnalysis(BaseModel):
    sender_type:     SenderType
    topic:           TopicType
    urgency:         UrgencyLevel
    summary:         str
    key_entities:    list[str] = Field(default_factory=list)
    questions_asked: list[str] = Field(default_factory=list)
    language:        str = "en"                    # detected language
    word_count:      int = 0
    has_attachments: bool = False

class Agent1Input(BaseModel):
    raw_email:    RawEmail
    reputation:   Optional[SenderReputation] = None
    threat:       Optional[ThreatSignal] = None

class Agent1Output(BaseModel):
    analysis:        EmailAnalysis
    memory_id:       str
    normalized_body: str
    metadata:        dict[str, Any] = Field(default_factory=dict)
    token_usage:     TokenUsage = Field(default_factory=TokenUsage)
    processing_ms:   int = 0


# ──────────────────────────────────────────────────────────
# Agent 2
# ──────────────────────────────────────────────────────────

class Agent2Input(BaseModel):
    raw_email:       RawEmail
    analysis:        EmailAnalysis
    normalized_body: str
    reputation:      Optional[SenderReputation] = None
    threat:          Optional[ThreatSignal] = None

class Agent2Output(BaseModel):
    primary_label:   EmailLabel
    confidence:      float = Field(ge=0.0, le=1.0)
    action:          RouteAction
    reason:          str
    secondary_labels: list[EmailLabel] = Field(default_factory=list)
    gmail_label_ids: list[str] = Field(default_factory=list)
    token_usage:     TokenUsage = Field(default_factory=TokenUsage)
    processing_ms:   int = 0


# ──────────────────────────────────────────────────────────
# Agent 3
# ──────────────────────────────────────────────────────────

class RetrievedContext(BaseModel):
    similar_emails:   list[dict[str, Any]] = Field(default_factory=list)
    relevant_docs:    list[dict[str, Any]] = Field(default_factory=list)
    retrieval_scores: list[float]          = Field(default_factory=list)
    context_tokens:   int = 0

class Agent3Input(BaseModel):
    raw_email:       RawEmail
    analysis:        EmailAnalysis
    normalized_body: str
    primary_label:   EmailLabel
    reputation:      Optional[SenderReputation] = None

class Agent3Output(BaseModel):
    draft_subject:  str
    draft_body:     str
    intent:         DraftIntent
    risk_level:     RiskLevel
    context_used:   RetrievedContext
    missing_info:   list[str] = Field(default_factory=list)
    gmail_draft_id: Optional[str] = None
    draft_version:  int = 1
    token_usage:    TokenUsage = Field(default_factory=TokenUsage)
    processing_ms:  int = 0


# ──────────────────────────────────────────────────────────
# Agent 4
# ──────────────────────────────────────────────────────────

class PolicyCheckResult(BaseModel):
    requirements_covered: list[str] = Field(default_factory=list)
    requirements_missing: list[str] = Field(default_factory=list)
    policy_violations:    list[str] = Field(default_factory=list)
    red_flags:            list[str] = Field(default_factory=list)
    hallucination_risks:  list[str] = Field(default_factory=list)
    commitment_risks:     list[str] = Field(default_factory=list)

class Agent4Input(BaseModel):
    raw_email:       RawEmail
    analysis:        EmailAnalysis
    primary_label:   EmailLabel
    draft_subject:   str
    draft_body:      str
    intent:          DraftIntent
    risk_level:      RiskLevel
    missing_info:    list[str]
    reputation:      Optional[SenderReputation] = None
    human_approved:  bool = False
    human_edited:    bool = False

class Agent4Output(BaseModel):
    final_decision:   FinalDecision
    reasons:          list[str]
    safe_body:        str
    safe_subject:     str
    policy_check:     PolicyCheckResult
    sent:             bool = False
    gmail_message_id: Optional[str] = None
    token_usage:      TokenUsage = Field(default_factory=TokenUsage)
    processing_ms:    int = 0


# ──────────────────────────────────────────────────────────
# Pipeline State  (LangGraph shared state)
# ──────────────────────────────────────────────────────────

class PipelineState(BaseModel):
    """Mutable state object passed through every LangGraph node."""

    # Identity
    raw_email:        RawEmail
    pipeline_id:      str = Field(default_factory=lambda: str(uuid.uuid4()))

    # Pre-pipeline enrichments
    reputation:       Optional[SenderReputation]  = None
    threat:           Optional[ThreatSignal]       = None

    # Agent outputs (populated as pipeline runs)
    agent1_output:    Optional[Agent1Output]  = None
    agent2_output:    Optional[Agent2Output]  = None
    agent3_output:    Optional[Agent3Output]  = None
    agent4_output:    Optional[Agent4Output]  = None

    # Human-in-the-loop
    human_approved:   Optional[bool]          = None
    human_edits:      Optional[str]           = None
    human_edit_subject: Optional[str]         = None
    human_reviewed_at: Optional[datetime]     = None
    human_timeout_at:  Optional[datetime]     = None  # deadline for human reply

    # Retry
    retry_ctx:        RetryContext            = Field(default_factory=RetryContext)

    # Error tracking
    pipeline_error:   Optional[str]           = None
    error_stage:      Optional[str]           = None

    # Audit trail (append-only list)
    audit_log:        list[AuditEvent]        = Field(default_factory=list)

    # Timestamps
    created_at:       datetime                = Field(default_factory=datetime.utcnow)
    completed_at:     Optional[datetime]      = None
    current_stage:    PipelineStage           = PipelineStage.RECEIVED

    # Token + cost tracking
    total_tokens:     int = 0
    total_cost_usd:   float = 0.0

    model_config = ConfigDict(arbitrary_types_allowed=True)

    def append_audit(self, stage: PipelineStage, agent: str, decision: str,
                     data: dict | None = None, error: str | None = None,
                     duration_ms: int | None = None) -> None:
        self.audit_log.append(AuditEvent(
            stage=stage, message_id=self.raw_email.message_id,
            agent=agent, decision=decision,
            data=data or {}, error=error, duration_ms=duration_ms,
        ))
        self.current_stage = stage

    def accumulate_tokens(self, usage: TokenUsage) -> None:
        self.total_tokens   += usage.total_tokens
        self.total_cost_usd += usage.cost_usd
