import { describe, expect, it } from 'vitest'
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query'

import { QueryErrors } from './QueryErrors'

function Page({ fn, qk = 'fleet' }: { fn: () => Promise<string>; qk?: string }) {
  const q = useQuery({ queryKey: [qk], queryFn: fn, retry: false })
  return <div>{q.data ?? 'skeleton'}</div>
}

function setup(children: React.ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <QueryClientProvider client={client}>
      {children}
      <QueryErrors />
    </QueryClientProvider>,
  )
  return client
}

describe('QueryErrors', () => {
  it('replaces an endless skeleton with an error and a working Retry', async () => {
    let calls = 0
    const fn = () => {
      calls += 1
      return calls === 1 ? Promise.reject(new Error('Request timed out after 30 s')) : Promise.resolve('fleet table')
    }
    setup(<Page fn={fn} />)
    expect(await screen.findByRole('alert')).toHaveTextContent("Couldn't load this page's data")
    expect(screen.getByRole('alert')).toHaveTextContent('Request timed out after 30 s')
    fireEvent.click(screen.getByRole('button', { name: /retry/i }))
    expect(await screen.findByText('fleet table')).toBeInTheDocument()
    await waitFor(() => expect(screen.queryByRole('alert')).not.toBeInTheDocument())
    expect(calls).toBe(2)
  })

  it('stays quiet when a refetch fails but the page still has data', async () => {
    let calls = 0
    const fn = () => {
      calls += 1
      return calls === 1 ? Promise.resolve('old data') : Promise.reject(new Error('boom'))
    }
    const client = setup(<Page fn={fn} />)
    expect(await screen.findByText('old data')).toBeInTheDocument()
    await act(() => client.refetchQueries({ queryKey: ['fleet'] }).catch(() => {}))
    await waitFor(() => expect(calls).toBe(2))
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('ignores the auth probe, which RequireAuth handles', async () => {
    setup(<Page qk="me" fn={() => Promise.reject(new Error('down'))} />)
    await new Promise((r) => setTimeout(r, 20))
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })
})
