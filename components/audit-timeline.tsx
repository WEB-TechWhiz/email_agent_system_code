import { AlertTriangle } from "lucide-react"
import type { AuditEvent } from "@/lib/types"
import { relativeTime } from "@/lib/utils"

export function AuditTimeline({ events }: { events: AuditEvent[] }) {
  return (
    <ol className="relative space-y-4 pl-5">
      <span className="absolute left-[5px] top-1 h-[calc(100%-0.5rem)] w-px bg-border" aria-hidden />
      {events.map((evt) => (
        <li key={evt.event_id} className="relative">
          <span
            className="absolute -left-[18px] top-1 size-2.5 rounded-full ring-4 ring-card"
            style={{ backgroundColor: evt.error ? "var(--danger)" : "var(--primary)" }}
            aria-hidden
          />
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
            <span className="font-mono text-xs text-[color-mix(in_oklch,var(--info)_80%,white)]">{evt.agent}</span>
            <span className="text-sm">{evt.decision}</span>
            <span className="ml-auto shrink-0 font-mono text-[11px] text-muted-foreground">
              {relativeTime(evt.timestamp)}
              {evt.duration_ms ? ` · ${evt.duration_ms}ms` : ""}
            </span>
          </div>
          {evt.error ? (
            <div className="mt-1 flex items-center gap-1.5 text-xs text-[var(--danger)]">
              <AlertTriangle className="size-3" />
              {evt.error}
            </div>
          ) : null}
        </li>
      ))}
    </ol>
  )
}
