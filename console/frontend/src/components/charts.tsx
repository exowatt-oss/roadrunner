/**
 * Hand-drawn SVG charts for the analytics pages, on the app's tokens.
 *
 * Conventions (dataviz skill): one axis per plot, hairline solid grid, bars
 * ≤ 24 px with a square baseline, 2 px lines, dots with a surface ring, a
 * readout row instead of floating tooltips (values also live in the tables),
 * keyboard parity on every hover target, and charts drawn at 1:1 width so text
 * never scales.
 */
import { useMemo, useState, type KeyboardEvent, type PointerEvent, type ReactNode } from 'react'

import { cn, formatDuration } from '@/lib/format'
import {
  durationDomain,
  durationTick,
  durationTicks,
  linear,
  linearTicks,
  log,
  nearestIndex,
  timeTicks,
} from '@/lib/scales'
import { DOT_COLOR, SERIES, type DotKind } from '@/lib/chartColors'
import { useWidth } from '@/lib/useWidth'

const AXIS_TEXT = { fontSize: 11, fill: 'var(--subtle)', style: { fontVariantNumeric: 'tabular-nums' } } as const


/** Rounded data end, square baseline. */
function barPath(x: number, y: number, w: number, h: number, r = 3): string {
  if (h <= 0 || w <= 0) return ''
  const rr = Math.min(r, w / 2, h)
  return `M${x},${y + h}V${y + rr}Q${x},${y} ${x + rr},${y}H${x + w - rr}Q${x + w},${y} ${x + w},${y + rr}V${y + h}Z`
}

export function LegendItem({ color, label, kind = 'rect' }: { color: string; label: ReactNode; kind?: 'rect' | 'line' | 'dot' | 'ring' }) {
  return (
    <span className="inline-flex items-center gap-1.5">
      {kind === 'line' ? (
        <span className="inline-block h-0 w-4 border-t-2" style={{ borderColor: color }} aria-hidden />
      ) : kind === 'dot' ? (
        <span className="inline-block h-2 w-2 rounded-full" style={{ background: color }} aria-hidden />
      ) : kind === 'ring' ? (
        <span className="inline-block h-2 w-2 rounded-full border-[1.5px]" style={{ borderColor: color }} aria-hidden />
      ) : (
        <span className="inline-block h-2 w-2 rounded-[2px]" style={{ background: color }} aria-hidden />
      )}
      {label}
    </span>
  )
}

export function Legend({ children, className }: { children: ReactNode; className?: string }) {
  return <div className={cn('flex flex-wrap items-center gap-x-4 gap-y-1 text-[12px] text-muted', className)}>{children}</div>
}

/** The line above a chart: what it shows on the left, the hovered value on the right. */
function Readout({ caption, value }: { caption: ReactNode; value: ReactNode }) {
  return (
    <div className="mb-2 flex min-h-5 flex-wrap items-baseline justify-between gap-x-3 gap-y-0.5 text-[12px] text-muted">
      <span className="min-w-0">{caption}</span>
      <span className="tabular min-w-0 text-right font-medium text-fg" aria-live="polite">
        {value}
      </span>
    </div>
  )
}

// ----------------------------------------------------------------- sparkbars

