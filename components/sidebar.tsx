"use client"

import Link from "next/link"
import { usePathname } from "next/navigation"
import { Activity, GitBranch, Inbox, ListChecks, Mail, ShieldCheck } from "lucide-react"
import { cn } from "@/lib/utils"
import { emails } from "@/lib/mock-data"

const pendingCount = emails.filter((e) => e.current_stage === "human_pending").length

const nav = [
  { href: "/", label: "Overview", icon: Activity },
  { href: "/review", label: "Review Queue", icon: ListChecks, badge: pendingCount },
  { href: "/inbox", label: "Processed Mail", icon: Inbox },
  { href: "/pipeline", label: "Pipeline", icon: GitBranch },
  { href: "/senders", label: "Senders & Threats", icon: ShieldCheck },
]

export function Sidebar() {
  const pathname = usePathname()
  return (
    <aside className="sticky top-0 hidden h-screen w-60 shrink-0 flex-col border-r border-border bg-card/40 md:flex">
      <div className="flex h-14 items-center gap-2.5 border-b border-border px-5">
        <div className="flex size-7 items-center justify-center rounded-md bg-primary text-primary-foreground">
          <Mail className="size-4" />
        </div>
        <div className="leading-tight">
          <div className="text-sm font-semibold">Email Agent</div>
          <div className="text-[11px] text-muted-foreground">Control Center</div>
        </div>
      </div>

      <nav className="flex-1 space-y-0.5 p-3">
        {nav.map((item) => {
          const active = item.href === "/" ? pathname === "/" : pathname.startsWith(item.href)
          const Icon = item.icon
          return (
            <Link
              key={item.href}
              href={item.href}
              className={cn(
                "flex items-center gap-3 rounded-md px-3 py-2 text-sm transition-colors",
                active
                  ? "bg-secondary text-foreground"
                  : "text-muted-foreground hover:bg-secondary/60 hover:text-foreground",
              )}
            >
              <Icon className="size-4 shrink-0" />
              <span className="flex-1">{item.label}</span>
              {item.badge ? (
                <span className="flex min-w-5 items-center justify-center rounded-full bg-[var(--warning)] px-1.5 text-[11px] font-semibold text-background">
                  {item.badge}
                </span>
              ) : null}
            </Link>
          )
        })}
      </nav>

      <div className="border-t border-border p-4">
        <div className="rounded-lg border border-border bg-secondary/40 p-3">
          <div className="flex items-center gap-2 text-xs font-medium">
            <span className="relative flex size-2">
              <span className="absolute inline-flex size-full animate-ping rounded-full bg-[var(--success)] opacity-60" />
              <span className="relative inline-flex size-2 rounded-full bg-[var(--success)]" />
            </span>
            Pipeline healthy
          </div>
          <p className="mt-1 text-[11px] leading-relaxed text-muted-foreground">
            LangGraph · 4 agents · Gmail watch active
          </p>
        </div>
      </div>
    </aside>
  )
}
