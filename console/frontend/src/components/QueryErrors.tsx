import { useSyncExternalStore } from 'react'
import { useQueryClient, type Query, type QueryClient } from '@tanstack/react-query'
import { RefreshCw, TriangleAlert } from 'lucide-react'

import { Button } from '@/components/ui'

/**
 * A query the page is waiting on that failed before it ever had data. Most pages render
 * `isLoading || !data ? <Skeleton/> : …`, so a query like that leaves its page on a skeleton
 * forever. Queries that still hold data from an earlier success keep showing it, and the auth
 * probe has its own card, so neither counts here.
 */
function isBlockingError(q: Query): boolean {
  return q.state.status === 'error' && q.state.data === undefined && q.getObserversCount() > 0 && q.queryKey[0] !== 'me'
}

function blocking(client: QueryClient): Query[] {
  return client.getQueryCache().findAll({ predicate: isBlockingError })
}

/**
 * Shell-wide "couldn't load" notice with Retry, shown at the bottom of the page area whenever a
 * query on the current page has failed with nothing to show (an outage, a timeout, the edge's
 * 502 mid-deploy). It replaces the endless skeleton with an honest error on every page.
 */
export function QueryErrors() {
  const client = useQueryClient()
  const cache = client.getQueryCache()
  // A stable string snapshot, so useSyncExternalStore only re-renders on a real change.
  const snapshot = useSyncExternalStore(
    (cb) => cache.subscribe(cb),
    () =>
      blocking(client)
        .map((q) => `${q.queryHash}\u0000${q.state.error instanceof Error ? q.state.error.message : 'Request failed'}`)
        .join('\u0001'),
  )
  if (!snapshot) return null
  const failures = snapshot.split('\u0001').map((s) => s.split('\u0000')[1])
  const messages = [...new Set(failures)]
  const retry = () => {
    void client.refetchQueries({ predicate: isBlockingError })
  }
  return (
    <div className="pointer-events-none sticky bottom-3 z-30 flex justify-center px-4">
      <div
        role="alert"
        className="pointer-events-auto flex max-w-xl min-w-0 items-start gap-3 rounded-[10px] border border-border bg-surface px-4 py-3 shadow-pop"
      >
        <span className="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg bg-warn-soft text-warn-ink">
          <TriangleAlert className="h-4 w-4" aria-hidden />
        </span>
        <div className="min-w-0 flex-1 text-[13px]">
          <div className="font-semibold text-fg">
            {failures.length === 1 ? "Couldn't load this page's data" : `Couldn't load ${failures.length} of this page's requests`}
          </div>
          <p className="mt-0.5 truncate text-muted" title={messages.join(' · ')}>
            {messages.join(' · ')}
          </p>
        </div>
        <Button onClick={retry} className="shrink-0">
          <RefreshCw className="h-3.5 w-3.5" aria-hidden />
          Retry
        </Button>
      </div>
    </div>
  )
}