/** Daily runs in a table cell; the failed share sits at the base in red. */
export function Sparkbars({
  days,
  className,
  height = 22,
}: {
  days: { day: string; runs: number; failed: number }[]
  className?: string
  height?: number
}) {
  const max = Math.max(1, ...days.map((d) => d.runs))
  const n = days.length || 1
  const gap = n > 14 ? 1.5 : 3
  const W = 100
  const bw = (W - gap * (n - 1)) / n
  const total = days.reduce((a, d) => a + d.runs, 0)
  const failed = days.reduce((a, d) => a + d.failed, 0)
  return (
    <svg
      viewBox={`0 0 ${W} ${height}`}
      preserveAspectRatio="none"
      className={cn('block h-[22px] w-full', className)}
      role="img"
      aria-label={`${total} runs over ${n} days, ${failed} failed`}
    >
      {days.map((d, i) => {
        const x = i * (bw + gap)
        const h = d.runs ? Math.max(2, (d.runs / max) * height) : 0
        const fh = d.failed ? Math.max(1.5, (d.failed / max) * height) : 0
        return (
          <g key={d.day}>
            <title>{`${new Date(`${d.day}T12:00:00Z`).toLocaleDateString(undefined, { month: 'short', day: 'numeric' })}: ${d.runs} run${d.runs === 1 ? '' : 's'}${d.failed ? `, ${d.failed} failed` : ''}`}</title>
            <rect x={x} y={0} width={bw} height={height} fill="transparent" />
            {!d.runs && <rect x={x} y={height - 1} width={bw} height={1} fill="var(--track-strong)" />}
            {h > 0 && <rect x={x} y={height - h} width={bw} height={Math.max(0, h - fh)} fill="var(--bar)" />}
            {fh > 0 && <rect x={x} y={height - fh} width={bw} height={fh} fill="var(--fail)" />}
          </g>
        )
      })}
    </svg>
  )
}

// ----------------------------------------------------------------- meter

export function Meter({ value, max, label, className }: { value: number; max: number; label: string; className?: string }) {
  const f = max > 0 ? Math.min(1, Math.max(0, value / max)) : 0
  const tone = f >= 0.9 ? 'var(--fail)' : f >= 0.75 ? 'var(--warn)' : 'var(--bar-strong)'
  return (
    <div
      className={cn('h-1.5 w-full overflow-hidden rounded-full bg-track-strong', className)}
      role="meter"
      aria-label={label}
      aria-valuemin={0}
      aria-valuemax={max}
      aria-valuenow={value}
    >
      <div className="h-full rounded-full" style={{ width: `${f * 100}%`, background: tone }} />
    </div>
  )
}

// ----------------------------------------------------------------- time chart

export interface TimeSeries {
  key: string
  label: string
  color: string
  kind: 'line' | 'step' | 'area' | 'dots'
  points: { t: number; v: number | null }[]
}

