import { forwardRef, useImperativeHandle, useMemo, useRef, useState } from 'react'
import { ChevronRight, ChevronsDownUp, ChevronsUpDown, Eye, EyeOff, Route } from 'lucide-react'

import type { Span, SpanLog, Trace } from '@/api/types'
import { LogViewer } from '@/components/LogViewer'
import { CachedTag, CanceledTag, StatusIcon } from '@/components/status'
import { Button, Meta, MetaRow } from '@/components/ui'
import { cn, formatAbsolute, formatMs, niceTicks, tickLabel } from '@/lib/format'
import { criticalPath } from '@/lib/phases'
import { useNow } from '@/lib/useNow'
import {
  allIds,
  buildTree,
  defaultExpanded,
  findNode,
  flatten,
  logsFor,
  subtreeIds,
  traceStats,
  type TraceNode,
} from '@/lib/trace'

function spanTone(s: Span): string {
  if (s.status === 'error') return 'failure'
  if (s.canceled) return 'canceled'
  return 'success'
}

function spanResult(s: Span): string {
  if (s.cached) return 'Cache hit'
  if (s.status === 'error') return 'Failed'
  if (s.canceled) return 'Canceled'
  return 'Executed'
}

function barClass(s: Span, selected: boolean, critical = false): string {
  if (s.cached) return 'bar-cached'
  if (s.status === 'error') return 'bg-fail'
  if (s.canceled) return 'bg-idle/45'
  if (selected || critical) return 'bg-bar-strong'
  return 'bg-bar/70'
}

/** First failing leaf (depth-first), so a red trace opens on the cause. */
function firstErrorLeaf(nodes: TraceNode[]): TraceNode | null {
  for (const n of nodes) {
    if (!n.hasError) continue
    const deeper = firstErrorLeaf(n.children)
    return deeper ?? n
  }
  return null
}

// Narrow screens give the timeline more room; labels truncate either way.
const ROW = 'grid grid-cols-[minmax(150px,44%)_minmax(0,1fr)] sm:grid-cols-[minmax(260px,38%)_minmax(0,1fr)]'
// Right gutter on the timeline so a bar that ends at 100% still has room for its label.
const TRACK = 'relative mr-14 ml-3 sm:mr-16'
const ROW_H = 28

