import { act, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { markRead, markUnread, parseMarks, pruneMarks, READ_MARKS_KEY, useReadMarks } from './readMarks'

const LIVE = ['red:1:9', 'red:2:4', 'blocked:3:7']

describe('read marks', () => {
  it('marks items read, pruned to what is still failing', () => {
    expect(markRead([], ['red:1:9'], LIVE)).toEqual(['red:1:9'])
    expect(markRead(['red:1:9'], ['red:1:9', 'blocked:3:7'], LIVE)).toEqual(['red:1:9', 'blocked:3:7'])
    // A key the server no longer reports is never stored.
    expect(markRead([], ['red:1:8'], LIVE)).toEqual([])
  })

  it('marks items unread again', () => {
    expect(markUnread(['red:1:9', 'red:2:4'], ['red:1:9'], LIVE)).toEqual(['red:2:4'])
    expect(markUnread(['red:2:4'], ['red:1:9'], LIVE)).toEqual(['red:2:4'])
  })

  it('marks all read', () => {
    expect(markRead(['red:2:4'], LIVE, LIVE)).toEqual(['red:2:4', 'red:1:9', 'blocked:3:7'])
  })

  it('prunes marks of builds that went green or were superseded by a newer failure', () => {
    // red:1:8 was read; repo 1 has since failed again as #9, so the old mark goes and #9 is unread.
    expect(pruneMarks(['red:1:8', 'red:2:4', 'red:2:4', 'gone:5'], LIVE)).toEqual(['red:2:4'])
    expect(markRead(['red:1:8', 'old:1'], ['red:2:4'], LIVE)).toEqual(['red:2:4'])
    expect(pruneMarks(['red:1:9'], [])).toEqual([])
  })

  it('reads the stored array defensively', () => {
    expect(parseMarks(null)).toEqual([])
    expect(parseMarks('not json')).toEqual([])
    expect(parseMarks('{"a":1}')).toEqual([])
    expect(parseMarks('["red:1:9", 3, "red:1:9", null]')).toEqual(['red:1:9'])
  })
})

/** jsdom's storage is shadowed by Node's own (unconfigured) localStorage on newer Nodes; use a plain one. */
function memoryStorage(): Storage {
  const m = new Map<string, string>()
  return {
    get length() {
      return m.size
    },
    clear: () => m.clear(),
    getItem: (k) => m.get(k) ?? null,
    key: (i) => [...m.keys()][i] ?? null,
    removeItem: (k) => void m.delete(k),
    setItem: (k, v) => void m.set(k, String(v)),
  }
}

describe('useReadMarks', () => {
  beforeEach(() => {
    vi.stubGlobal('localStorage', memoryStorage())
  })
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('persists under one key, prunes on save, and updates every caller at once', () => {
    localStorage.setItem('roadrunner-theme', 'dark')
    localStorage.setItem(READ_MARKS_KEY, JSON.stringify(['red:9:1']))
    const a = renderHook(() => useReadMarks(LIVE))
    const b = renderHook(() => useReadMarks(LIVE))
    expect(a.result.current.read.has('red:9:1')).toBe(true) // stale until the next save

    act(() => a.result.current.markRead(['red:1:9']))
    expect(JSON.parse(localStorage.getItem(READ_MARKS_KEY) ?? '')).toEqual(['red:1:9'])
    expect(b.result.current.read.has('red:1:9')).toBe(true)

    act(() => b.result.current.markAllRead())
    expect([...a.result.current.read].sort()).toEqual([...LIVE].sort())

    act(() => a.result.current.markUnread(['red:2:4']))
    expect(b.result.current.read.has('red:2:4')).toBe(false)
    expect(b.result.current.read.size).toBe(2)

    expect(localStorage.getItem('roadrunner-theme')).toBe('dark')
    expect(localStorage.length).toBe(2)
  })
})