export function TimeChart({
  series,
  t0,
  t1,
  height = 180,
  yMax,
  format = (v: number) => String(Math.round(v)),
  tick = (v: number) => String(v),
  refLine,
  caption,
  ariaLabel,
  legend = true,
  emptyText = 'No data in this range yet.',
}: {
  series: TimeSeries[]
  t0: number
  t1: number
  height?: number
  yMax?: number
  format?: (v: number) => string
  tick?: (v: number) => string
  refLine?: { value: number; label: string }
  caption: ReactNode
  ariaLabel: string
  legend?: boolean
  emptyText?: string
}) {
  const [box, W] = useWidth<HTMLDivElement>(640)
  const [hover, setHover] = useState<number | null>(null)
  const primary = series[0]
  const ts = useMemo(() => (primary?.points ?? []).map((p) => p.t), [primary])
  const dataMax = Math.max(0, ...series.flatMap((s) => s.points.map((p) => p.v ?? 0)), refLine?.value ?? 0)
  const yTop = yMax ?? linearTicks(dataMax || 1).slice(-1)[0]
  const ticks = yMax != null ? linearTicks(yMax).filter((t) => t <= yMax) : linearTicks(dataMax || 1)
  const padL = 40
  const padR = 10
  const padT = 8
  const padB = 22
  const x = linear(t0, t1, padL, W - padR)
  const y = linear(0, yTop, height - padB, padT)
  const xt = timeTicks(t0, t1, W - padL - padR)
  const any = series.some((s) => s.points.some((p) => p.v != null))

  const onMove = (e: PointerEvent<SVGSVGElement>) => {
    const r = e.currentTarget.getBoundingClientRect()
    const px = e.clientX - r.left
    const t = t0 + ((px - padL) / Math.max(1, W - padL - padR)) * (t1 - t0)
    setHover(nearestIndex(ts, t))
  }
  const onKey = (e: KeyboardEvent<SVGSVGElement>) => {
    if (!ts.length) return
    if (e.key === 'ArrowRight' || e.key === 'ArrowLeft') {
      e.preventDefault()
      const step = e.shiftKey ? 10 : 1
      setHover((h) => {
        const cur = h ?? (e.key === 'ArrowRight' ? -1 : ts.length)
        return Math.max(0, Math.min(ts.length - 1, cur + (e.key === 'ArrowRight' ? step : -step)))
      })
    } else if (e.key === 'Escape') setHover(null)
  }

  const ht = hover != null && hover >= 0 ? ts[hover] : null
  const valueAt = (s: TimeSeries) => {
    if (ht == null) return null
    const i = nearestIndex(
      s.points.map((p) => p.t),
      ht,
    )
    return i >= 0 ? s.points[i] : null
  }
  const readout =
    ht != null ? (
      <>
        <span className="font-normal text-muted">
          {new Date(ht).toLocaleString(undefined, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })}
        </span>
        {series.map((s) => {
          const p = valueAt(s)
          return (
            <span key={s.key} className="ml-3">
              {series.length > 1 && <span className="font-normal text-muted">{s.label} </span>}
              {p?.v != null ? format(p.v) : '-'}
            </span>
          )
        })}
      </>
    ) : null

  const path = (s: TimeSeries, close = false) => {
    let d = ''
    let open = false
    let lastX = 0
    s.points.forEach((p, i) => {
      if (p.v == null) {
        if (open && close) d += `V${y(0)}Z`
        open = false
        return
      }
      const px = x(p.t)
      const py = y(p.v)
      if (!open) {
        d += close ? `M${px},${y(0)}V${py}` : `M${px},${py}`
        open = true
      } else if (s.kind === 'step' || s.kind === 'area') {
        d += `H${px}V${py}`
      } else {
        d += `L${px},${py}`
      }
      lastX = px
      const next = s.points[i + 1]
      if ((s.kind === 'step' || s.kind === 'area') && (!next || next.v == null)) {
        // extend the last step by one bucket width so the final value is visible
        const w = i > 0 ? px - x(s.points[i - 1].t) : 4
        d += `H${Math.min(W - padR, lastX + w)}`
        lastX = Math.min(W - padR, lastX + w)
      }
    })
    if (open && close) d += `V${y(0)}Z`
    return d
  }

  return (
    <div ref={box} className="min-w-0">
      <Readout caption={caption} value={readout} />
      {!any ? (
        <div className="flex items-center justify-center rounded-md border border-dashed border-border text-[12px] text-muted" style={{ height }}>
          {emptyText}
        </div>
      ) : (
        <svg
          viewBox={`0 0 ${W} ${height}`}
          width={W}
          height={height}
          className="block max-w-full touch-pan-y outline-none focus-visible:ring-2 focus-visible:ring-[var(--ring)]"
          role="img"
          aria-label={ariaLabel}
          tabIndex={0}
          onPointerMove={onMove}
          onPointerLeave={() => setHover(null)}
          onKeyDown={onKey}
          onBlur={() => setHover(null)}
        >
          {ticks.map((t) => (
            <g key={t}>
              <line x1={padL} x2={W - padR} y1={y(t)} y2={y(t)} stroke="var(--grid)" />
              <text x={padL - 6} y={y(t) + 3.5} textAnchor="end" {...AXIS_TEXT}>
                {tick(t)}
              </text>
            </g>
          ))}
          {xt.map((k) => (
            <text key={k.t} x={x(k.t)} y={height - 6} textAnchor="middle" {...AXIS_TEXT}>
              {k.label}
            </text>
          ))}
          {series.map((s) =>
            s.kind === 'dots' ? (
              <g key={s.key}>
                {s.points.map((p, i) =>
                  p.v == null ? null : (
                    <circle
                      key={i}
                      cx={x(p.t)}
                      cy={y(Math.min(p.v, yTop))}
                      r={3}
                      fill={s.color}
                      stroke="var(--surface)"
                      strokeWidth={1.5}
                      opacity={ht != null && p.t !== ht ? 0.55 : 1}
                    />
                  ),
                )}
              </g>
            ) : (
              <g key={s.key}>
                {s.kind === 'area' && <path d={path(s, true)} fill={s.color} opacity={0.12} />}
                <path d={path(s)} fill="none" stroke={s.color} strokeWidth={s.kind === 'area' ? 1.5 : 2} strokeLinejoin="round" strokeLinecap="round" />
              </g>
            ),
          )}
          {refLine && (
            <g>
              <line x1={padL} x2={W - padR} y1={y(refLine.value)} y2={y(refLine.value)} stroke="var(--fg-2)" strokeWidth={1} />
              <text x={W - padR} y={y(refLine.value) - 4} textAnchor="end" fontSize={11} fill="var(--fg-2)">
                {refLine.label}
              </text>
            </g>
          )}
          <line x1={padL} x2={W - padR} y1={y(0)} y2={y(0)} stroke="var(--border-strong)" />
          {ht != null && (
            <g pointerEvents="none">
              <line x1={x(ht)} x2={x(ht)} y1={padT} y2={height - padB} stroke="var(--border-strong)" />
              {series
                .filter((s) => s.kind !== 'dots')
                .map((s) => {
                  const p = valueAt(s)
                  return p?.v != null ? (
                    <circle key={s.key} cx={x(p.t)} cy={y(p.v)} r={4} fill={s.color} stroke="var(--surface)" strokeWidth={2} />
                  ) : null
                })}
            </g>
          )}
        </svg>
      )}
      {legend && series.length > 1 && (
        <Legend className="mt-2">
          {series.map((s) => (
            <LegendItem key={s.key} color={s.color} label={s.label} kind={s.kind === 'dots' ? 'dot' : s.kind === 'area' ? 'rect' : 'line'} />
          ))}
          {refLine && <LegendItem color="var(--fg-2)" label={refLine.label} kind="line" />}
        </Legend>
      )}
    </div>
  )
}

