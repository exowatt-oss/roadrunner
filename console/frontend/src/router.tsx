import { lazy, Suspense, useEffect, type ComponentType, type ReactNode } from 'react'
import { Navigate, Outlet, createBrowserRouter, useParams, useRouteError } from 'react-router-dom'

import App from '@/App'
import { RoadrunnerMark } from '@/components/Logo'
import { Skeleton } from '@/components/ui'
import { useAuth } from '@/lib/auth'
import { isChunkLoadError } from '@/lib/chunkReload'
import { pageLoader, type PageKey, type PageModule } from '@/lib/pages'
import { NowPage } from '@/pages/Now'

// Every page but Now loads on demand, so the first paint ships only the shell and the landing
// page. Loaders live in lib/pages (shared with the sidebar's prefetch) and reload the tab once
// if a deploy has removed the chunk.
const page = <K extends PageKey, N extends keyof PageModule<K>>(key: K, name: N) =>
  // eslint-disable-next-line @typescript-eslint/no-explicit-any -- route pages take optional props only
  lazy(() => pageLoader(key)().then((m) => ({ default: m[name] as ComponentType<any> })))
const ComparePage = page('compare', 'ComparePage')
const EnginePage = page('engine', 'EnginePage')
const FleetPage = page('fleet', 'FleetPage')
const LanesPage = page('lanes', 'LanesPage')
const OutagePage = page('outage', 'OutagePage')
const RepoPage = page('repo', 'RepoPage')
const ReposPage = page('repos', 'ReposPage')
const RunsPage = page('runs', 'RunsPage')
const RunStoryPage = page('runStory', 'RunStoryPage')
const TimingPage = page('timing', 'TimingPage')

function Lazy({ children }: { children: ReactNode }) {
  return (
    <Suspense
      fallback={
        <div className="space-y-4 px-4 py-6 sm:px-6" aria-busy="true">
          <Skeleton className="h-10 w-48" />
          <Skeleton className="h-28 w-full" />
          <Skeleton className="h-64 w-full" />
        </div>
      }
    >
      {children}
    </Suspense>
  )
}

// One-shot guard so a failed re-auth can't loop the browser through the sign-in page.
const SSO_RETRY_KEY = 'roadrunner_sign_in_retry'

/** The operator's sign-in entry point (ROADRUNNER_SIGN_IN_URL); `rd` returns here after login. */
function withReturn(url: string): string {
  const sep = url.includes('?') ? '&' : '?'
  return `${url}${sep}rd=${encodeURIComponent(window.location.href)}`
}

function Card({ children }: { children: ReactNode }) {
  return (
    <div className="flex w-full max-w-sm flex-col items-center gap-3 rounded-xl border border-border bg-surface p-8 text-center shadow-pop">
      <RoadrunnerMark className="mb-1 h-9 w-9" />
      {children}
    </div>
  )
}

const primaryBtn =
  'mt-2 inline-flex h-8 items-center rounded-md bg-brand px-4 text-[13px] font-medium text-white transition-colors hover:bg-brand/90'

function FullScreen({ children }: { children: ReactNode }) {
  return (
    <div className="flex min-h-screen items-center justify-center bg-canvas px-4">
      {children}
    </div>
  )
}

/**
 * Auth gate. In `forwarded` auth mode an authenticating proxy (oauth2-proxy or similar) sits in
 * front of the console, so by the time React mounts the user is normally signed in. In `none`
 * mode every request is the local operator. This wrapper handles the transient states:
 *
 *  - `isLoading`: `/api/auth/me` still in flight (first paint), a skeleton.
 *  - clean 401 (`user === null`, no error): the proxy session expired. When the console has a
 *    sign-in URL (ROADRUNNER_SIGN_IN_URL, sent in the 401 body) bounce through it once, guarded
 *    by a sessionStorage key so a still-failing sign-in falls back to a manual card instead of
 *    looping. A bare reload would not help: the proxy would replay the same dead session.
 *  - `isError`: a non-401 failure (network, 500, backend down). Offer a manual retry.
 *
 * There is no in-app `/login` route: sign-in lives at the proxy.
 * Exported for the reauth-loop regression test (`router.test.tsx`).
 */
