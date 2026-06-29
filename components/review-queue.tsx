"use client"

import { useState } from "react"
import { AlertTriangle, Check, Clock, Pencil, Send, X, Sparkles, Info } from "lucide-react"
import type { EmailRecord } from "@/lib/types"
import { LabelBadge, RiskBadge, StageBadge, ThreatBadge, TrustScore } from "@/components/badges"
import { AuditTimeline } from "@/components/audit-timeline"
import { cn, relativeTime, untilTime, formatCost } from "@/lib/utils"

type Resolution = "approved" | "rejected"

export function ReviewQueue({ initial }: { initial: EmailRecord[] }) {
  const [resolved, setResolved] = useState<Record<string, Resolution>>({})
  const queue = initial.filter((e) => !resolved[e.message_id])
  const [selectedId, setSelectedId] = useState<string | null>(initial[0]?.message_id ?? null)
  const selected = initial.find((e) => e.message_id === selectedId) ?? null

  const [editing, setEditing] = useState(false)
  const [draftBody, setDraftBody] = useState("")
  const [draftSubject, setDraftSubject] = useState("")

  function select(e: EmailRecord) {
    setSelectedId(e.message_id)
    setEditing(false)
    setDraftBody(e.draft_body ?? "")
    setDraftSubject(e.draft_subject ?? "")
  }

  function resolve(id: string, res: Resolution) {
    setResolved((r) => ({ ...r, [id]: res }))
    const next = queue.find((e) => e.message_id !== id)
    if (next) select(next)
  }

  const activeBody = editing ? draftBody : selected?.draft_body ?? ""
  const activeSubject = editing ? draftSubject : selected?.draft_subject ?? ""
  const isResolved = selected ? Boolean(resolved[selected.message_id]) : false

  return (
    <div className="grid gap-4 lg:grid-cols-[340px_1fr]">
      {/* Queue list */}
      <div className="rounded-xl border border-border bg-card">
        <div className="flex items-center justify-between border-b border-border px-4 py-3">
          <h2 className="text-sm font-semibold">Queue</h2>
          <span className="rounded-full bg-secondary px-2 py-0.5 font-mono text-xs text-muted-foreground">
            {queue.length}
          </span>
        </div>
        <div className="max-h-[640px] divide-y divide-border overflow-y-auto">
          {queue.map((e) => (
            <button
              key={e.message_id}
              type="button"
              onClick={() => select(e)}
              className={cn(
                "flex w-full flex-col gap-1.5 px-4 py-3 text-left transition-colors",
                selectedId === e.message_id ? "bg-secondary" : "hover:bg-secondary/50",
              )}
            >
              <div className="flex items-center justify-between gap-2">
                <span className="truncate text-sm font-medium">{e.sender_name}</span>
                <LabelBadge label={e.primary_label} />
              </div>
              <span className="truncate text-xs text-muted-foreground">{e.subject}</span>
              <div className="flex items-center gap-2 text-[11px] text-muted-foreground">
                <Clock className="size-3" />
                {e.human_timeout_at ? untilTime(e.human_timeout_at) : relativeTime(e.date)}
                {e.risk_level ? (
                  <span className="ml-auto">
                    <RiskBadge risk={e.risk_level} />
                  </span>
                ) : null}
              </div>
            </button>
          ))}
          {queue.length === 0 ? (
            <div className="flex flex-col items-center gap-2 px-4 py-12 text-center text-sm text-muted-foreground">
              <Check className="size-6 text-[var(--success)]" />
              Queue cleared. All drafts reviewed.
            </div>
          ) : null}
        </div>
      </div>

      {/* Detail */}
      {selected ? (
        <div className="rounded-xl border border-border bg-card">
          <div className="flex flex-wrap items-start justify-between gap-3 border-b border-border px-5 py-4">
            <div className="min-w-0">
              <div className="flex items-center gap-2">
                <h2 className="truncate text-base font-semibold">{selected.subject}</h2>
              </div>
              <div className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-muted-foreground">
                <span className="font-medium text-foreground">{selected.sender_name}</span>
                <span className="font-mono">{selected.sender}</span>
                <span>·</span>
                <span>{relativeTime(selected.date)}</span>
              </div>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <LabelBadge label={selected.primary_label} />
              <StageBadge stage={selected.current_stage} />
            </div>
          </div>

          {/* Analysis row */}
          <div className="grid grid-cols-2 gap-px border-b border-border bg-border sm:grid-cols-4">
            {[
              { k: "Topic", v: selected.topic },
              { k: "Urgency", v: selected.urgency },
              { k: "Confidence", v: `${Math.round(selected.confidence * 100)}%` },
              { k: "Tokens", v: selected.total_tokens.toLocaleString() },
            ].map((m) => (
              <div key={m.k} className="bg-card px-5 py-3">
                <div className="text-[11px] uppercase tracking-wide text-muted-foreground">{m.k}</div>
                <div className="mt-0.5 text-sm font-medium capitalize">{m.v}</div>
              </div>
            ))}
          </div>

          <div className="grid gap-5 p-5 lg:grid-cols-[1fr_280px]">
            <div className="space-y-4">
              {/* AI summary */}
              <div className="rounded-lg border border-border bg-secondary/30 p-4">
                <div className="mb-1.5 flex items-center gap-1.5 text-xs font-medium text-[color-mix(in_oklch,var(--info)_80%,white)]">
                  <Sparkles className="size-3.5" /> Agent 1 summary
                </div>
                <p className="text-sm leading-relaxed text-muted-foreground">{selected.summary}</p>
              </div>

              {/* Missing info / risk */}
              {selected.missing_info && selected.missing_info.length > 0 ? (
                <div className="rounded-lg border border-[color-mix(in_oklch,var(--warning)_35%,transparent)] bg-[color-mix(in_oklch,var(--warning)_10%,transparent)] p-4">
                  <div className="mb-1.5 flex items-center gap-1.5 text-xs font-medium text-[var(--warning)]">
                    <AlertTriangle className="size-3.5" /> Flagged before sending
                  </div>
                  <ul className="space-y-1 text-sm text-muted-foreground">
                    {selected.missing_info.map((m) => (
                      <li key={m} className="flex gap-2">
                        <span className="text-[var(--warning)]">•</span>
                        {m}
                      </li>
                    ))}
                  </ul>
                </div>
              ) : null}

              {/* Draft editor */}
              <div className="rounded-lg border border-border">
                <div className="flex items-center justify-between border-b border-border px-4 py-2.5">
                  <span className="text-xs font-medium">Drafted reply (Agent 3)</span>
                  <button
                    type="button"
                    onClick={() => {
                      if (!editing) {
                        setDraftBody(selected.draft_body ?? "")
                        setDraftSubject(selected.draft_subject ?? "")
                      }
                      setEditing((v) => !v)
                    }}
                    disabled={isResolved}
                    className="flex items-center gap-1.5 rounded-md px-2 py-1 text-xs text-muted-foreground transition-colors hover:text-foreground disabled:opacity-40"
                  >
                    <Pencil className="size-3" />
                    {editing ? "Done editing" : "Edit"}
                  </button>
                </div>
                <div className="space-y-3 p-4">
                  <div>
                    <label className="mb-1 block text-[11px] uppercase tracking-wide text-muted-foreground">Subject</label>
                    {editing ? (
                      <input
                        value={activeSubject}
                        onChange={(e) => setDraftSubject(e.target.value)}
                        className="w-full rounded-md border border-input bg-background px-3 py-2 text-sm outline-none focus:ring-2 focus:ring-ring"
                      />
                    ) : (
                      <p className="text-sm font-medium">{activeSubject}</p>
                    )}
                  </div>
                  <div>
                    <label className="mb-1 block text-[11px] uppercase tracking-wide text-muted-foreground">Body</label>
                    {editing ? (
                      <textarea
                        value={activeBody}
                        onChange={(e) => setDraftBody(e.target.value)}
                        rows={10}
                        className="w-full resize-y rounded-md border border-input bg-background px-3 py-2 text-sm leading-relaxed outline-none focus:ring-2 focus:ring-ring"
                      />
                    ) : (
                      <p className="whitespace-pre-wrap text-sm leading-relaxed text-muted-foreground">{activeBody}</p>
                    )}
                  </div>
                </div>
              </div>

              {/* Actions */}
              {isResolved ? (
                <div
                  className={cn(
                    "flex items-center gap-2 rounded-lg border px-4 py-3 text-sm",
                    resolved[selected.message_id] === "approved"
                      ? "border-[color-mix(in_oklch,var(--success)_35%,transparent)] text-[var(--success)]"
                      : "border-[color-mix(in_oklch,var(--danger)_35%,transparent)] text-[var(--danger)]",
                  )}
                >
                  {resolved[selected.message_id] === "approved" ? (
                    <>
                      <Send className="size-4" /> Approved — draft sent to Agent 4 for final policy check.
                    </>
                  ) : (
                    <>
                      <X className="size-4" /> Rejected — routed to manual fallback.
                    </>
                  )}
                </div>
              ) : (
                <div className="flex flex-wrap items-center gap-2">
                  <button
                    type="button"
                    onClick={() => resolve(selected.message_id, "approved")}
                    className="flex items-center gap-2 rounded-md bg-primary px-4 py-2 text-sm font-medium text-primary-foreground transition-opacity hover:opacity-90"
                  >
                    <Check className="size-4" />
                    {editing ? "Approve edited draft" : "Approve & send"}
                  </button>
                  <button
                    type="button"
                    onClick={() => resolve(selected.message_id, "rejected")}
                    className="flex items-center gap-2 rounded-md border border-border bg-secondary px-4 py-2 text-sm font-medium transition-colors hover:bg-accent"
                  >
                    <X className="size-4" />
                    Reject
                  </button>
                  <span className="ml-auto flex items-center gap-1.5 text-xs text-muted-foreground">
                    <Info className="size-3.5" />
                    POST /review · thread {selected.thread_id}
                  </span>
                </div>
              )}
            </div>

            {/* Sidebar: sender + threat + audit */}
            <div className="space-y-4">
              <div className="rounded-lg border border-border p-4">
                <div className="mb-3 text-xs font-medium text-muted-foreground">Sender reputation</div>
                <dl className="space-y-2.5 text-sm">
                  <div className="flex items-center justify-between">
                    <dt className="text-muted-foreground">Trust</dt>
                    <dd><TrustScore score={selected.reputation.trust_score} /></dd>
                  </div>
                  <div className="flex items-center justify-between">
                    <dt className="text-muted-foreground">Known sender</dt>
                    <dd>{selected.reputation.known ? "Yes" : "No"}</dd>
                  </div>
                  <div className="flex items-center justify-between">
                    <dt className="text-muted-foreground">Interactions</dt>
                    <dd className="font-mono tabular-nums">{selected.reputation.interaction_count}</dd>
                  </div>
                  <div className="flex items-center justify-between">
                    <dt className="text-muted-foreground">Internal</dt>
                    <dd>{selected.reputation.is_internal_domain ? "Yes" : "No"}</dd>
                  </div>
                </dl>
              </div>

              <div className="rounded-lg border border-border p-4">
                <div className="mb-3 flex items-center justify-between">
                  <span className="text-xs font-medium text-muted-foreground">Threat scan</span>
                  <ThreatBadge level={selected.threat.level} />
                </div>
                <div className="space-y-2 text-xs">
                  <div className="flex items-center justify-between">
                    <span className="text-muted-foreground">DKIM</span>
                    <span style={{ color: selected.threat.dkim_pass ? "var(--success)" : "var(--danger)" }}>
                      {selected.threat.dkim_pass ? "pass" : "fail"}
                    </span>
                  </div>
                  <div className="flex items-center justify-between">
                    <span className="text-muted-foreground">SPF</span>
                    <span style={{ color: selected.threat.spf_pass ? "var(--success)" : "var(--danger)" }}>
                      {selected.threat.spf_pass ? "pass" : "fail"}
                    </span>
                  </div>
                  {selected.threat.triggered_rules.length > 0 ? (
                    <div className="pt-1">
                      <div className="mb-1 text-muted-foreground">Triggered rules</div>
                      <div className="flex flex-wrap gap-1">
                        {selected.threat.triggered_rules.map((r) => (
                          <span key={r} className="rounded bg-secondary px-1.5 py-0.5 font-mono text-[10px]">{r}</span>
                        ))}
                      </div>
                    </div>
                  ) : null}
                </div>
              </div>

              <div className="rounded-lg border border-border p-4">
                <div className="mb-1 flex items-center justify-between text-xs">
                  <span className="font-medium text-muted-foreground">Run cost</span>
                  <span className="font-mono">{formatCost(selected.total_cost_usd)}</span>
                </div>
                <div className="mb-3 text-[11px] text-muted-foreground">{selected.total_tokens.toLocaleString()} tokens</div>
                <div className="mb-2 text-xs font-medium text-muted-foreground">Audit trail</div>
                <AuditTimeline events={selected.audit_log} />
              </div>
            </div>
          </div>
        </div>
      ) : (
        <div className="flex items-center justify-center rounded-xl border border-border bg-card text-sm text-muted-foreground">
          Select a draft to review
        </div>
      )}
    </div>
  )
}