// ----------------------------------------------------------------- columns

export interface Column {
  key: string
  label: string
  value: number
  part?: number
  title: string
}

/** Columns over categories (days, histogram bins); `part` is drawn at the base in red. */
export function Columns({
  items,
  height = 150,
  tick = (v: number) => String(v),
  caption,
  ariaLabel,
  marker,
  yMax,
}: {
  items: Column[]
  height?: number
  tick?: (v: number) => string
  caption: ReactNode
  ariaLabel: string
  /** A vertical reference at a fractional column position (e.g. p50 inside a histogram). */
  marker?: { at: number; label: string }
  yMax?: number
}) {
  const [box, W] = useWidth<HTMLDivElement>(640)
  const [hover, setHover] = useState<number | null>(null)
  const padL = 40
  const padR = 8
  const padT = 8
  const padB = 22
  const max = Math.max(0, ...items.map((c) => c.value))
  const ticks = yMax != null ? linearTicks(yMax).filter((t) => t <= yMax) : linearTicks(max || 1)
  const top = yMax ?? ticks[ticks.length - 1]
  const y = linear(0, top, height - padB, padT)
  const n = Math.max(1, items.length)
  const band = (W - padL - padR) / n
  const bw = Math.max(2, Math.min(24, band * 0.62))
  const every = Math.max(1, Math.ceil(n / Math.max(1, Math.floor((W - padL) / 52))))
  const h = hover != null ? items[hover] : null
  return (
    <div ref={box} className="min-w-0">
      <Readout caption={caption} value={h ? h.title : null} />
      <svg
        viewBox={`0 0 ${W} ${height}`}
        width={W}
        height={height}
        className="block max-w-full overflow-visible"
        role="img"
        aria-label={ariaLabel}
      >
        {ticks.map((t) => (
          <g key={t}>
            <line x1={padL} x2={W - padR} y1={y(t)} y2={y(t)} stroke="var(--grid)" />
            <text x={padL - 6} y={y(t) + 3.5} textAnchor="end" {...AXIS_TEXT}>
              {tick(t)}
            </text>
          </g>
        ))}
        {items.map((c, i) => {
          const cx = padL + i * band + band / 2
          const vh = Math.max(0, y(0) - y(Math.min(c.value, top)))
          const ph = c.part ? Math.max(1.5, y(0) - y(Math.min(c.part, top))) : 0
          const dim = hover != null && hover !== i
          return (
            <g
              key={c.key}
              tabIndex={0}
              className="outline-none"
              onPointerEnter={() => setHover(i)}
              onPointerLeave={() => setHover(null)}
              onFocus={() => setHover(i)}
              onBlur={() => setHover(null)}
              aria-label={c.title}
              role="img"
            >
              <rect x={padL + i * band} y={padT} width={band} height={height - padT - padB} fill="transparent" />
              {c.value > 0 && (
                <path
                  d={barPath(cx - bw / 2, y(0) - vh, bw, Math.max(0, vh - (ph ? ph + 1.5 : 0)))}
                  fill={hover === i ? 'var(--bar-strong)' : 'var(--bar)'}
                  opacity={dim ? 0.5 : 1}
                />
              )}
              {ph > 0 && <rect x={cx - bw / 2} y={y(0) - ph} width={bw} height={ph} fill="var(--fail)" opacity={dim ? 0.5 : 1} />}
              {i % every === 0 && (
                <text x={cx} y={height - 6} textAnchor="middle" {...AXIS_TEXT}>
                  {c.label}
                </text>
              )}
            </g>
          )
        })}
        {marker && (
          <g pointerEvents="none">
            <line
              x1={padL + marker.at * band}
              x2={padL + marker.at * band}
              y1={padT}
              y2={height - padB}
              stroke="var(--brand)"
              strokeWidth={1.5}
            />
            <text x={padL + marker.at * band + 4} y={padT + 9} fontSize={11} fill="var(--fg-2)">
              {marker.label}
            </text>
          </g>
        )}
        <line x1={padL} x2={W - padR} y1={y(0)} y2={y(0)} stroke="var(--border-strong)" />
      </svg>
    </div>
  )
}