const CALL_NAME = /^([A-Z][A-Za-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*)$/

/** `Container.withExec` → receiver type muted, field in ink (Dagger's own emphasis). */
function SpanName({ name }: { name: string }) {
  const m = CALL_NAME.exec(name)
  if (!m) return <>{name}</>
  return (
    <>
      <span className="text-subtle">{m[1]}.</span>
      <span className="font-medium">{m[2]}</span>
    </>
  )
}

interface TipHandle {
  show: (node: TraceNode, x: number, y: number) => void
  hide: () => void
}

/** Hover card for a span. Owns its own state so pointer moves never re-render the tree. */
const SpanTip = forwardRef<TipHandle, { total: number }>(function SpanTip({ total }, ref) {
  const [tip, setTip] = useState<{ node: TraceNode; x: number; y: number } | null>(null)
  useImperativeHandle(ref, () => ({
    show: (node, x, y) => setTip({ node, x, y }),
    hide: () => setTip(null),
  }))
  if (!tip) return null
  const s = tip.node.span
  const W = 300
  const vw = typeof window !== 'undefined' ? window.innerWidth : 1200
  const vh = typeof window !== 'undefined' ? window.innerHeight : 800
  const left = tip.x + 16 + W > vw - 8 ? Math.max(8, tip.x - W - 16) : tip.x + 16
  const top = Math.min(tip.y + 14, vh - 190)
  const share = total > 0 ? (s.duration_ms / total) * 100 : 0
  return (
    <div
      className="pop-in pointer-events-none fixed z-50 rounded-lg border border-border bg-surface p-3 text-[12px] shadow-pop"
      style={{ left, top, width: W }}
      role="tooltip"
    >
      <div className="flex min-w-0 items-start gap-2">
        <StatusIcon status={spanTone(s)} className="mt-px h-3.5 w-3.5" quietOk />
        <div className="min-w-0 text-[12.5px] break-words text-fg">
          <SpanName name={s.name} />
        </div>
      </div>
      {s.call && (
        <div className="mono mt-1.5 line-clamp-2 text-[11px] break-all text-muted">{s.call}</div>
      )}
      <dl className="tabular mt-2.5 grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-1">
        <dt className="text-muted">Duration</dt>
        <dd className="text-right font-medium text-fg">
          {formatMs(s.duration_ms)}
          <span className="ml-1.5 font-normal text-subtle">{share >= 0.1 ? `${share.toFixed(share < 10 ? 1 : 0)}%` : '<0.1%'} of trace</span>
        </dd>
        <dt className="text-muted">Starts at</dt>
        <dd className="text-right text-fg">+{formatMs(s.offset_ms)}</dd>
        <dt className="text-muted">Result</dt>
        <dd className={cn('text-right', s.status === 'error' ? 'text-fail-ink' : 'text-fg')}>{spanResult(s)}</dd>
        {tip.node.size > 0 && (
          <>
            <dt className="text-muted">Children</dt>
            <dd className="text-right text-fg">{tip.node.size}</dd>
          </>
        )}
      </dl>
      {s.status_message && <div className="mt-2 line-clamp-2 break-words text-fail-ink">{s.status_message}</div>}
    </div>
  )
})

export function Waterfall({
  trace,
  logs,
  logsLoading,
  logsProblem,
  live,
}: {
  trace: Trace
  logs: SpanLog[]
  logsLoading: boolean
  logsProblem?: string | null
  live: boolean
}) {
  const [showInternal, setShowInternal] = useState(false)
  const roots = useMemo(() => buildTree(trace.spans, { showInternal }), [trace.spans, showInternal])
  const [expanded, setExpanded] = useState<Set<string> | null>(null)
  const open = expanded ?? defaultExpanded(roots)
  const rows = useMemo(() => flatten(roots, open), [roots, open])
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const selected =
    findNode(roots, selectedId) ?? firstErrorLeaf(roots) ?? (roots.length === 1 ? roots[0] : null)
  // Stats always describe the default view, not the "internal spans" toggle.
  const visibleRoots = useMemo(
    () => (showInternal ? buildTree(trace.spans, { showInternal: false }) : roots),
    [showInternal, roots, trace.spans],
  )
  const stats = traceStats(visibleRoots)
  // The chain of spans that decided when the trace ended (services excluded).
  const critical = useMemo(() => criticalPath(roots), [roots])
  // While a pipeline runs, Tempo only holds finished spans; stretch the axis
  // to "now" so the picture doesn't pretend the run is shorter than it is.
  const now = useNow(live ? 2_000 : 600_000)
  const liveSpan = live ? now - Date.parse(trace.start) : 0
  const total = Math.max(trace.duration_ms, liveSpan, 1)
  const ticks = niceTicks(total, 6)
  // Fewer labels on small screens so they never collide (grid lines stay).
  const coarse = new Set(niceTicks(total, 2))
  const tip = useRef<TipHandle>(null)

  const toggle = (id: string) => {
    const next = new Set(open)
    if (next.has(id)) next.delete(id)
    else next.add(id)
    setExpanded(next)
  }

  const spanLogs = useMemo(() => {
    if (!selected) return []
    return logsFor(logs, subtreeIds(trace.spans, selected.span.span_id))
  }, [logs, selected, trace.spans])

  return (
    <div>
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border px-4 py-2.5">
        <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[12px] text-muted">
          <span>
            <span className="tabular font-semibold text-fg">{stats.spans}</span> spans
          </span>
          <span className="inline-flex items-center gap-1.5">
            <span className="inline-block h-2 w-3.5 rounded-[2px] bg-bar" aria-hidden />
            <span className="tabular font-semibold text-fg">{stats.executed}</span> executed
          </span>
          <span className="inline-flex items-center gap-1.5">
            <span className="bar-cached inline-block h-2 w-3.5 rounded-[2px]" aria-hidden />
            <span className="tabular font-semibold text-fg">{stats.cached}</span> cached
          </span>
          <span className="inline-flex items-center gap-1.5">
            <span className="inline-block h-2 w-3.5 rounded-[2px] bg-bar-strong" aria-hidden />
            critical path
          </span>
          {stats.failed > 0 && (
            <span className="inline-flex items-center gap-1.5 text-fail-ink">
              <span className="inline-block h-2 w-3.5 rounded-[2px] bg-fail" aria-hidden />
              <span className="tabular font-semibold">{stats.failed}</span> failed
            </span>
          )}
          {/* while running, Tempo only holds finished spans: a "total" would understate */}
          {!live && (
            <span className="tabular">
              total <span className="font-semibold text-fg">{formatMs(trace.duration_ms)}</span>
            </span>
          )}
          {live && (
            <span className="inline-flex items-center gap-1.5 text-run-ink">
              <StatusIcon status="running" className="h-3.5 w-3.5" />
              live · spans appear as each operation finishes
            </span>
          )}
          {trace.truncated && <span className="text-warn-ink">truncated to the first 6,000 spans</span>}
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          <Button variant="ghost" onClick={() => setExpanded(allIds(roots))} title="Expand all">
            <ChevronsUpDown className="h-3.5 w-3.5" aria-hidden />
            Expand
          </Button>
          <Button variant="ghost" onClick={() => setExpanded(new Set())} title="Collapse all">
            <ChevronsDownUp className="h-3.5 w-3.5" aria-hidden />
            Collapse
          </Button>
          <Button
            variant="ghost"
            onClick={() => setExpanded(new Set([...open, ...critical]))}
            title="Expand the chain of spans that decided when this trace ended"
          >
            <Route className="h-3.5 w-3.5" aria-hidden />
            Critical path
          </Button>
          <Button active={showInternal} onClick={() => setShowInternal((v) => !v)} title="Show Dagger-internal spans">
            {showInternal ? <Eye className="h-3.5 w-3.5" aria-hidden /> : <EyeOff className="h-3.5 w-3.5" aria-hidden />}
            Internal spans
          </Button>
        </div>
      </div>

      <div
        role="tree"
        aria-label="Trace spans"
        className="scroll-quiet relative max-h-[min(62vh,720px)] overflow-x-hidden overflow-y-auto"
        onMouseLeave={() => tip.current?.hide()}
      >
        {/* Axis, sticks to the top of the span list while it scrolls */}
        <div
          className={cn(ROW, 'sticky top-0 z-10 h-8 border-b border-border bg-surface text-[11px] text-subtle')}
        >
          <div className="flex items-center px-4">Span</div>
          <div className={TRACK}>
            {ticks.map((t) => (
              <span
                key={t}
                className={cn(
                  'tabular absolute top-1/2 -translate-x-1/2 -translate-y-1/2 whitespace-nowrap first:translate-x-0',
                  !coarse.has(t) && 'max-sm:hidden',
                )}
                style={{ left: `${(t / total) * 100}%` }}
              >
                {tickLabel(t)}
              </span>
            ))}
          </div>
        </div>

        <div className="relative">
          {/* Grid lines: drawn once behind every row */}
          <div className={cn(ROW, 'pointer-events-none absolute inset-0')} aria-hidden>
            <div className="border-r border-border" />
            <div className={TRACK}>
              {ticks.map((t) => (
                <span key={t} className="absolute inset-y-0 w-px bg-grid" style={{ left: `${(t / total) * 100}%` }} />
              ))}
            </div>
          </div>

          {rows.map(({ node, depth }, idx) => {
            const s = node.span
            const isSel = selected?.span.span_id === s.span_id
            const left = (s.offset_ms / total) * 100
            const width = (s.duration_ms / total) * 100
            // Duration label: after the bar; inside it when the bar reaches the
            // right edge and is wide enough; otherwise just before it.
            const nearEnd = left + width > 84
            const labelMode: 'after' | 'inside' | 'before' = !nearEnd ? 'after' : width > 12 ? 'inside' : 'before'
            const hasKids = node.children.length > 0
            const isOpen = open.has(s.span_id)
            const onPath = critical.has(s.span_id)
            return (
              <div
                key={s.span_id}
                role="treeitem"
                aria-expanded={hasKids ? isOpen : undefined}
                aria-selected={isSel}
                aria-level={depth + 1}
                tabIndex={isSel || (!selected && idx === 0) ? 0 : -1}
                onClick={() => setSelectedId(s.span_id)}
                onMouseMove={(e) => tip.current?.show(node, e.clientX, e.clientY)}
                onKeyDown={(e) => {
                  const el = e.currentTarget
                  if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault()
                    setSelectedId(s.span_id)
                  } else if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
                    e.preventDefault()
                    const next = (e.key === 'ArrowDown' ? el.nextElementSibling : el.previousElementSibling) as HTMLElement | null
                    if (next?.getAttribute('role') === 'treeitem') {
                      next.focus()
                      next.click()
                    }
                  } else if (e.key === 'ArrowRight' && hasKids && !isOpen) toggle(s.span_id)
                  else if (e.key === 'ArrowLeft' && hasKids && isOpen) toggle(s.span_id)
                }}
                className={cn(
                  ROW,
                  'group relative cursor-pointer text-[12.5px] outline-none focus-visible:bg-hover',
                  isSel ? 'bg-selected shadow-[inset_2px_0_0_var(--brand)]' : 'hover:bg-hover',
                )}
                style={{ height: ROW_H }}
              >
                <div
                  className="relative flex min-w-0 items-center gap-1 pr-3 [--indent:12px] sm:[--indent:16px]"
                  style={{ paddingLeft: `calc(10px + ${depth} * var(--indent))` }}
                >
                  {/* indent guides */}
                  {Array.from({ length: depth }, (_, i) => (
                    <span
                      key={i}
                      className="absolute inset-y-0 w-px bg-row"
                      style={{ left: `calc(10px + ${i} * var(--indent) + 8px)` }}
                      aria-hidden
                    />
                  ))}
                  {hasKids ? (
                    <button
                      type="button"
                      tabIndex={-1}
                      onClick={(e) => {
                        e.stopPropagation()
                        toggle(s.span_id)
                      }}
                      className="relative z-[1] -my-1 flex h-4 w-4 shrink-0 items-center justify-center rounded text-subtle hover:bg-selected hover:text-fg"
                      aria-label={isOpen ? 'Collapse' : 'Expand'}
                    >
                      <ChevronRight
                        className={cn('h-3.5 w-3.5 transition-transform duration-150', isOpen && 'rotate-90')}
                        aria-hidden
                      />
                    </button>
                  ) : (
                    <span className="w-4 shrink-0" aria-hidden />
                  )}
                  {s.status === 'error' || s.canceled ? (
                    <StatusIcon status={spanTone(s)} className="h-3.5 w-3.5" />
                  ) : null}
                  <span
                    className={cn('ml-0.5 min-w-0 truncate', s.cached ? 'text-muted' : 'text-fg', onPath && 'font-medium')}
                    title={s.call ? `${s.name} ${s.call}` : s.name}
                  >
                    <SpanName name={s.name} />
                    {s.call && <span className="mono ml-1.5 text-[11px] text-subtle">{s.call}</span>}
                  </span>
                  {!isOpen && node.size > 0 && (
                    <span className="tabular ml-1 shrink-0 rounded-[4px] bg-selected px-1 text-[10.5px] leading-4 text-muted">
                      {node.size}
                    </span>
                  )}
                </div>
                <div className={TRACK}>
                  <span
                    className={cn(
                      'absolute top-1/2 h-3 min-w-[2px] -translate-y-1/2 rounded-[3px] transition-colors duration-100',
                      barClass(s, isSel, onPath),
                    )}
                    style={{ left: `${left}%`, width: `${width}%` }}
                    aria-hidden
                  />
                  <span
                    className={cn(
                      'tabular absolute top-1/2 -translate-y-1/2 text-[11px] leading-none whitespace-nowrap',
                      labelMode === 'inside'
                        ? s.cached
                          ? 'text-fg-2'
                          : 'text-panel'
                        : s.status === 'error'
                          ? 'text-fail-ink'
                          : isSel
                            ? 'text-fg'
                            : 'text-subtle',
                    )}
                    style={
                      labelMode === 'after'
                        ? { left: `${left + width}%`, paddingLeft: 6 }
                        : labelMode === 'inside'
                          ? { right: `${100 - left - width}%`, paddingRight: 6 }
                          : { right: `${100 - left}%`, paddingRight: 6 }
                    }
                  >
                    {formatMs(s.duration_ms)}
                    {s.cached && <span className="ml-1.5 text-subtle">cached</span>}
                  </span>
                </div>
              </div>
            )
          })}
          {rows.length === 0 && <div className="px-5 py-8 text-center text-[13px] text-muted">No visible spans.</div>}
        </div>
      </div>
      <SpanTip ref={tip} total={total} />

      {selected && (
        <SpanDetail
          span={selected.span}
          traceStart={trace.start}
          logs={spanLogs}
          logsLoading={logsLoading}
          logsProblem={logsProblem}
          live={live}
        />
      )}
    </div>
  )
}