export function RequireAuth() {
  const { user, signInUrl, isLoading, isError, error, refetch } = useAuth()
  // Only treat "no user" as "needs login" when the /api/auth/me call completed cleanly.
  const needsLogin = !isLoading && !isError && !user
  const alreadyRetried = typeof window !== 'undefined' && !!sessionStorage.getItem(SSO_RETRY_KEY)
  const canBounce = needsLogin && !alreadyRetried && !!signInUrl

  useEffect(() => {
    if (user) {
      sessionStorage.removeItem(SSO_RETRY_KEY)
      return
    }
    if (canBounce && signInUrl) {
      sessionStorage.setItem(SSO_RETRY_KEY, '1')
      window.location.replace(withReturn(signInUrl))
    }
  }, [user, canBounce, signInUrl])

  if (isLoading || canBounce) {
    return (
      <FullScreen>
        <Skeleton className="h-24 w-64" />
      </FullScreen>
    )
  }

  if (isError) {
    // The backend is unreachable or returning non-401 errors: a sign-in bounce would not fix it.
    const message = error instanceof Error ? error.message : 'Unknown error'
    return (
      <FullScreen>
        <Card>
          <h1 className="text-[17px] font-semibold tracking-[-0.01em] text-fg">Unable to reach backend</h1>
          <p className="text-[13px] text-muted">
            The app couldn't load your session. This is usually transient.
            <br />
            <span className="text-xs">({message})</span>
          </p>
          <button type="button" className={primaryBtn} onClick={() => refetch()}>
            Retry
          </button>
        </Card>
      </FullScreen>
    )
  }

  if (needsLogin) {
    return (
      <FullScreen>
        <Card>
          <h1 className="text-[17px] font-semibold tracking-[-0.01em] text-fg">Sign-in required</h1>
          {signInUrl ? (
            <>
              <p className="text-[13px] text-muted">Your session needs a refresh. Sign in to continue.</p>
              <a className={primaryBtn} href={withReturn(signInUrl)}>
                Sign in
              </a>
            </>
          ) : (
            <p className="text-[13px] text-muted">
              The console runs behind an authenticating proxy, and this request reached it without an identity.
              Open the console through the proxy's address.
            </p>
          )}
        </Card>
      </FullScreen>
    )
  }

  return <Outlet />
}

/** Old `/pipelines/:repoId` links → the repository page. */
function RepoRedirect() {
  const { repoId } = useParams()
  return <Navigate to={`/repos/${repoId ?? ''}`} replace />
}

/**
 * Route error element. A chunk that failed to load after the one automatic reload (a deploy
 * mid-navigation, an expired proxy session on the asset request) gets a "new version" card; any
 * other error still offers a reload, which is what fixes most of them.
 */
export function RouteError() {
  const error = useRouteError()
  const chunk = isChunkLoadError(error)
  return (
    <FullScreen>
      <Card>
        <h1 className="text-[17px] font-semibold tracking-[-0.01em] text-fg">
          {chunk ? 'The console was updated' : 'Something went wrong'}
        </h1>
        <p className="text-[13px] text-muted">
          {chunk
            ? 'This tab is running an older version, and the page you opened is no longer on the server. Reload to get the new version.'
            : 'This page failed to render. Reloading usually fixes it.'}
        </p>
        <button type="button" className={primaryBtn} onClick={() => window.location.reload()}>
          Reload
        </button>
        <a className="text-[12px] text-muted underline" href="/">
          Return to the app
        </a>
      </Card>
    </FullScreen>
  )
}

export const router = createBrowserRouter([
  {
    element: <RequireAuth />,
    errorElement: <RouteError />,
    children: [
      {
        element: <App />,
        children: [
          { path: '/', element: <NowPage /> },
          { path: '/runs', element: <Lazy><RunsPage /></Lazy> },
          { path: '/repos', element: <Lazy><ReposPage /></Lazy> },
          { path: '/repos/:repoId', element: <Lazy><RepoPage /></Lazy> },
          { path: '/outage', element: <Lazy><OutagePage /></Lazy> },
          { path: '/pipelines', element: <Navigate to="/runs" replace /> },
          { path: '/pipelines/:repoId', element: <RepoRedirect /> },
          { path: '/pipelines/:repoId/:number', element: <Lazy><RunStoryPage /></Lazy> },
          { path: '/fleet', element: <Lazy><FleetPage /></Lazy> },
          { path: '/timing', element: <Lazy><TimingPage /></Lazy> },
          { path: '/lanes', element: <Lazy><LanesPage /></Lazy> },
          { path: '/engine', element: <Lazy><EnginePage /></Lazy> },
          { path: '/vs-actions', element: <Lazy><ComparePage /></Lazy> },
          // Stale / unknown paths (e.g. the old /login) bounce to the app
          // root instead of react-router's default "404 Not Found" error
          // page.
          { path: '*', element: <Navigate to="/" replace /> },
        ],
      },
    ],
  },
])