// ----------------------------------------------------------------- strip plot (duration distributions)


export interface StripRow {
  key: string
  label: string
  sub?: string
  points: { v: number; kind: DotKind; failed?: boolean; title: string }[]
  p25?: number | null
  p50?: number | null
  p75?: number | null
  p95?: number | null
}

/**
 * One row per repo on a shared log duration axis: every run as a dot, the
 * interquartile band behind them, p50 as a strong tick and p95 as a thin one.
 */
export function StripChart({ rows, caption, ariaLabel }: { rows: StripRow[]; caption: ReactNode; ariaLabel: string }) {
  const [box, W] = useWidth<HTMLDivElement>(720)
  const [hover, setHover] = useState<string | null>(null)
  const narrow = W < 560
  const LW = narrow ? 112 : 172
  const VW = narrow ? 0 : 128
  const rowH = 34
  const padT = 4
  const axisH = 24
  const all = rows.flatMap((r) => r.points.map((p) => p.v))
  const [d0, d1] = durationDomain(all)
  const x = log(d0, d1, LW, W - VW - 10)
  const ticks = durationTicks(d0, d1)
  const H = padT + rows.length * rowH + axisH
  return (
    <div ref={box} className="min-w-0">
      <Readout caption={caption} value={hover} />
      <svg viewBox={`0 0 ${W} ${H}`} width={W} height={H} className="block max-w-full" role="img" aria-label={ariaLabel}>
        {ticks.map((t) => (
          <g key={t}>
            <line x1={x(t)} x2={x(t)} y1={padT} y2={H - axisH + 4} stroke="var(--grid)" />
            <text x={x(t)} y={H - 7} textAnchor="middle" {...AXIS_TEXT}>
              {durationTick(t)}
            </text>
          </g>
        ))}
        {rows.map((r, i) => {
          const cy = padT + i * rowH + rowH / 2
          const maxChars = narrow ? 14 : 22
          const label = r.label.length > maxChars ? `${r.label.slice(0, maxChars - 1)}…` : r.label
          return (
            <g key={r.key}>
              {i > 0 && <line x1={0} x2={W} y1={padT + i * rowH} y2={padT + i * rowH} stroke="var(--row)" />}
              <text x={0} y={cy + (r.sub ? -2 : 4)} fontSize={12.5} fill="var(--fg)">
                <title>{r.label}</title>
                {label}
              </text>
              {r.sub && (
                <text x={0} y={cy + 12} fontSize={11} fill="var(--subtle)">
                  {r.sub}
                </text>
              )}
              {r.p25 != null && r.p75 != null && (
                <rect
                  x={x(r.p25)}
                  y={cy - 6}
                  width={Math.max(2, x(r.p75) - x(r.p25))}
                  height={12}
                  rx={3}
                  fill="var(--track-strong)"
                  opacity={0.7}
                />
              )}
              {r.points.map((p, k) => (
                <circle
                  key={k}
                  cx={x(p.v)}
                  cy={cy + (((k * 7919) % 11) - 5) * 1.1}
                  r={3}
                  fill={p.failed ? 'var(--surface)' : DOT_COLOR[p.kind]}
                  stroke={p.failed ? 'var(--fail)' : 'var(--surface)'}
                  strokeWidth={p.failed ? 1.5 : 1}
                  onPointerEnter={() => setHover(p.title)}
                  onPointerLeave={() => setHover(null)}
                >
                  <title>{p.title}</title>
                </circle>
              ))}
              {r.p50 != null && <rect x={x(r.p50) - 1} y={cy - 9} width={2} height={18} rx={1} fill="var(--fg)" />}
              {r.p95 != null && <rect x={x(r.p95) - 0.75} y={cy - 7} width={1.5} height={14} fill="var(--muted)" />}
              {!narrow && (
                <text x={W} y={cy + 4} textAnchor="end" fontSize={12} fill="var(--fg-2)" style={{ fontVariantNumeric: 'tabular-nums' }}>
                  {r.p50 != null ? `${formatDuration(r.p50)}` : '-'}
                  <tspan fill="var(--subtle)">{r.p95 != null ? `  p95 ${formatDuration(r.p95)}` : ''}</tspan>
                </text>
              )}
            </g>
          )
        })}
      </svg>
    </div>
  )
}

