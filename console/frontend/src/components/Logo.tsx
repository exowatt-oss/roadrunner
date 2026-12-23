import { cn } from '@/lib/format'

/**
 * The Roadrunner mark: a running bird with its crest swept back, on a dark tile.
 * Inline SVG so the console ships no image assets for its identity.
 */
export function RoadrunnerMark({ className, title = 'Roadrunner' }: { className?: string; title?: string }) {
  return (
    <svg viewBox="0 0 32 32" role="img" aria-label={title} className={cn('shrink-0', className)}>
      <rect width="32" height="32" rx="7" fill="#1d1f24" />
      {/* speed lines */}
      <path d="M4 13h5M3 17h6M5 21h4" stroke="#8c8f96" strokeWidth="1.6" strokeLinecap="round" />
      {/* body, tail and head */}
      <path
        d="M10.5 20.5c2.2-4.2 6-6.4 10.2-6.6l2.4-3.1c.5-.7 1.5-.9 2.2-.4l2.2 1.5-2.9.6-1.2 2.4c.3 3.7-2.4 6.6-6.6 7.1l-6.3.7z"
        fill="#f4f4f5"
      />
      {/* crest */}
      <path d="M24 10.2l-1.4-3.4 2.6 2.4z" fill="#f4f4f5" />
      {/* legs */}
      <path d="M15.5 22.3l-2.2 4.2M18.2 21.8l1.6 4.5" stroke="#f4f4f5" strokeWidth="1.5" strokeLinecap="round" />
      {/* eye */}
      <circle cx="24.6" cy="11.6" r=".7" fill="#1d1f24" />
    </svg>
  )
}
