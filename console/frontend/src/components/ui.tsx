import { createContext, useContext, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { ArrowUpRight, ChevronRight, Menu, PlugZap, RefreshCw, TriangleAlert } from 'lucide-react'

import type { Problem, UpstreamStatus } from '@/api/types'
import { cn, formatAbsolute, formatRelative } from '@/lib/format'

/** Shell → page bridge: lets a page's header open the mobile nav drawer. */
export const ShellContext = createContext<{ openNav: () => void }>({ openNav: () => {} })

export interface Crumb {
  label: ReactNode
  to?: string
}

/**
 * The sticky bar at the top of every page: crumbs (or the page title) on the
 * left, page actions on the right. A short subtitle sits beside the title on
 * wide screens; the bar wraps instead of overflowing on narrow ones.
 */
export function PageHeader({
  title,
  subtitle,
  actions,
  crumbs,
}: {
  title: ReactNode
  subtitle?: ReactNode
  actions?: ReactNode
  crumbs?: Crumb[]
}) {
  const { openNav } = useContext(ShellContext)
  return (
    <header className="sticky top-0 z-20 flex min-h-12 flex-wrap items-center gap-x-4 gap-y-2 border-b border-border bg-panel px-3 py-2 sm:px-5 lg:px-6">
      <div className="flex min-w-0 flex-[1_1_14rem] items-center gap-2">
        <button
          type="button"
          onClick={openNav}
          className="-ml-1 inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-md text-muted transition-colors hover:bg-hover hover:text-fg lg:hidden"
          aria-label="Open navigation"
        >
          <Menu className="h-4 w-4" aria-hidden />
        </button>
        {crumbs?.length ? (
          <nav aria-label="Breadcrumb" className="flex min-w-0 items-center gap-1 text-[13px]">
            {crumbs.map((c, i) => (
              <span key={i} className="flex min-w-0 items-center gap-1">
                {i > 0 && <ChevronRight className="h-3.5 w-3.5 shrink-0 text-subtle" aria-hidden />}
                {c.to ? (
                  <Link to={c.to} className="truncate text-muted transition-colors hover:text-fg">
                    {c.label}
                  </Link>
                ) : (
                  <span className="truncate font-medium text-fg">{c.label}</span>
                )}
              </span>
            ))}
          </nav>
        ) : (
          <div className="flex min-w-0 items-baseline gap-3">
            <h1 className="shrink-0 text-[14px] font-semibold tracking-[-0.01em] text-fg">{title}</h1>
            {subtitle && <p className="hidden min-w-0 truncate text-[13px] text-muted md:block">{subtitle}</p>}
          </div>
        )}
      </div>
      {actions && <div className="flex flex-wrap items-center gap-2">{actions}</div>}
    </header>
  )
}

/** Page content column under the header. */
export function PageBody({ children, className }: { children: ReactNode; className?: string }) {
  return (
    <div className={cn('mx-auto w-full max-w-[1600px] min-w-0 px-3 py-5 sm:px-5 lg:px-6 lg:py-6', className)}>
      {children}
    </div>
  )
}

export function Panel({
  title,
  aside,
  children,
  className,
  bodyClassName,
  id,
}: {
  title?: ReactNode
  aside?: ReactNode
  children: ReactNode
  className?: string
  bodyClassName?: string
  id?: string
}) {
  return (
    <section
      id={id}
      className={cn('min-w-0 rounded-[10px] border border-border bg-surface shadow-card', className)}
      aria-label={typeof title === 'string' ? title : undefined}
    >
      {(title || aside) && (
        <header className="flex min-h-11 flex-wrap items-center justify-between gap-x-4 gap-y-1 border-b border-border px-4 py-2">
          {title && <h2 className="text-[13px] font-semibold text-fg">{title}</h2>}
          {aside && <div className="flex flex-wrap items-center gap-3 text-[12px] text-muted">{aside}</div>}
        </header>
      )}
      <div className={cn('min-w-0', bodyClassName)}>{children}</div>
    </section>
  )
}

/** A single number with a label, the KPI/stat form. */
export function Stat({
  label,
  value,
  hint,
  className,
  tone,
}: {
  label: ReactNode
  value: ReactNode
  hint?: ReactNode
  className?: string
  /** Text colour for the value when it carries state (e.g. failures > 0). */
  tone?: string
}) {
  return (
    <div className={cn('min-w-0', className)}>
      <div className="text-[12px] text-muted">{label}</div>
      <div className={cn('tabular mt-1 text-[22px] leading-7 font-semibold tracking-[-0.02em]', tone ?? 'text-fg')}>
        {value}
      </div>
      {/* hints wrap rather than truncate: four stats share a narrow card */}
      {hint && <div className="mt-1 text-[12px] leading-4 text-pretty text-subtle">{hint}</div>}
    </div>
  )
}

export function Time({ iso, now }: { iso?: string | null; now?: number }) {
  if (!iso) return <span className="text-subtle">-</span>
  return (
    <time dateTime={iso} title={formatAbsolute(iso)} className="tabular whitespace-nowrap">
      {formatRelative(iso, now)}
    </time>
  )
}

export function ExtLink({
  href,
  children,
  className,
  title,
}: {
  href?: string | null
  children: ReactNode
  className?: string
  title?: string
}) {
  if (!href) return <span className={className}>{children}</span>
  return (
    <a
      href={href}
      target="_blank"
      rel="noreferrer"
      title={title}
      className={cn(
        'group/ext inline-flex min-w-0 items-center gap-0.5 text-fg underline-offset-2 hover:underline',
        className,
      )}
    >
      {children}
      <ArrowUpRight
        className="h-3 w-3 shrink-0 text-subtle transition-colors group-hover/ext:text-fg"
        aria-hidden
      />
    </a>
  )
}

export function Skeleton({ className }: { className?: string }) {
  return <div className={cn('shimmer rounded-md', className)} aria-hidden />
}

export function Button({
  children,
  onClick,
  active,
  className,
  title,
  disabled,
  variant = 'default',
  href,
}: {
  children: ReactNode
  onClick?: () => void
  active?: boolean
  className?: string
  title?: string
  disabled?: boolean
  variant?: 'default' | 'primary' | 'ghost' | 'danger'
  /** External link styled as a button. */
  href?: string | null
}) {
  const cls = cn(
    'inline-flex h-7 items-center gap-1.5 rounded-md px-2.5 text-[12px] font-medium whitespace-nowrap transition-[background-color,border-color,color] duration-100 disabled:pointer-events-none disabled:opacity-50',
    variant === 'primary'
      ? 'bg-brand text-white hover:bg-brand/90'
      : variant === 'danger'
        ? 'bg-fail text-white hover:bg-fail/90'
        : variant === 'ghost'
          ? 'text-muted hover:bg-hover hover:text-fg'
          : active
            ? 'border border-border-strong bg-selected text-fg'
            : 'border border-border bg-surface text-fg-2 shadow-card hover:border-border-strong hover:text-fg',
    className,
  )
  if (href) {
    return (
      <a href={href} target="_blank" rel="noreferrer" title={title} className={cls}>
        {children}
      </a>
    )
  }
  return (
    <button type="button" onClick={onClick} title={title} disabled={disabled} aria-pressed={active} className={cls}>
      {children}
    </button>
  )
}

/** A compact single-choice control (time range, override mode). */
export function Segmented<T extends string | number>({
  value,
  options,
  onChange,
  label,
  disabled,
  className,
}: {
  value: T
  options: { value: T; label: ReactNode; title?: string }[]
  onChange: (v: T) => void
  label: string
  disabled?: boolean
  className?: string
}) {
  return (
    <div role="radiogroup" aria-label={label} className={cn('inline-flex rounded-[7px] bg-selected p-0.5', className)}>
      {options.map((o) => {
        const on = o.value === value
        return (
          <button
            key={String(o.value)}
            type="button"
            role="radio"
            aria-checked={on}
            title={o.title}
            disabled={disabled}
            onClick={() => !on && onChange(o.value)}
            className={cn(
              'inline-flex h-6 items-center rounded-[5px] px-2.5 text-[12px] font-medium whitespace-nowrap transition-[background-color,color,box-shadow] duration-100 disabled:opacity-60',
              on ? 'bg-surface text-fg shadow-[0_1px_2px_rgb(0_0_0/0.12)]' : 'text-muted hover:text-fg',
            )}
          >
            {o.label}
          </button>
        )
      })}
    </div>
  )
}

/** Small neutral label (event kind, lane, count). */
export function Tag({ children, className, title }: { children: ReactNode; className?: string; title?: string }) {
  return (
    <span
      title={title}
      className={cn(
        'inline-flex h-5 items-center gap-1 rounded-[5px] border border-border px-1.5 text-[11px] font-medium whitespace-nowrap text-muted',
        className,
      )}
    >
      {children}
    </span>
  )
}

/** The honest empty/not-connected/error state for an upstream-backed panel. */
export function UpstreamNotice({
  upstream,
  problem,
  onRetry,
  compact = false,
  title,
}: {
  upstream?: UpstreamStatus | null
  problem?: Problem | null
  onRetry?: () => void
  compact?: boolean
  /** Overrides the "Can't reach …" heading for the error state. */
  title?: ReactNode
}) {
  const unconfigured = upstream?.state === 'unconfigured' || problem?.reason === 'unconfigured'
  const label = upstream?.label ?? problem?.upstream ?? 'Upstream'
  const Icon = unconfigured ? PlugZap : TriangleAlert
  return (
    <div className={cn('flex items-start gap-3', compact ? 'p-4' : 'px-6 py-10')}>
      <span
        className={cn(
          'flex h-8 w-8 shrink-0 items-center justify-center rounded-lg',
          unconfigured ? 'bg-selected text-muted' : 'bg-warn-soft text-warn-ink',
        )}
      >
        <Icon className="h-4 w-4" aria-hidden />
      </span>
      <div className="min-w-0 text-[13px]">
        <div className="font-semibold text-fg">
          {unconfigured ? `${label} isn't connected yet` : (title ?? `Can't reach ${label}`)}
        </div>
        <p className="mt-1 break-words text-muted">
          {unconfigured
            ? 'This view will fill in as soon as the backend is wired up. '
            : (problem?.detail ?? upstream?.detail ?? 'The upstream returned an error.')}
          {unconfigured && upstream?.env_hint?.length ? (
            <>
              Runtime config:{' '}
              {upstream.env_hint.map((e, i) => (
                <span key={e}>
                  {i > 0 && ', '}
                  <code className="mono rounded bg-selected px-1 text-[12px]">{e}</code>
                </span>
              ))}
              .
            </>
          ) : null}
        </p>
        {!unconfigured && onRetry && (
          <div className="mt-3">
            <Button onClick={onRetry}>
              <RefreshCw className="h-3.5 w-3.5" aria-hidden />
              Retry
            </Button>
          </div>
        )}
      </div>
    </div>
  )
}

export function Empty({ children, className }: { children: ReactNode; className?: string }) {
  return <div className={cn('px-4 py-10 text-center text-[13px] text-muted', className)}>{children}</div>
}

/** Label/value grid used in detail panels. */
export function Meta({ children, className }: { children: ReactNode; className?: string }) {
  return (
    <dl className={cn('grid grid-cols-[minmax(88px,auto)_minmax(0,1fr)] gap-x-4 gap-y-2 text-[13px]', className)}>
      {children}
    </dl>
  )
}

export function MetaRow({ label, children }: { label: ReactNode; children: ReactNode }) {
  return (
    <>
      <dt className="text-muted">{label}</dt>
      <dd className="min-w-0 break-words text-fg">{children}</dd>
    </>
  )
}
