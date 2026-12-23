/** Charts for a repository page: every run over time, and the deploy rail. */
import { useMemo, useState } from 'react'
import { useNavigate } from 'react-router-dom'

import type { DeployEvent, RunPoint } from '@/api/console'
import { cn, formatDuration } from '@/lib/format'
import { durationDomain, durationTick, durationTicks, linear, log, timeTicks } from '@/lib/scales'
import { KIND } from '@/lib/runs'
import { useWidth } from '@/lib/useWidth'

const AXIS = { fontSize: 11, fill: 'var(--subtle)', style: { fontVariantNumeric: 'tabular-nums' } } as const
const FAILED = new Set(['failure', 'error', 'killed'])

function median(xs: number[]): number | null {
  if (!xs.length) return null
  const s = [...xs].sort((a, b) => a - b)
  const m = Math.floor(s.length / 2)
  return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2
}

/**
 * Every finished run as a mark: x = when, y = how long (log scale, so a 20 s
 * cached run and a 6 min cold build both read). PR checks are rings, main-line
 * CI filled ink, deploys orange, failures red crosses. Dashed lines = p50 per class.
 */
export function RunScatter({ repoId, points, t0, t1, height = 220 }: { repoId: number; points: RunPoint[]; t0: number; t1: number; height?: number }) {
  const [box, W] = useWidth<HTMLDivElement>(640)
  const [hover, setHover] = useState<RunPoint | null>(null)
  const nav = useNavigate()
  const padL = 40
  const padR = 12
  const padT = 10
  const padB = 22
  const [d0, d1] = durationDomain(points.map((p) => p.duration_s))
  const x = linear(t0, t1, padL, W - padR)
  const y = log(d0, d1, height - padB, padT)
  const yt = durationTicks(d0, d1, 5)
  const xt = timeTicks(t0, t1, W - padL - padR)
  const p50 = useMemo(() => {
    const ok = points.filter((p) => p.status === 'success')
    return {
      pr: median(ok.filter((p) => p.cls === 'pr').map((p) => p.duration_s)),
      main: median(ok.filter((p) => p.cls === 'main').map((p) => p.duration_s)),
      deploy: median(ok.filter((p) => p.cls === 'deploy').map((p) => p.duration_s)),
    }
  }, [points])

  const mark = (p: RunPoint) => {
    const cx = x(Date.parse(p.at))
    const cy = y(p.duration_s)
    const on = hover?.number === p.number
    const r = on ? 5 : 3.5
    if (FAILED.has(p.status))
      return (
        <g stroke="var(--fail)" strokeWidth={on ? 2.25 : 1.75} strokeLinecap="round">
          <line x1={cx - r} y1={cy - r} x2={cx + r} y2={cy + r} />
          <line x1={cx - r} y1={cy + r} x2={cx + r} y2={cy - r} />
        </g>
      )
    if (p.cls === 'deploy') return <circle cx={cx} cy={cy} r={r + 0.5} fill="var(--shipped)" stroke="var(--surface)" strokeWidth={1.5} />
    if (p.cls === 'pr') return <circle cx={cx} cy={cy} r={r} fill="var(--surface)" stroke="var(--bar)" strokeWidth={1.6} />
    return <circle cx={cx} cy={cy} r={r} fill="var(--bar-strong)" stroke="var(--surface)" strokeWidth={1.25} opacity={0.85} />
  }

  return (
    <div ref={box} className="min-w-0">
      <div className="mb-2 flex min-h-5 flex-wrap items-center gap-x-4 gap-y-1 text-[12px] text-muted">
        {hover ? (
          <span className="tabular text-fg-2">
            <span className="text-fg">#{hover.number}</span> · {KIND[hover.kind]?.label ?? hover.kind} · {formatDuration(hover.duration_s)}
            {hover.ci_state && <span className="text-subtle"> · {hover.ci_state}</span>}
            <span className="text-subtle"> · {new Date(hover.at).toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })}</span>
          </span>
        ) : (
          <>
            <Key kind="pr" label={`PR checks${p50.pr ? ` · p50 ${formatDuration(p50.pr)}` : ''}`} />
            <Key kind="main" label={`Push / manual${p50.main ? ` · p50 ${formatDuration(p50.main)}` : ''}`} />
            <Key kind="deploy" label={`Deployed${p50.deploy ? ` · p50 ${formatDuration(p50.deploy)}` : ''}`} />
            <Key kind="fail" label="Failed" />
          </>
        )}
      </div>
      {!points.length ? (
        <div className="flex items-center justify-center rounded-md border border-dashed border-border text-[12px] text-muted" style={{ height }}>
          No finished runs in this range.
        </div>
      ) : (
        <svg viewBox={`0 0 ${W} ${height}`} width={W} height={height} className="block max-w-full" role="img" aria-label={`${points.length} runs by duration over time`} onPointerLeave={() => setHover(null)}>
          {yt.map((t) => (
            <g key={t}>
              <line x1={padL} x2={W - padR} y1={y(t)} y2={y(t)} stroke="var(--grid)" />
              <text x={padL - 6} y={y(t) + 3.5} textAnchor="end" {...AXIS}>
                {durationTick(t)}
              </text>
            </g>
          ))}
          {xt.map((k) => (
            <text key={k.t} x={x(k.t)} y={height - 6} textAnchor="middle" {...AXIS}>
              {k.label}
            </text>
          ))}
          <line x1={padL} x2={W - padR} y1={height - padB} y2={height - padB} stroke="var(--border-strong)" />
          {(['pr', 'main'] as const).map((c) =>
            p50[c] != null ? (
              <line key={c} x1={padL} x2={W - padR} y1={y(p50[c]!)} y2={y(p50[c]!)} stroke={c === 'pr' ? 'var(--bar)' : 'var(--bar-strong)'} strokeDasharray="3 4" strokeWidth={1} opacity={0.7} />
            ) : null,
          )}
          {points.map((p) => (
            <g
              key={p.number}
              className="cursor-pointer"
              onPointerEnter={() => setHover(p)}
              onClick={() => nav(`/pipelines/${repoId}/${p.number}`)}
            >
              <circle cx={x(Date.parse(p.at))} cy={y(p.duration_s)} r={9} fill="transparent" />
              {mark(p)}
            </g>
          ))}
        </svg>
      )}
    </div>
  )
}