// ----------------------------------------------------------------- dumbbell (two lanes per repo)

export interface DumbbellRow {
  key: string
  label: string
  a?: number | null
  b?: number | null
  note?: string
}

export function Dumbbell({
  rows,
  aLabel,
  bLabel,
  aColor = SERIES.gha,
  bColor = SERIES.wp,
  caption,
  ariaLabel,
}: {
  rows: DumbbellRow[]
  aLabel: string
  bLabel: string
  aColor?: string
  bColor?: string
  caption: ReactNode
  ariaLabel: string
}) {
  const [box, W] = useWidth<HTMLDivElement>(720)
  const [hover, setHover] = useState<number | null>(null)
  const narrow = W < 560
  const LW = narrow ? 112 : 172
  const VW = narrow ? 0 : 128
  const rowH = 30
  const axisH = 24
  const vals = rows.flatMap((r) => [r.a, r.b]).filter((v): v is number => v != null && v > 0)
  const [d0, d1] = durationDomain(vals)
  const x = log(d0, d1, LW, W - VW - 12)
  const ticks = durationTicks(d0, d1)
  const H = rows.length * rowH + axisH
  const h = hover != null ? rows[hover] : null
  const ratio = (r: DumbbellRow) => (r.a && r.b ? r.a / r.b : null)
  return (
    <div ref={box} className="min-w-0">
      <Readout
        caption={caption}
        value={
          h ? (
            <>
              {h.label}
              <span className="ml-3 font-normal text-muted">{aLabel}</span> {formatDuration(h.a)}
              <span className="ml-3 font-normal text-muted">{bLabel}</span> {formatDuration(h.b)}
            </>
          ) : null
        }
      />
      <svg viewBox={`0 0 ${W} ${H}`} width={W} height={H} className="block max-w-full" role="img" aria-label={ariaLabel}>
        {ticks.map((t) => (
          <g key={t}>
            <line x1={x(t)} x2={x(t)} y1={0} y2={H - axisH + 4} stroke="var(--grid)" />
            <text x={x(t)} y={H - 7} textAnchor="middle" {...AXIS_TEXT}>
              {durationTick(t)}
            </text>
          </g>
        ))}
        {rows.map((r, i) => {
          const cy = i * rowH + rowH / 2
          const maxChars = narrow ? 14 : 22
          const label = r.label.length > maxChars ? `${r.label.slice(0, maxChars - 1)}…` : r.label
          const k = ratio(r)
          return (
            <g
              key={r.key}
              tabIndex={0}
              className="outline-none"
              role="img"
              aria-label={`${r.label}: ${aLabel} ${formatDuration(r.a)}, ${bLabel} ${formatDuration(r.b)}`}
              onPointerEnter={() => setHover(i)}
              onPointerLeave={() => setHover(null)}
              onFocus={() => setHover(i)}
              onBlur={() => setHover(null)}
            >
              <rect x={0} y={cy - rowH / 2} width={W} height={rowH} fill={hover === i ? 'var(--hover)' : 'transparent'} />
              <text x={0} y={cy + 4} fontSize={12.5} fill="var(--fg)">
                <title>{r.label}</title>
                {label}
              </text>
              {r.a && r.b ? (
                <line x1={x(r.a)} x2={x(r.b)} y1={cy} y2={cy} stroke="var(--track-strong)" strokeWidth={2} />
              ) : null}
              {r.a ? <circle cx={x(r.a)} cy={cy} r={5} fill={aColor} stroke="var(--surface)" strokeWidth={2} /> : null}
              {r.b ? <circle cx={x(r.b)} cy={cy} r={5} fill={bColor} stroke="var(--surface)" strokeWidth={2} /> : null}
              {!narrow && (
                <text x={W} y={cy + 4} textAnchor="end" fontSize={12} fill="var(--fg-2)" style={{ fontVariantNumeric: 'tabular-nums' }}>
                  {k == null ? (r.note ?? '-') : k >= 1 ? `${k >= 10 ? Math.round(k) : k.toFixed(1)}× faster` : `${(1 / k).toFixed(1)}× slower`}
                </text>
              )}
            </g>
          )
        })}
      </svg>
      <Legend className="mt-2">
        <LegendItem color={aColor} label={aLabel} kind="dot" />
        <LegendItem color={bColor} label={bLabel} kind="dot" />
        <span className="text-subtle">log scale</span>
      </Legend>
    </div>
  )
}

