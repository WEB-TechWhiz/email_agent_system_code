import { Flag, ShieldAlert, ShieldCheck, ShieldX } from "lucide-react"
import { PageHeader, Panel, PanelHeader } from "@/components/panel"
import { StatCard } from "@/components/stat-card"
import { Badge, ThreatBadge, TrustScore } from "@/components/badges"
import { emails } from "@/lib/mock-data"
import { relativeTime } from "@/lib/utils"

const senders = [...emails]
  .map((e) => e.reputation)
  .sort((a, b) => b.interaction_count - a.interaction_count)

const threats = emails
  .filter((e) => e.threat.level !== "none")
  .sort((a, b) => b.threat.triggered_rules.length - a.threat.triggered_rules.length)

const flagged = senders.filter((s) => s.flagged).length
const trusted = senders.filter((s) => s.trust_score >= 0.7).length

export default function SendersPage() {
  return (
    <div className="mx-auto max-w-7xl">
      <PageHeader
        title="Senders & Threats"
        description="Trust scores derived from past interactions, and the rule-based threat scanner that runs before any LLM call."
      />

      <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
        <StatCard label="Known senders" value={String(senders.length)} icon={ShieldCheck} hint="with reputation records" />
        <StatCard label="Trusted (≥0.7)" value={String(trusted)} icon={ShieldCheck} />
        <StatCard label="Flagged" value={String(flagged)} icon={Flag} hint="manually or auto" />
        <StatCard label="Threats detected" value={String(threats.length)} icon={ShieldAlert} delta={{ value: "1 blocked", positive: false }} />
      </div>

      <div className="mt-4 grid gap-4 lg:grid-cols-5">
        <Panel className="lg:col-span-3">
          <PanelHeader title="Sender reputation" description="GET /admin/reputation/{sender}" />
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b border-border text-left text-xs text-muted-foreground">
                  <th className="px-5 py-2.5 font-medium">Sender</th>
                  <th className="px-5 py-2.5 font-medium">Trust</th>
                  <th className="px-5 py-2.5 text-right font-medium">Seen</th>
                  <th className="px-5 py-2.5 text-right font-medium">Last</th>
                </tr>
              </thead>
              <tbody>
                {senders.map((s) => (
                  <tr key={s.sender} className="border-b border-border last:border-0 transition-colors hover:bg-secondary/40">
                    <td className="px-5 py-3">
                      <div className="flex items-center gap-2">
                        <span className="truncate font-mono text-xs">{s.sender}</span>
                        {s.is_internal_domain ? <Badge tone="info">internal</Badge> : null}
                        {s.flagged ? <Badge tone="danger">flagged</Badge> : null}
                      </div>
                    </td>
                    <td className="px-5 py-3"><TrustScore score={s.trust_score} /></td>
                    <td className="px-5 py-3 text-right font-mono text-xs tabular-nums text-muted-foreground">{s.interaction_count}</td>
                    <td className="px-5 py-3 text-right font-mono text-xs text-muted-foreground">
                      {s.last_seen ? relativeTime(s.last_seen) : "—"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </Panel>

        <Panel className="lg:col-span-2">
          <PanelHeader title="Threat scanner" description="Pre-LLM rule hits" />
          <div className="divide-y divide-border">
            {threats.map((e) => (
              <div key={e.message_id} className="px-5 py-4">
                <div className="flex items-start justify-between gap-2">
                  <div className="min-w-0">
                    <div className="flex items-center gap-1.5">
                      {e.threat.level === "block" ? (
                        <ShieldX className="size-4 text-[var(--danger)]" />
                      ) : (
                        <ShieldAlert className="size-4 text-[var(--warning)]" />
                      )}
                      <span className="truncate font-mono text-xs">{e.sender_domain}</span>
                    </div>
                    <p className="mt-1 truncate text-xs text-muted-foreground">{e.subject}</p>
                  </div>
                  <ThreatBadge level={e.threat.level} />
                </div>
                {e.threat.triggered_rules.length > 0 ? (
                  <div className="mt-2 flex flex-wrap gap-1">
                    {e.threat.triggered_rules.map((r) => (
                      <span key={r} className="rounded bg-secondary px-1.5 py-0.5 font-mono text-[10px]">{r}</span>
                    ))}
                  </div>
                ) : null}
                {(!e.threat.dkim_pass || !e.threat.spf_pass) ? (
                  <div className="mt-2 flex gap-3 text-[11px]">
                    <span style={{ color: e.threat.dkim_pass ? "var(--success)" : "var(--danger)" }}>
                      DKIM {e.threat.dkim_pass ? "pass" : "fail"}
                    </span>
                    <span style={{ color: e.threat.spf_pass ? "var(--success)" : "var(--danger)" }}>
                      SPF {e.threat.spf_pass ? "pass" : "fail"}
                    </span>
                  </div>
                ) : null}
              </div>
            ))}
          </div>
        </Panel>
      </div>
    </div>
  )
}
