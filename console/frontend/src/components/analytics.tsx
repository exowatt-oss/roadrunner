import type { ReactNode } from 'react'
import { Info, PlugZap } from 'lucide-react'

import { Segmented } from '@/components/ui'
import { cn, formatAbsolute, formatDuration } from '@/lib/format'

export function RangeControl({
  value,
  onChange,
  options,
  label = 'Time range',
}: {
  value: number
  onChange: (v: number) => void
  options: { value: number; label: string }[]
  label?: string
}) {
  return <Segmented label={label} value={value} options={options} onChange={onChange} />
}


/** Honest note about how far back the history reaches. */
export function HistoryNote({ since, children }: { since?: string | null; children?: ReactNode }) {
  return (
    <p className="flex items-start gap-1.5 text-[12px] text-subtle">
      <Info className="mt-[2px] h-3.5 w-3.5 shrink-0" aria-hidden />
      <span>
        {children}
        {since ? (
          <>
            {children ? ' ' : ''}Collected every minute since{' '}
            <time dateTime={since} title={formatAbsolute(since)}>
              {new Date(since).toLocaleString(undefined, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })}
            </time>
            .
          </>
        ) : null}
      </span>
    </p>
  )
}

export function NotConfigured({ problems }: { problems: string[] }) {
  return (
    <div className="flex items-start gap-3 px-6 py-10">
      <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-selected text-muted">
        <PlugZap className="h-4 w-4" aria-hidden />
      </span>
      <div className="min-w-0 text-[13px]">
        <div className="font-semibold text-fg">Analytics isn't collecting yet</div>
        <p className="mt-1 break-words text-muted">{problems[0] ?? 'The collector has no data yet.'}</p>
      </div>
    </div>
  )
}

/** One KPI tile in a row of tiles (hairline dividers, no boxes-in-boxes). */
export function Kpi({
  label,
  value,
  hint,
  tone,
  className,
}: {
  label: ReactNode
  value: ReactNode
  hint?: ReactNode
  tone?: string
  className?: string
}) {
  return (
    <div className={cn('min-w-0 flex-[1_1_10.5rem] border-t border-l border-border px-4 py-3.5', className)}>
      <div className="text-[12px] text-muted">{label}</div>
      <div className={cn('mt-1 text-[22px] leading-7 font-semibold tracking-[-0.02em]', tone ?? 'text-fg')}>{value}</div>
      {hint && <div className="mt-0.5 text-[12px] leading-4 text-pretty text-subtle">{hint}</div>}
    </div>
  )
}

/** Tiles wrap to any width; the -1px offset hides the outer edge of the dividers. */
export function KpiRow({ children, className }: { children: ReactNode; className?: string }) {
  return (
    <div className={cn('min-w-0 overflow-hidden rounded-[10px] border border-border bg-surface shadow-card', className)}>
      <div className="-mt-px -ml-px flex flex-wrap">{children}</div>
    </div>
  )
}

/** p50 with the p95 beside it in the quiet tone. */
export function P50P95({ p50, p95, className }: { p50?: number | null; p95?: number | null; className?: string }) {
  if (p50 == null) return <span className={cn('text-subtle', className)}>-</span>
  return (
    <span className={cn('tabular whitespace-nowrap', className)}>
      <span className="text-fg">{formatDuration(p50)}</span>
      {p95 != null && <span className="text-subtle"> · {formatDuration(p95)}</span>}
    </span>
  )
}