// ----------------------------------------------------------------- bar list (ranked categories)

export interface BarItem {
  key: string
  label: ReactNode
  /** Full name when the label is shortened. */
  title?: string
  /** Quiet context after the label ("40 reviews"). */
  sub?: ReactNode
  value: number
  /** The value as text, always visible (no hover needed). */
  display: ReactNode
}

/**
 * Ranked categories as a list: label and value on one line, a thin bar from zero below.
 * One hue for every bar (nominal categories carry no order of their own); it wraps
 * instead of scrolling at any width.
 */
export function BarList({ items, ariaLabel, max }: { items: BarItem[]; ariaLabel: string; max?: number }) {
  const top = max ?? Math.max(0, ...items.map((i) => i.value))
  return (
    <ul className="space-y-3" aria-label={ariaLabel}>
      {items.map((it) => {
        const f = top > 0 ? Math.min(1, Math.max(0, it.value / top)) : 0
        return (
          <li key={it.key} className="min-w-0">
            <div className="flex min-w-0 items-baseline gap-3 text-[13px]">
              <span className="min-w-0 truncate text-fg" title={it.title}>
                {it.label}
                {it.sub && <span className="ml-2 text-[12px] text-subtle">{it.sub}</span>}
              </span>
              <span className="tabular ml-auto shrink-0 text-fg-2">{it.display}</span>
            </div>
            <div className="mt-1.5 h-1.5 w-full overflow-hidden rounded-full bg-track" aria-hidden>
              {f > 0 && <div className="h-full rounded-full bg-bar" style={{ width: `${Math.max(f * 100, 1)}%` }} />}
            </div>
          </li>
        )
      })}
    </ul>
  )
}
