import { Brain, FileText, PenLine, ShieldCheck, ChevronRight } from "lucide-react"
import type { LucideIcon } from "lucide-react"
import { cn } from "@/lib/utils"

interface Stage {
  id: string
  name: string
  role: string
  icon: LucideIcon
  processed: number
  avgMs: number
}

const stages: Stage[] = [
  { id: "agent1", name: "Agent 1", role: "Analyzer", icon: Brain, processed: 312, avgMs: 1840 },
  { id: "agent2", name: "Agent 2", role: "Router", icon: FileText, processed: 312, avgMs: 920 },
  { id: "agent3", name: "Agent 3", role: "Drafter", icon: PenLine, processed: 147, avgMs: 3120 },
  { id: "agent4", name: "Agent 4", role: "Policy Checker", icon: ShieldCheck, processed: 132, avgMs: 1460 },
]

export function PipelineFlow({ compact = false }: { compact?: boolean }) {
  return (
    <div className="flex flex-col gap-3 lg:flex-row lg:items-stretch">
      {stages.map((stage, i) => {
        const Icon = stage.icon
        return (
          <div key={stage.id} className="flex flex-1 items-center gap-3 lg:flex-col">
            <div className="w-full rounded-lg border border-border bg-secondary/40 p-4">
              <div className="flex items-center gap-2.5">
                <div className="flex size-8 items-center justify-center rounded-md bg-primary/15 text-[color-mix(in_oklch,var(--primary)_80%,white)]">
                  <Icon className="size-4" />
                </div>
                <div className="leading-tight">
                  <div className="text-xs text-muted-foreground">{stage.name}</div>
                  <div className="text-sm font-semibold">{stage.role}</div>
                </div>
              </div>
              {!compact ? (
                <div className="mt-3 grid grid-cols-2 gap-2 text-xs">
                  <div>
                    <div className="font-mono text-sm font-semibold tabular-nums">{stage.processed}</div>
                    <div className="text-muted-foreground">processed</div>
                  </div>
                  <div>
                    <div className="font-mono text-sm font-semibold tabular-nums">{(stage.avgMs / 1000).toFixed(1)}s</div>
                    <div className="text-muted-foreground">avg latency</div>
                  </div>
                </div>
              ) : null}
            </div>
            {i < stages.length - 1 ? (
              <ChevronRight className={cn("size-5 shrink-0 text-muted-foreground", "lg:hidden")} />
            ) : null}
          </div>
        )
      })}
    </div>
  )
}
