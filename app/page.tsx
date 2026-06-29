import Link from "next/link"
import { Banknote, CheckCircle2, Clock, Cpu, Mail, ShieldAlert, ArrowRight } from "lucide-react"
import { PageHeader, Panel, PanelHeader } from "@/components/panel"
import { StatCard } from "@/components/stat-card"
import { CostChart, LabelChart, ThroughputChart } from "@/components/charts"
import { PipelineFlow } from "@/components/pipeline-flow"
import { StageBadge, LabelBadge } from "@/components/badges"
import { emails, systemHealth } from "@/lib/mock-data"
import { relativeTime } from "@/lib/utils"

const recent = [...emails].slice(0, 6)
const pending = emails.filter((e) => e.current_stage === "human_pending")

const healthItems = [
  { key: "pipeline", label: "Pipeline", value: systemHealth.pipeline },
  { key: "gmail", label: "Gmail API", value: systemHealth.gmail },
  { key: "redis", label: "Redis", value: systemHealth.redis },
  { key: "postgres", label: "Postgres", value: systemHealth.postgres },
  { key: "scheduler", label: "Watch Renewal", value: systemHealth.scheduler },
]

function healthColor(v: string) {
  if (v === "ok" || v === "running") return "var(--success)"
  if (v.includes("not_configured") || v === "not_started") return "var(--warning)"
  return "var(--danger)"
}

export default function OverviewPage() {
  return (
    <div className="mx-auto max-w-7xl">
      <PageHeader
        title="Overview"
        description="Real-time view of the multi-agent email pipeline — ingestion, classification, drafting, policy review, and delivery."
      />

      <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
        <StatCard label="Emails processed" value="312" icon={Mail} delta={{ value: "12.4%", positive: true }} hint="vs prev. 12h" />
        <StatCard label="Awaiting review" value={String(pending.length)} icon={Clock} hint="human-in-the-loop" />
        <StatCard label="Auto-quarantined" value="23" icon={ShieldAlert} delta={{ value: "4 today", positive: false }} hint="threat = block" />
        <StatCard label="Spend (12h)" value="$8.75" icon={Banknote} delta={{ value: "8.1%", positive: false }} hint="1.95M tokens" />
      </div>

      <Panel className="mt-4 p-5">
        <div className="mb-4 flex items-center justify-between">
          <div>
            <h2 className="text-sm font-semibold">Agent pipeline</h2>
            <p className="mt-0.5 text-xs text-muted-foreground">LangGraph topology · sensitive labels gated by human checkpoint</p>
          </div>
          <Link href="/pipeline" className="flex items-center gap-1 text-xs text-[color-mix(in_oklch,var(--primary)_80%,white)] hover:underline">
            View pipeline <ArrowRight className="size-3" />
          </Link>
        </div>
        <PipelineFlow />
      </Panel>

      <div className="mt-4 grid gap-4 lg:grid-cols-3">
        <Panel className="lg:col-span-2">
          <PanelHeader title="Throughput" description="Emails processed and drafts generated · last 12 hours" />
          <div className="p-4">
            <ThroughputChart />
          </div>
        </Panel>

        <Panel>
          <PanelHeader title="System health" />
          <div className="space-y-1 p-4">
            {healthItems.map((item) => (
              <div key={item.key} className="flex items-center justify-between rounded-md px-2 py-2 text-sm hover:bg-secondary/50">
                <span className="text-muted-foreground">{item.label}</span>
                <span className="flex items-center gap-2 font-mono text-xs">
                  <span className="size-2 rounded-full" style={{ backgroundColor: healthColor(item.value) }} />
                  {item.value.replace(/_/g, " ")}
                </span>
              </div>
            ))}
          </div>
        </Panel>
      </div>

      <div className="mt-4 grid gap-4 lg:grid-cols-3">
        <Panel>
          <PanelHeader title="Token spend" description="Estimated cost · last 12 hours" />
          <div className="p-4">
            <CostChart />
          </div>
        </Panel>
        <Panel>
          <PanelHeader title="Label distribution" description="Classifications by Agent 2" />
          <div className="p-4">
            <LabelChart />
          </div>
        </Panel>

        <Panel>
          <PanelHeader
            title="Pending review"
            action={
              <Link href="/review" className="text-xs text-[color-mix(in_oklch,var(--primary)_80%,white)] hover:underline">
                Open queue
              </Link>
            }
          />
          <div className="divide-y divide-border">
            {pending.slice(0, 4).map((e) => (
              <Link key={e.message_id} href="/review" className="block px-5 py-3 transition-colors hover:bg-secondary/40">
                <div className="flex items-center justify-between gap-2">
                  <span className="truncate text-sm font-medium">{e.sender_name}</span>
                  <LabelBadge label={e.primary_label} />
                </div>
                <p className="mt-1 truncate text-xs text-muted-foreground">{e.subject}</p>
              </Link>
            ))}
            {pending.length === 0 ? (
              <div className="flex items-center gap-2 px-5 py-6 text-sm text-muted-foreground">
                <CheckCircle2 className="size-4 text-[var(--success)]" /> Nothing awaiting review
              </div>
            ) : null}
          </div>
        </Panel>
      </div>

      <Panel className="mt-4">
        <PanelHeader
          title="Recent activity"
          description="Latest emails through the pipeline"
          action={
            <Link href="/inbox" className="text-xs text-[color-mix(in_oklch,var(--primary)_80%,white)] hover:underline">
              View all
            </Link>
          }
        />
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="border-b border-border text-left text-xs text-muted-foreground">
                <th className="px-5 py-2.5 font-medium">Sender</th>
                <th className="px-5 py-2.5 font-medium">Subject</th>
                <th className="px-5 py-2.5 font-medium">Label</th>
                <th className="px-5 py-2.5 font-medium">Stage</th>
                <th className="px-5 py-2.5 text-right font-medium">Received</th>
              </tr>
            </thead>
            <tbody>
              {recent.map((e) => (
                <tr key={e.message_id} className="border-b border-border last:border-0 transition-colors hover:bg-secondary/40">
                  <td className="px-5 py-3">
                    <div className="font-medium">{e.sender_name}</div>
                    <div className="font-mono text-xs text-muted-foreground">{e.sender_domain}</div>
                  </td>
                  <td className="max-w-xs px-5 py-3">
                    <div className="truncate">{e.subject}</div>
                  </td>
                  <td className="px-5 py-3">
                    <LabelBadge label={e.primary_label} />
                  </td>
                  <td className="px-5 py-3">
                    <StageBadge stage={e.current_stage} />
                  </td>
                  <td className="whitespace-nowrap px-5 py-3 text-right font-mono text-xs text-muted-foreground">
                    {relativeTime(e.date)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </Panel>

      <p className="mt-6 flex items-center gap-1.5 text-xs text-muted-foreground">
        <Cpu className="size-3.5" />
        Connected to FastAPI backend via{" "}
        <code className="rounded bg-secondary px-1 py-0.5 font-mono">NEXT_PUBLIC_API_URL</code>. Showing sample data.
      </p>
    </div>
  )
}
