"use client"

import {
  Area,
  AreaChart,
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts"
import { costSeries, labelDistribution, throughput } from "@/lib/mock-data"

const axisStyle = { fontSize: 11, fill: "var(--muted-foreground)" }

function TooltipBox({ active, payload, label }: any) {
  if (!active || !payload?.length) return null
  return (
    <div className="rounded-lg border border-border bg-popover px-3 py-2 text-xs shadow-xl">
      <div className="mb-1 font-medium text-popover-foreground">{label}</div>
      {payload.map((p: any) => (
        <div key={p.dataKey} className="flex items-center gap-2 text-muted-foreground">
          <span className="size-2 rounded-full" style={{ backgroundColor: p.color }} />
          <span className="capitalize">{p.name}</span>
          <span className="ml-auto font-mono tabular-nums text-popover-foreground">
            {typeof p.value === "number" && p.value < 10 ? p.value.toFixed(2) : p.value}
          </span>
        </div>
      ))}
    </div>
  )
}

export function ThroughputChart() {
  return (
    <ResponsiveContainer width="100%" height={220}>
      <AreaChart data={throughput} margin={{ top: 8, right: 8, left: -16, bottom: 0 }}>
        <defs>
          <linearGradient id="gProcessed" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="var(--primary)" stopOpacity={0.35} />
            <stop offset="100%" stopColor="var(--primary)" stopOpacity={0} />
          </linearGradient>
          <linearGradient id="gDrafted" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="var(--info)" stopOpacity={0.3} />
            <stop offset="100%" stopColor="var(--info)" stopOpacity={0} />
          </linearGradient>
        </defs>
        <CartesianGrid strokeDasharray="3 3" stroke="var(--border)" vertical={false} />
        <XAxis dataKey="time" tick={axisStyle} axisLine={false} tickLine={false} reversed />
        <YAxis tick={axisStyle} axisLine={false} tickLine={false} width={36} />
        <Tooltip content={<TooltipBox />} cursor={{ stroke: "var(--border)" }} />
        <Area type="monotone" dataKey="processed" name="processed" stroke="var(--primary)" strokeWidth={2} fill="url(#gProcessed)" />
        <Area type="monotone" dataKey="drafted" name="drafted" stroke="var(--info)" strokeWidth={2} fill="url(#gDrafted)" />
      </AreaChart>
    </ResponsiveContainer>
  )
}

export function CostChart() {
  return (
    <ResponsiveContainer width="100%" height={220}>
      <AreaChart data={costSeries} margin={{ top: 8, right: 8, left: -16, bottom: 0 }}>
        <defs>
          <linearGradient id="gCost" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="var(--success)" stopOpacity={0.35} />
            <stop offset="100%" stopColor="var(--success)" stopOpacity={0} />
          </linearGradient>
        </defs>
        <CartesianGrid strokeDasharray="3 3" stroke="var(--border)" vertical={false} />
        <XAxis dataKey="time" tick={axisStyle} axisLine={false} tickLine={false} reversed />
        <YAxis tick={axisStyle} axisLine={false} tickLine={false} width={36} tickFormatter={(v) => `$${v}`} />
        <Tooltip content={<TooltipBox />} cursor={{ stroke: "var(--border)" }} />
        <Area type="monotone" dataKey="cost" name="cost (usd)" stroke="var(--success)" strokeWidth={2} fill="url(#gCost)" />
      </AreaChart>
    </ResponsiveContainer>
  )
}

export function LabelChart() {
  const data = [...labelDistribution].sort((a, b) => b.count - a.count)
  return (
    <ResponsiveContainer width="100%" height={260}>
      <BarChart data={data} layout="vertical" margin={{ top: 0, right: 12, left: 8, bottom: 0 }}>
        <CartesianGrid strokeDasharray="3 3" stroke="var(--border)" horizontal={false} />
        <XAxis type="number" tick={axisStyle} axisLine={false} tickLine={false} />
        <YAxis
          type="category"
          dataKey="label"
          tick={{ ...axisStyle, fontSize: 10 }}
          axisLine={false}
          tickLine={false}
          width={108}
          tickFormatter={(v) => v.replace("_", " ")}
        />
        <Tooltip content={<TooltipBox />} cursor={{ fill: "var(--secondary)" }} />
        <Bar dataKey="count" name="emails" radius={[0, 4, 4, 0]}>
          {data.map((entry) => (
            <Cell
              key={entry.label}
              fill={entry.label === "SPAM" ? "var(--danger)" : entry.label === "UNCERTAIN" ? "var(--warning)" : "var(--primary)"}
            />
          ))}
        </Bar>
      </BarChart>
    </ResponsiveContainer>
  )
}
