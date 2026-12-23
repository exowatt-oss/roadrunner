/** Chart colours by role (CSS variables from index.css, light + dark). */

export const SERIES = {
  wp: 'var(--series-wp)',
  gha: 'var(--series-gha)',
  bar: 'var(--bar)',
  strong: 'var(--bar-strong)',
  fail: 'var(--fail)',
  brand: 'var(--brand)',
  muted: 'var(--track-strong)',
} as const

export type DotKind = 'cold' | 'warm' | 'cached' | 'ran' | 'other'

export const DOT_COLOR: Record<DotKind, string> = {
  cold: 'var(--brand)',
  warm: 'var(--bar)',
  ran: 'var(--bar)',
  cached: 'var(--track-strong)',
  other: 'var(--bar)',
}
