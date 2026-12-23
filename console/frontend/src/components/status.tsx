import { CircleSlash } from 'lucide-react'

import { cn } from '@/lib/format'
import { describeStatus, TONES, type Tone } from '@/lib/status'

export function StatusIcon({
  status,
  tone,
  className,
  title,
  quietOk = false,
}: {
  status?: string | null
  tone?: Tone
  className?: string
  title?: string
  /** Render success in neutral grey, for dense lists where only failures should pop. */
  quietOk?: boolean
}) {
  const d = describeStatus(status)
  const tn = tone ?? d.tone
  const t = TONES[tn]
  const Icon = t.icon
  return (
    <Icon
      aria-label={title ?? d.label}
      role="img"
      className={cn('h-4 w-4 shrink-0', quietOk && tn === 'ok' ? 'text-subtle' : t.mark, t.spin && 'spin', className)}
      strokeWidth={2}
    />
  )
}

/** Icon + label, status never relies on color alone. */
export function StatusBadge({
  status,
  label,
  className,
  subtle = false,
  collapse = false,
}: {
  status: string | null | undefined
  label?: string
  className?: string
  subtle?: boolean
  /** Icon only on narrow screens (the icon keeps its aria-label). */
  collapse?: boolean
}) {
  const d = describeStatus(status)
  const t = TONES[d.tone]
  return (
    <span
      className={cn(
        'inline-flex items-center gap-1.5 text-[12px] font-medium whitespace-nowrap',
        !subtle && 'h-[22px] rounded-full pr-2.5 pl-1.5',
        !subtle && t.chip,
        t.ink,
        className,
      )}
    >
      <StatusIcon status={status} className="h-3.5 w-3.5" />
      {collapse ? <span className="hidden sm:inline">{label ?? d.label}</span> : (label ?? d.label)}
    </span>
  )
}

/** A small filled dot for compact state (sidebar sources, legends). */
export function StatusDot({ tone, className }: { tone: Tone; className?: string }) {
  return <span className={cn('inline-flex h-2 w-2 shrink-0 rounded-full', TONES[tone].dot, className)} aria-hidden />
}

export function CachedTag({ className }: { className?: string }) {
  return (
    <span
      className={cn(
        'inline-flex h-[18px] items-center gap-1 rounded-[4px] px-1.5 text-[10.5px] font-medium tracking-[0.01em] text-muted',
        'bg-selected',
        className,
      )}
    >
      <span className="bar-cached inline-block h-2 w-2 rounded-[2px]" aria-hidden />
      cached
    </span>
  )
}

export function CanceledTag() {
  return (
    <span className="inline-flex h-[18px] items-center gap-1 rounded-[4px] bg-selected px-1.5 text-[10.5px] font-medium text-muted">
      <CircleSlash className="h-3 w-3" aria-hidden />
      canceled
    </span>
  )
}
