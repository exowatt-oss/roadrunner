import type { EngineHost } from '@/api/engines'
import { formatRelative } from '@/lib/format'

/** OOM badge: the VM's kernel OOM kills over 7 days where exported (they survive an engine
 *  restart), else the engine container's own counter since it started. */
export function oomBadge(h: EngineHost, now: number = Date.now()): { count: number; window: string | null; title: string } {
  const engine = `OOM kills inside the engine container since it started: ${h.oom_kills ?? 0}`
  if (h.vm_oom_kills_7d != null) {
    const last = h.last_oom_kill ? `; last ${formatRelative(new Date(h.last_oom_kill * 1000).toISOString(), now)}` : ''
    return {
      count: h.vm_oom_kills_7d,
      window: '7d',
      title: `Kernel OOM kills on this VM in the last 7 days (${h.vm_oom_kills_24h ?? 0} in 24 h${last}). ${engine}.`,
    }
  }
  return { count: h.oom_kills ?? 0, window: null, title: `${engine}.` }
}