function Key({ kind, label }: { kind: 'pr' | 'main' | 'deploy' | 'fail'; label: string }) {
  return (
    <span className="inline-flex items-center gap-1.5">
      <svg width="10" height="10" aria-hidden>
        {kind === 'fail' ? (
          <g stroke="var(--fail)" strokeWidth={1.6} strokeLinecap="round">
            <line x1="2" y1="2" x2="8" y2="8" />
            <line x1="2" y1="8" x2="8" y2="2" />
          </g>
        ) : kind === 'pr' ? (
          <circle cx="5" cy="5" r="3.5" fill="var(--surface)" stroke="var(--bar)" strokeWidth={1.6} />
        ) : (
          <circle cx="5" cy="5" r="4" fill={kind === 'deploy' ? 'var(--shipped)' : 'var(--bar-strong)'} />
        )}
      </svg>
      {label}
    </span>
  )
}

/** Production deploys over the window: GitHub Actions above the line, the Roadrunner lane below. */
export function DeployRail({ events, t0, t1 }: { events: DeployEvent[]; t0: number; t1: number }) {
  const [box, W] = useWidth<HTMLDivElement>(560)
  const [hover, setHover] = useState<DeployEvent | null>(null)
  const padL = 8
  const padR = 8
  const H = 64
  const x = linear(t0, t1, padL, W - padR)
  const xt = timeTicks(t0, t1, W - padL - padR)
  return (
    <div ref={box} className="min-w-0">
      <svg viewBox={`0 0 ${W} ${H + 18}`} width={W} height={H + 18} className="block max-w-full" role="img" aria-label={`${events.length} deploys`} onPointerLeave={() => setHover(null)}>
        <text x={padL} y={11} {...AXIS}>
          GitHub Actions
        </text>
        <text x={padL} y={H - 2} {...AXIS}>
          Roadrunner
        </text>
        <line x1={padL} x2={W - padR} y1={H / 2 + 4} y2={H / 2 + 4} stroke="var(--border-strong)" />
        {xt.map((k) => (
          <g key={k.t}>
            <line x1={x(k.t)} x2={x(k.t)} y1={H / 2} y2={H / 2 + 8} stroke="var(--border-strong)" />
            <text x={x(k.t)} y={H + 14} textAnchor="middle" {...AXIS}>
              {k.label}
            </text>
          </g>
        ))}
        {events.map((e, i) => {
          const cx = x(Date.parse(e.at))
          const gha = e.lane === 'github-actions'
          const cy = gha ? H / 2 - 9 : H / 2 + 17
          const fill = e.outcome === 'failed' ? 'var(--fail)' : e.outcome === 'deployed' ? (gha ? 'var(--bar-strong)' : 'var(--shipped)') : 'var(--idle)'
          const on = hover === e
          return (
            <g key={i} onPointerEnter={() => setHover(e)} className="cursor-default">
              <line x1={cx} x2={cx} y1={H / 2 + 4} y2={cy} stroke={fill} strokeWidth={1} opacity={0.5} />
              {gha ? (
                <rect x={cx - (on ? 5 : 4)} y={cy - (on ? 5 : 4)} width={on ? 10 : 8} height={on ? 10 : 8} rx={1.5} fill={fill} stroke="var(--surface)" strokeWidth={1.25} transform={`rotate(45 ${cx} ${cy})`} />
              ) : (
                <circle cx={cx} cy={cy} r={on ? 6 : 5} fill={fill} stroke="var(--surface)" strokeWidth={1.5} />
              )}
              <circle cx={cx} cy={cy} r={10} fill="transparent" />
            </g>
          )
        })}
      </svg>
      <div className={cn('tabular mt-1 min-h-5 text-[12px] text-muted', !hover && 'text-subtle')}>
        {hover
          ? `${hover.lane === 'github-actions' ? `GitHub Actions${hover.workflow ? ` · ${hover.workflow}` : ''}` : `Roadrunner #${hover.number}`} · ${hover.outcome} · ${formatDuration(hover.duration_s)} · ${new Date(hover.at).toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })}`
          : 'Hover a mark for details'}
      </div>
    </div>
  )
}
