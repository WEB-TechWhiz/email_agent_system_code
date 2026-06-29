"use client"

import { Bell, ChevronDown, Search } from "lucide-react"
import { systemHealth } from "@/lib/mock-data"

export function Topbar() {
  return (
    <header className="sticky top-0 z-10 flex h-14 items-center gap-4 border-b border-border bg-background/80 px-4 backdrop-blur-md md:px-8">
      <div className="flex items-center gap-2 text-sm">
        <span className="font-medium">yourcompany.com</span>
        <span className="rounded bg-secondary px-1.5 py-0.5 text-[11px] text-muted-foreground">Production</span>
      </div>

      <div className="ml-auto flex items-center gap-2">
        <div className="hidden items-center gap-2 rounded-md border border-border bg-card px-3 py-1.5 text-sm text-muted-foreground md:flex">
          <Search className="size-3.5" />
          <span className="text-xs">Search threads…</span>
          <kbd className="ml-6 rounded border border-border bg-secondary px-1.5 py-0.5 font-mono text-[10px]">⌘K</kbd>
        </div>

        <button
          type="button"
          className="flex items-center gap-2 rounded-md border border-border bg-card px-2.5 py-1.5 text-xs text-muted-foreground transition-colors hover:text-foreground"
        >
          Last 12 hours
          <ChevronDown className="size-3.5" />
        </button>

        <button
          type="button"
          aria-label="Notifications"
          className="relative flex size-8 items-center justify-center rounded-md border border-border bg-card text-muted-foreground transition-colors hover:text-foreground"
        >
          <Bell className="size-4" />
          <span className="absolute right-1.5 top-1.5 size-1.5 rounded-full bg-[var(--warning)]" />
        </button>

        <div className="flex items-center gap-2 rounded-md border border-border bg-card py-1 pl-1 pr-2.5">
          <span
            className="size-2 rounded-full"
            style={{ backgroundColor: systemHealth.status === "healthy" ? "var(--success)" : "var(--warning)" }}
          />
          <span className="text-xs capitalize text-muted-foreground">{systemHealth.status}</span>
        </div>
      </div>
    </header>
  )
}
