// Types mirror email_agent_system/email_agent_v2/core/schemas.py

export type SenderType = "recruiter" | "hr" | "client" | "internal" | "unknown"

export type TopicType =
  | "job"
  | "interview"
  | "internship"
  | "payment"
  | "project"
  | "marketing"
  | "newsletter"
  | "spam"
  | "other"

export type UrgencyLevel = "low" | "normal" | "high"

export type EmailLabel =
  | "JOB"
  | "HR"
  | "CLIENT"
  | "INVOICE_PRICE"
  | "INTERNSHIP"
  | "COMPANY_INTERNAL"
  | "NEWSLETTER"
  | "PROMO"
  | "SPAM"
  | "UNCERTAIN"

export type RouteAction = "ARCHIVE_ONLY" | "NO_DRAFT" | "SEND_TO_AGENT_3" | "HUMAN_REVIEW_ONLY"

export type DraftIntent = "respond" | "ask_more_info" | "decline"

export type RiskLevel = "low" | "medium" | "high"

export type FinalDecision = "OK_TO_SEND" | "NEEDS_HUMAN_EDIT" | "UNSAFE_DO_NOT_SEND"

export type ThreatLevel = "none" | "low" | "medium" | "high" | "block"

export type PipelineStage =
  | "received"
  | "agent1_complete"
  | "agent2_complete"
  | "agent3_complete"
  | "human_pending"
  | "human_approved"
  | "human_rejected"
  | "agent4_complete"
  | "sent"
  | "blocked"
  | "fallback"
  | "duplicate_skipped"
  | "timeout_expired"

export interface AuditEvent {
  event_id: string
  stage: PipelineStage
  message_id: string
  agent: string
  decision: string
  timestamp: string
  error?: string | null
  duration_ms?: number | null
}

export interface SenderReputation {
  sender: string
  domain: string
  known: boolean
  interaction_count: number
  last_seen?: string | null
  trust_score: number
  flagged: boolean
  is_internal_domain: boolean
}

export interface ThreatSignal {
  level: ThreatLevel
  triggered_rules: string[]
  scam_keywords: string[]
  suspicious_links: string[]
  auth_failures: string[]
  dkim_pass: boolean
  spf_pass: boolean
}

export interface EmailRecord {
  message_id: string
  thread_id: string
  sender: string
  sender_name: string
  sender_domain: string
  subject: string
  preview: string
  date: string

  // Agent 1
  sender_type: SenderType
  topic: TopicType
  urgency: UrgencyLevel
  summary: string

  // Agent 2
  primary_label: EmailLabel
  confidence: number
  action: RouteAction

  // Agent 3
  intent?: DraftIntent
  risk_level?: RiskLevel
  draft_subject?: string
  draft_body?: string
  missing_info?: string[]

  // Agent 4
  final_decision?: FinalDecision

  // Pipeline
  current_stage: PipelineStage
  reputation: SenderReputation
  threat: ThreatSignal
  total_tokens: number
  total_cost_usd: number
  audit_log: AuditEvent[]
  human_timeout_at?: string | null
}

export interface SystemHealth {
  status: "healthy" | "degraded"
  pipeline: "ok" | "not_initialized"
  gmail: "ok" | "error" | "not_initialized"
  redis: "ok" | "error" | "not_configured"
  postgres: "ok" | "not_configured"
  scheduler: "running" | "stopped" | "not_started"
}
