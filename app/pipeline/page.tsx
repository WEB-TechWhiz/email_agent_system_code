import {
  ShieldX,
  Fingerprint,
  Brain,
  Split,
  PenLine,
  UserCheck,
  ShieldCheck,
  Send,
  AlertOctagon,
  Archive,
} from "lucide-react"
import type { LucideIcon } from "lucide-react"
import { PageHeader, Panel, PanelHeader } from "@/components/panel"
import { PipelineFlow } from "@/components/pipeline-flow"

interface Node {
  icon: LucideIcon
  title: string
  subtitle: string
  tone: "neutral" | "agent" | "guard" | "human" | "terminal" | "danger"
  count: number
  detail: string
}

const nodes: Node[] = [
  { icon: Fingerprint, title: "Idempotency Gate", subtitle: "Redis dedup", tone: "guard", count: 338, detail: "Duplicate messageIds skipped before any processing." },
  { icon: ShieldX, title: "Pre-Pipeline", subtitle: "Threat + Reputation", tone: "guard", count: 335, detail: "Rule-based scanner & trust scoring. BLOCK → quarantine." },
  { icon: Brain, title: "Agent 1 · Analyzer", subtitle: "topic · urgency · summary", tone: "agent", count: 312, detail: "Retries up to 3× then routes to fallback." },
  { icon: Split, title: "Agent 2 · Router", subtitle: "label + route action", tone: "agent", count: 312, detail: "ARCHIVE_ONLY / NO_DRAFT / HUMAN_REVIEW / SEND_TO_AGENT_3." },
  { icon: PenLine, title: "Agent 3 · Drafter", subtitle: "RAG-backed reply", tone: "agent", count: 147, detail: "Generates draft + sets 48h human approval deadline." },
  { icon: UserCheck, title: "Human Checkpoint", subtitle: "sensitive labels", tone: "human", count: 132, detail: "JOB, HR, CLIENT, INVOICE, INTERNSHIP gated for approval." },
  { icon: ShieldCheck, title: "Agent 4 · Policy", subtitle: "final safety check", tone: "agent", count: 124, detail: "OK_TO_SEND / NEEDS_HUMAN_EDIT / UNSAFE_DO_NOT_SEND." },
  { icon: Send, title: "Post-Send", subtitle: "update RAG memory", tone: "terminal", count: 118, detail: "Sent reply written back to vector store for learning." },
]

const terminals: Node[] = [
  { icon: Archive, title: "Post-Label", subtitle: "archived / labelled", tone: "terminal", count: 165, detail: "No draft needed — labelled and closed." },
  { icon: AlertOctagon, title: "Quarantine", subtitle: "unsafe / blocked", tone: "danger", count: 31, detail: "Removed from inbox, tagged AI_QUARANTINE." },
  { icon: ShieldX, title: "Fallback", subtitle: "manual handling", tone: "danger", count: 9, detail: "Retry exhausted or rejected — tagged AI_MANUAL_FALLBACK." },
]

const toneRing: Record<Node["tone"], string> = {
  neutral: "border-border",
  agent: "border-[color-mix(in_oklch,var(--primary)_40%,transparent)]",
  guard: "border-[color-mix(in_oklch,var(--info)_40%,transparent)]",
  human: "border-[color-mix(in_oklch,var(--warning)_40%,transparent)]",
  terminal: "border-[color-mix(in_oklch,var(--success)_40%,transparent)]",
  danger: "border-[color-mix(in_oklch,var(--danger)_40%,transparent)]",
}

const toneIcon: Record<Node["tone"], string> = {
  neutral: "bg-secondary text-muted-foreground",
  agent: "bg-primary/15 text-[color-mix(in_oklch,var(--primary)_80%,white)]",
  guard: "bg-[color-mix(in_oklch,var(--info)_15%,transparent)] text-[var(--info)]",
  human: "bg-[color-mix(in_oklch,var(--warning)_15%,transparent)] text-[var(--warning)]",
  terminal: "bg-[color-mix(in_oklch,var(--success)_15%,transparent)] text-[var(--success)]",
  danger: "bg-[color-mix(in_oklch,var(--danger)_15%,transparent)] text-[var(--danger)]",
}

function NodeCard({ node }: { node: Node }) {
  const Icon = node.icon
  return (
    <div className={`rounded-lg border bg-card p-4 ${toneRing[node.tone]}`}>
      <div className="flex items-start justify-between">
        <div className={`flex size-9 items-center justify-center rounded-md ${toneIcon[node.tone]}`}>
          <Icon className="size-4.5" />
        </div>
        <span className="font-mono text-sm font-semibold tabular-nums text-muted-foreground">{node.count}</span>
      </div>
      <div className="mt-3 text-sm font-semibold">{node.title}</div>
      <div className="text-xs text-muted-foreground">{node.subtitle}</div>
      <p className="mt-2 text-xs leading-relaxed text-muted-foreground">{node.detail}</p>
    </div>
  )
}

export default function PipelinePage() {
  return (
    <div className="mx-auto max-w-7xl">
      <PageHeader
        title="Pipeline"
        description="The LangGraph state machine that every email traverses. Counts reflect the last 12 hours."
      />

      <Panel className="mb-4 p-5">
        <PipelineFlow />
      </Panel>

      <Panel className="mb-4">
        <PanelHeader title="Graph topology" description="Nodes in execution order from ingestion to delivery" />
        <div className="grid gap-3 p-5 sm:grid-cols-2 lg:grid-cols-4">
          {nodes.map((n) => (
            <NodeCard key={n.title} node={n} />
          ))}
        </div>
      </Panel>

      <Panel>
        <PanelHeader title="Terminal states" description="Where emails exit the pipeline" />
        <div className="grid gap-3 p-5 sm:grid-cols-3">
          {terminals.map((n) => (
            <NodeCard key={n.title} node={n} />
          ))}
        </div>
      </Panel>
    </div>
  )
}
