/** Every repository on Roadrunner, as cards: identity, health, speed, recent runs. */
import type { CSSProperties } from 'react'
import { Link } from 'react-router-dom'

import { useFleetNow, type RepoTile } from '@/api/console'
import { RecentStrip, RepoGlyph, TargetChip } from '@/components/run'
import { StatusIcon } from '@/components/status'
import { PageBody, PageHeader, Skeleton } from '@/components/ui'
import { cn, formatDuration, formatPercent, formatRelative } from '@/lib/format'
import { repoShort } from '@/lib/runs'
import { useNow } from '@/lib/useNow'
import { LaneBadge } from '@/pages/Now'

const HEALTH = {
  healthy: { label: 'Healthy', cls: 'text-ok-ink', dot: 'bg-ok' },
  flaky: { label: 'Flaky', cls: 'text-warn-ink', dot: 'bg-warn' },
  failing: { label: 'Main red', cls: 'text-fail-ink', dot: 'bg-fail' },
  idle: { label: 'Idle', cls: 'text-subtle', dot: 'bg-idle' },
}

export function ReposPage() {
  const q = useFleetNow()
  const now = useNow(5_000)
  const tiles = q.data?.repos ?? []
  return (
    <>
      <PageHeader title="Repositories" subtitle="Everything on Roadrunner" actions={<LaneBadge />} />
      <PageBody className="page-in">
        {!q.data ? (
          <div className="grid gap-4 sm:grid-cols-2 2xl:grid-cols-3">
            {Array.from({ length: 6 }, (_, i) => (
              <Skeleton key={i} className="h-[168px] rounded-[12px]" />
            ))}
          </div>
        ) : (
          <div className="grid gap-4 sm:grid-cols-2 2xl:grid-cols-3">
            {tiles.map((t, i) => (
              <RepoCard key={t.repo.id} t={t} now={now} style={{ '--i': i } as CSSProperties} />
            ))}
          </div>
        )}
      </PageBody>
    </>
  )
}

function RepoCard({ t, now, style }: { t: RepoTile; now: number; style?: CSSProperties }) {
  const h = HEALTH[t.health.state] ?? HEALTH.idle
  const last = t.repo.last_pipeline
  return (
    <Link
      to={`/repos/${t.repo.id}`}
      style={style}
      className="rise-in group flex min-w-0 flex-col rounded-[12px] border border-border bg-surface p-4 shadow-card transition-[border-color,box-shadow,transform] duration-150 hover:-translate-y-px hover:border-border-strong hover:shadow-pop"
    >
      <div className="flex min-w-0 items-start gap-3">
        <RepoGlyph repo={t.repo.full_name} size="lg" />
        <div className="min-w-0 flex-1">
          <div className="text-[11.5px] text-subtle">{t.repo.owner ?? t.repo.full_name.split('/')[0]}</div>
          <div className="truncate text-[15px] font-semibold tracking-[-0.01em] text-fg">{repoShort(t.repo.full_name)}</div>
        </div>
        <TargetChip target={t.repo.target} />
      </div>
      <div className="mt-3 flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-[12px] text-muted">
        <span className={cn('h-1.5 w-1.5 rounded-full', h.dot)} aria-hidden />
        <span className={h.cls}>{h.label}</span>
        <span className="text-subtle">·</span>
        <span className="tabular">{formatPercent(t.health.success_rate_7d)} 7d</span>
        {t.switch === 'on' && <span className="rounded-[4px] bg-warn-soft px-1.5 text-[11px] font-medium text-warn-ink">switch on</span>}
      </div>
      <div className="mt-4 flex min-w-0 items-end justify-between gap-4">
        <dl className="grid grid-cols-2 gap-x-5">
          <div>
            <dt className="text-[11.5px] text-muted">CI p50</dt>
            <dd className="tabular text-[17px] font-semibold tracking-[-0.01em] text-fg">{formatDuration(t.ci_p50)}</dd>
          </div>
          <div>
            <dt className="flex items-center gap-1.5 text-[11.5px] text-muted">
              <span className="h-1.5 w-1.5 rounded-full bg-shipped" aria-hidden />
              Deploy p50
            </dt>
            <dd className={cn('tabular text-[17px] font-semibold tracking-[-0.01em]', t.deploy_p50 ? 'text-fg' : 'text-subtle')}>{formatDuration(t.deploy_p50)}</dd>
          </div>
        </dl>
        <RecentStrip runs={t.strip} height={34} />
      </div>
      <div className="mt-3 flex min-w-0 items-center gap-2 border-t border-border pt-3 text-[12px] text-muted">
        {last ? (
          <>
            <StatusIcon status={last.status} className="h-3.5 w-3.5" quietOk />
            <span className="min-w-0 flex-1 truncate text-fg-2">{last.message || `#${last.number}`}</span>
            <span className="tabular shrink-0 text-subtle">{formatRelative(last.finished ?? last.created, now)}</span>
          </>
        ) : (
          <span>No runs yet</span>
        )}
      </div>
    </Link>
  )
}