function SpanDetail({
  span,
  traceStart,
  logs,
  logsLoading,
  logsProblem,
  live,
}: {
  span: Span
  traceStart: string
  logs: SpanLog[]
  logsLoading: boolean
  logsProblem?: string | null
  live: boolean
}) {
  const startIso = new Date(Date.parse(traceStart) + span.offset_ms).toISOString()
  const attrs = Object.entries(span.attributes)
  return (
    <div className="border-t border-border bg-surface-2">
      <div className="grid gap-6 p-4 sm:p-5 xl:grid-cols-[minmax(0,1fr)_minmax(0,1.7fr)]">
        <div className="min-w-0">
          <div className="text-[12px] text-muted">Selected span</div>
          <div className="mt-1 flex min-w-0 items-start gap-2">
            <StatusIcon status={spanTone(span)} className="mt-0.5" />
            <h3 className="min-w-0 text-[14px] font-semibold break-words text-fg">
              <SpanName name={span.name} />
            </h3>
          </div>
          {span.call && (
            <div className="mono mt-2.5 rounded-md border border-border bg-surface px-3 py-2 text-[12px] break-words whitespace-pre-wrap text-fg [overflow-wrap:anywhere]">
              {span.call}
            </div>
          )}
          <Meta className="mt-4">
            <MetaRow label="Duration">
              <span className="tabular">{formatMs(span.duration_ms)}</span>
            </MetaRow>
            <MetaRow label="Started">
              <span className="tabular">
                +{formatMs(span.offset_ms)} <span className="text-muted">· {formatAbsolute(startIso)}</span>
              </span>
            </MetaRow>
            <MetaRow label="Result">
              <span className="flex flex-wrap items-center gap-2">
                {spanResult(span)}
                {span.cached && <CachedTag />}
                {span.canceled && <CanceledTag />}
              </span>
            </MetaRow>
            {span.status_message && (
              <MetaRow label="Error">
                <span className="text-fail-ink">{span.status_message}</span>
              </MetaRow>
            )}
            {span.service && <MetaRow label="Service">{span.service}</MetaRow>}
            <MetaRow label="Span id">
              <span className="mono text-[12px] break-all text-muted">{span.span_id}</span>
            </MetaRow>
          </Meta>
          {attrs.length > 0 && (
            <details className="group/attrs mt-4">
              <summary className="inline-flex cursor-pointer list-none items-center gap-1 text-[12px] text-muted select-none hover:text-fg">
                <ChevronRight className="h-3.5 w-3.5 transition-transform group-open/attrs:rotate-90" aria-hidden />
                {attrs.length} attribute{attrs.length === 1 ? '' : 's'}
              </summary>
              <dl className="mt-2 grid grid-cols-[minmax(0,40%)_minmax(0,1fr)] gap-x-3 gap-y-1 rounded-md border border-border bg-surface p-3 text-[11.5px]">
                {attrs.map(([k, v]) => (
                  <div key={k} className="contents">
                    <dt className="mono break-all text-muted">{k}</dt>
                    <dd className="mono break-all text-fg">{v}</dd>
                  </div>
                ))}
              </dl>
            </details>
          )}
        </div>
        <div className="min-w-0">
          <div className="mb-2 flex items-center justify-between text-[12px] text-muted">
            <span>
              Output <span className="text-subtle">· this span and its children</span>
            </span>
            {logsLoading ? <span>Loading…</span> : logs.length > 0 && <span className="tabular">{logs.length} lines</span>}
          </div>
          <LogViewer
            live={live}
            maxHeight="52vh"
            emptyText={
              logsProblem
                ? `Span logs unavailable: ${logsProblem}`
                : logsLoading
                  ? 'Loading output…'
                  : 'No output recorded for this span.'
            }
            lines={logs.map((l, i) => ({
              key: i,
              text: l.text,
              prefix: l.offset_ms != null ? `+${formatMs(l.offset_ms)}` : undefined,
              // Tests log to stderr on purpose; only tint it when this span failed.
              error: span.status === 'error' && l.stream === 'stderr',
            }))}
          />
        </div>
      </div>
    </div>
  )
}
