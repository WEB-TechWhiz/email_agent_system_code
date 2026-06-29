"use client"

import { useMemo, useState } from "react"
import { Search, X } from "lucide-react"
import type { EmailRecord, PipelineStage } from "@/lib/types"
import { LabelBadge, StageBadge } from "@/components/badges"
import { AuditTimeline } from "@/components/audit-timeline"
import { cn, relativeTime, formatCost } from "@/lib/utils"

const filters: { id: "all" | PipelineStage; label: string }[] = [
  { id: "all", label: "All" },
  { id: "sent", label: "Sent" },
  { id: "human_pending", label: "Pending" },
  { id: "blocked", label: "Quarantined" },
  { id: "fallback", label: "Fallback" },
  { id: "agent4_complete", label: "Needs edit" },
]

export function InboxView({ data }: { data: EmailRecord[] }) {
  const [filter, setFilter] = useState<(typeof filters)[number]["id"]>("all")
  const [query, setQuery] = useState("")
  const [openId, setOpenId] = useState<string | null>(null)

  const rows = useMemo(() => {
    return data.filter((e) => {
      const matchFilter = filter === "all" || e.current_stage === filter
      const q = query.trim().toLowerCase()
      const matchQuery =
        !q ||
        e.sender_name.toLowerCase().includes(q) ||
        e.sender.toLowerCase().includes(q) ||
        e.subject.toLowerCase().includes(q)
      return matchFilter && matchQuery
    })
  }, [data, filter, query])

  return (
    <div className="rounded-xl border border-border bg-card">
      <div className="flex flex-wrap items-center gap-3 border-b border-border p-4">
        <div className="flex flex-wrap gap-1">
          {filters.map((f) => (
            <button
              key={f.id}
              type="button"
              onClick={() => setFilter(f.id)}
              className={cn(
                "rounded-md px-3 py-1.5 text-xs font-medium transition-colors",
                filter === f.id ? "bg-secondary text-foreground" : "text-muted-foreground hover:bg-secondary/50",
              )}
            >
              {f.label}
            </button>
          ))}
        </div>
        <div className="ml-auto flex items-center gap-2 rounded-md border border-input bg-background px-3 py-1.5">
          <Search className="size-3.5 text-muted-foreground" />
          <input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Filter by sender or subject"
            className="w-44 bg-transparent text-sm outline-none placeholder:text-muted-foreground"
          />
          {query ? (
            <button type="button" onClick={() => setQuery("")} aria-label="Clear">
              <X className="size-3.5 text-muted-foreground hover:text-foreground" />
            </button>
          ) : null}
        </div>
      </div>

      <div className="overflow-x-auto">
        <table className="w-full text-sm">
          <thead>
            <tr className="border-b border-border text-left text-xs text-muted-foreground">
              <th className="px-5 py-2.5 font-medium">Sender</th>
              <th className="px-5 py-2.5 font-medium">Subject</th>
              <th className="px-5 py-2.5 font-medium">Label</th>
              <th className="px-5 py-2.5 font-medium">Stage</th>
              <th className="px-5 py-2.5 text-right font-medium">Cost</th>
              <th className="px-5 py-2.5 text-right font-medium">Time</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((e) => (
              <FragmentRow key={e.message_id} e={e} open={openId === e.message_id} onToggle={() => setOpenId(openId === e.message_id ? null : e.message_id)} />
            ))}
            {rows.length === 0 ? (
              <tr>
                <td colSpan={6} className="px-5 py-12 text-center text-sm text-muted-foreground">
                  No emails match these filters.
                </td>
              </tr>
            ) : null}
          </tbody>
        </table>
      </div>
    </div>
  )
}

function FragmentRow({ e, open, onToggle }: { e: EmailRecord; open: boolean; onToggle: () => void }) {
  return (
    <>
      <tr
        onClick={onToggle}
        className={cn("cursor-pointer border-b border-border transition-colors hover:bg-secondary/40", open && "bg-secondary/40")}
      >
        <td className="px-5 py-3">
          <div className="font-medium">{e.sender_name}</div>
          <div className="font-mono text-xs text-muted-foreground">{e.sender_domain}</div>
        </td>
        <td className="max-w-xs px-5 py-3">
          <div className="truncate">{e.subject}</div>
          <div className="truncate text-xs text-muted-foreground">{e.preview}</div>
        </td>
        <td className="px-5 py-3"><LabelBadge label={e.primary_label} /></td>
        <td className="px-5 py-3"><StageBadge stage={e.current_stage} /></td>
        <td className="whitespace-nowrap px-5 py-3 text-right font-mono text-xs text-muted-foreground">{formatCost(e.total_cost_usd)}</td>
        <td className="whitespace-nowrap px-5 py-3 text-right font-mono text-xs text-muted-foreground">{relativeTime(e.date)}</td>
      </tr>
      {open ? (
        <tr className="border-b border-border bg-background/40">
          <td colSpan={6} className="px-5 py-5">
            <div className="grid gap-5 lg:grid-cols-[1fr_360px]">
              <div className="space-y-3">
                <div>
                  <div className="text-xs font-medium text-muted-foreground">Summary</div>
                  <p className="mt-1 text-sm text-muted-foreground">{e.summary}</p>
                </div>
                {e.draft_body ? (
                  <div className="rounded-lg border border-border p-4">
                    <div className="mb-1 text-xs font-medium text-muted-foreground">Generated draft</div>
                    <div className="text-sm font-medium">{e.draft_subject}</div>
                    <p className="mt-1 whitespace-pre-wrap text-sm leading-relaxed text-muted-foreground">{e.draft_body}</p>
                  </div>
                ) : (
                  <p className="text-sm text-muted-foreground">No draft generated for this email ({e.action.replace(/_/g, " ").toLowerCase()}).</p>
                )}
              </div>
              <div className="rounded-lg border border-border p-4">
                <div className="mb-2 text-xs font-medium text-muted-foreground">Audit trail</div>
                <AuditTimeline events={e.audit_log} />
              </div>
            </div>
          </td>
        </tr>
      ) : null}
    </>
  )
}
