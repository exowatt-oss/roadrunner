import { useEffect, useRef, useState } from 'react'
import { ArrowDownToLine } from 'lucide-react'

import { cn } from '@/lib/format'

export interface ViewerLine {
  key: string | number
  text: string
  /** Optional dim prefix (time offset, stream). */
  prefix?: string
  error?: boolean
}

// Strip ANSI SGR/cursor sequences; colors aren't worth a parser here.
// eslint-disable-next-line no-control-regex
const ANSI = /\u001b\[[0-9;?]*[ -/]*[@-~]/g

/**
 * Terminal-style log pane. Lines wrap (never a sideways scrollbar); the pane
 * scrolls vertically and follows the tail while `follow` is on.
 */
export function LogViewer({
  lines,
  live = false,
  emptyText = 'No output.',
  className,
  maxHeight = '62vh',
  footer,
}: {
  lines: ViewerLine[]
  live?: boolean
  emptyText?: string
  className?: string
  maxHeight?: string
  footer?: React.ReactNode
}) {
  const ref = useRef<HTMLDivElement>(null)
  const [follow, setFollow] = useState(true)
  const hasPrefix = lines.some((l) => l.prefix)

  useEffect(() => {
    const el = ref.current
    if (el && live && follow) el.scrollTop = el.scrollHeight
  }, [lines.length, live, follow])

  const onScroll = () => {
    const el = ref.current
    if (!el || !live) return
    const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 24
    setFollow(atBottom)
  }

  return (
    <div className={cn('relative overflow-hidden rounded-lg border border-black/5 bg-log-bg dark:border-white/5', className)}>
      <div
        ref={ref}
        onScroll={onScroll}
        className="scroll-quiet mono overflow-x-hidden overflow-y-auto py-2 text-[12px] leading-[19px] text-log-fg [color-scheme:dark]"
        style={{ maxHeight }}
        role="log"
        aria-live={live ? 'polite' : 'off'}
      >
        {lines.length === 0 ? (
          <div className="px-4 py-3 font-sans text-[12.5px] text-log-dim">{emptyText}</div>
        ) : (
          <ol className="m-0 list-none p-0">
            {lines.map((l, i) => (
              <li
                key={l.key}
                className={cn(
                  'grid gap-x-3 px-2 hover:bg-white/[0.035]',
                  hasPrefix ? 'grid-cols-[3.25rem_7ch_minmax(0,1fr)]' : 'grid-cols-[3.25rem_minmax(0,1fr)]',
                  l.error && 'bg-fail/15',
                )}
              >
                <span className="tabular text-right text-log-dim/70 select-none">{i + 1}</span>
                {hasPrefix && (
                  <span className="tabular text-right whitespace-nowrap text-log-dim select-none">
                    {l.prefix ?? ''}
                  </span>
                )}
                {/* wrapped continuation lines stay aligned with the text column */}
                <span
                  className={cn('break-words whitespace-pre-wrap [overflow-wrap:anywhere]', l.error && 'text-log-err')}
                >
                  {l.text.replace(ANSI, '') || ' '}
                </span>
              </li>
            ))}
          </ol>
        )}
      </div>
      {live && !follow && (
        <button
          type="button"
          onClick={() => {
            setFollow(true)
            const el = ref.current
            if (el) el.scrollTop = el.scrollHeight
          }}
          className="absolute right-3 bottom-3 inline-flex h-7 items-center gap-1 rounded-md border border-white/10 bg-log-btn px-2.5 font-sans text-[12px] text-white shadow-pop transition-colors hover:brightness-125"
        >
          <ArrowDownToLine className="h-3.5 w-3.5" aria-hidden />
          Follow
        </button>
      )}
      {footer && <div className="border-t border-white/10 px-4 py-2 text-[12px] text-log-dim">{footer}</div>}
    </div>
  )
}
