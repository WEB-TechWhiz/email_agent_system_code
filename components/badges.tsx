import { cn } from "@/lib/utils"
import type { EmailLabel, FinalDecision, PipelineStage, RiskLevel, ThreatLevel } from "@/lib/types"

type Tone = "success" | "warning" | "danger" | "info" | "neutral" | "primary"

const toneClasses: Record<Tone, string> = {
  success: "bg-[color-mix(in_oklch,var(--success)_16%,transparent)] text-[var(--success)] ring-1 ring-inset ring-[color-mix(in_oklch,var(--success)_30%,transparent)]",
  warning: "bg-[color-mix(in_oklch,var(--warning)_16%,transparent)] text-[var(--warning)] ring-1 ring-inset ring-[color-mix(in_oklch,var(--warning)_30%,transparent)]",
  danger: "bg-[color-mix(in_oklch,var(--danger)_16%,transparent)] text-[var(--danger)] ring-1 ring-inset ring-[color-mix(in_oklch,var(--danger)_30%,transparent)]",
  info: "bg-[color-mix(in_oklch,var(--info)_16%,transparent)] text-[var(--info)] ring-1 ring-inset ring-[color-mix(in_oklch,var(--info)_30%,transparent)]",
  primary: "bg-[color-mix(in_oklch,var(--primary)_18%,transparent)] text-[color-mix(in_oklch,var(--primary)_75%,white)] ring-1 ring-inset ring-[color-mix(in_oklch,var(--primary)_35%,transparent)]",
  neutral: "bg-secondary text-muted-foreground ring-1 ring-inset ring-border",
}

export function Badge({
  children,
  tone = "neutral",
  className,
}: {
  children: React.ReactNode
  tone?: Tone
  className?: string
}) {
  return (
    <span
      className={cn(
        "inline-flex items-center gap-1.5 rounded-md px-2 py-0.5 text-xs font-medium whitespace-nowrap",
        toneClasses[tone],
        className,
      )}
    >
      {children}
    </span>
  )
}

const stageMeta: Record<PipelineStage, { label: string; tone: Tone }> = {
  received: { label: "Received", tone: "neutral" },
  agent1_complete: { label: "Analyzed", tone: "info" },
  agent2_complete: { label: "Routed", tone: "info" },
  agent3_complete: { label: "Drafted", tone: "info" },
  human_pending: { label: "Awaiting Review", tone: "warning" },
  human_approved: { label: "Approved", tone: "success" },
  human_rejected: { label: "Rejected", tone: "danger" },
  agent4_complete: { label: "Needs Edit", tone: "warning" },
  sent: { label: "Sent", tone: "success" },
  blocked: { label: "Quarantined", tone: "danger" },
  fallback: { label: "Fallback", tone: "danger" },
  duplicate_skipped: { label: "Duplicate", tone: "neutral" },
  timeout_expired: { label: "Timed Out", tone: "danger" },
}

export function StageBadge({ stage }: { stage: PipelineStage }) {
  const meta = stageMeta[stage]
  return (
    <Badge tone={meta.tone}>
      <span className="size-1.5 rounded-full bg-current" />
      {meta.label}
    </Badge>
  )
}

export function LabelBadge({ label }: { label: EmailLabel }) {
  const tone: Tone =
    label === "SPAM"
      ? "danger"
      : label === "UNCERTAIN"
        ? "warning"
        : label === "PROMO" || label === "NEWSLETTER"
          ? "neutral"
          : "primary"
  return <Badge tone={tone}>{label.replace("_", " ")}</Badge>
}

export function RiskBadge({ risk }: { risk: RiskLevel }) {
  const tone: Tone = risk === "high" ? "danger" : risk === "medium" ? "warning" : "success"
  return <Badge tone={tone}>{risk} risk</Badge>
}

export function ThreatBadge({ level }: { level: ThreatLevel }) {
  const tone: Tone =
    level === "block" || level === "high" ? "danger" : level === "medium" || level === "low" ? "warning" : "success"
  return <Badge tone={tone}>threat: {level}</Badge>
}

export function DecisionBadge({ decision }: { decision: FinalDecision }) {
  const tone: Tone = decision === "OK_TO_SEND" ? "success" : decision === "NEEDS_HUMAN_EDIT" ? "warning" : "danger"
  return <Badge tone={tone}>{decision.replace(/_/g, " ")}</Badge>
}

export function TrustScore({ score }: { score: number }) {
  const tone: Tone = score >= 0.7 ? "success" : score >= 0.4 ? "warning" : "danger"
  const pct = Math.round(score * 100)
  const color = tone === "success" ? "var(--success)" : tone === "warning" ? "var(--warning)" : "var(--danger)"
  return (
    <div className="flex items-center gap-2">
      <div className="h-1.5 w-16 overflow-hidden rounded-full bg-secondary">
        <div className="h-full rounded-full" style={{ width: `${pct}%`, backgroundColor: color }} />
      </div>
      <span className="font-mono text-xs tabular-nums text-muted-foreground">{pct}</span>
    </div>
  )
}
