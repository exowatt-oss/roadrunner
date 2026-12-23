/**
 * "Read" marks for the Now page's failing builds, per browser: one localStorage key holding a
 * JSON array of item keys (`red:<repo>:<run>`, `blocked:<repo>:<run>`). Every save keeps only
 * the keys still in the current failing list, so the array never outgrows what the server
 * reports. A red line's key carries its run number, so a newer failure comes back unread.
 */
import { useMemo, useSyncExternalStore } from 'react'

export const READ_MARKS_KEY = 'roadrunner.failing.read'

/** The stored array, tolerant of anything a person (or an old build) left in the key. */
export function parseMarks(raw: string | null | undefined): string[] {
  if (!raw) return []
  try {
    const v: unknown = JSON.parse(raw)
    return Array.isArray(v) ? [...new Set(v.filter((k): k is string => typeof k === 'string'))] : []
  } catch {
    return []
  }
}

/** Keep only marks for items that are still failing. */
export function pruneMarks(marks: readonly string[], live: readonly string[]): string[] {
  const keep = new Set(live)
  return [...new Set(marks)].filter((k) => keep.has(k))
}

/** Mark `keys` read (mark-all = every live key), pruned to the live list. */
export function markRead(marks: readonly string[], keys: readonly string[], live: readonly string[]): string[] {
  return pruneMarks([...marks, ...keys], live)
}

/** Mark `keys` unread again, pruned to the live list. */
export function markUnread(marks: readonly string[], keys: readonly string[], live: readonly string[]): string[] {
  const drop = new Set(keys)
  return pruneMarks(marks.filter((k) => !drop.has(k)), live)
}

// ----------------------------------------------------------------- store

const listeners = new Set<() => void>()
/** Set once localStorage refuses a write (private mode, quota): the marks then live for this page only. */
let fallback: string | undefined

function readRaw(): string | null {
  if (fallback !== undefined) return fallback
  try {
    return localStorage.getItem(READ_MARKS_KEY)
  } catch {
    return null
  }
}

function save(marks: string[]) {
  const v = JSON.stringify(marks)
  try {
    localStorage.setItem(READ_MARKS_KEY, v)
    fallback = undefined
  } catch {
    fallback = v
  }
  listeners.forEach((l) => l())
}

function subscribe(onChange: () => void) {
  listeners.add(onChange)
  // Another tab marked something read.
  const onStorage = (e: StorageEvent) => {
    if (e.key === READ_MARKS_KEY || e.key === null) onChange()
  }
  window.addEventListener('storage', onStorage)
  return () => {
    listeners.delete(onChange)
    window.removeEventListener('storage', onStorage)
  }
}

export interface ReadMarks {
  read: ReadonlySet<string>
  markRead: (keys: readonly string[]) => void
  markUnread: (keys: readonly string[]) => void
  markAllRead: () => void
}

/** The read set for the current failing list, and the actions that change it (shared live by every caller). */
export function useReadMarks(live: readonly string[]): ReadMarks {
  const raw = useSyncExternalStore(subscribe, readRaw, () => null)
  return useMemo(
    () => ({
      read: new Set(parseMarks(raw)),
      markRead: (keys) => save(markRead(parseMarks(readRaw()), keys, live)),
      markUnread: (keys) => save(markUnread(parseMarks(readRaw()), keys, live)),
      markAllRead: () => save(markRead(parseMarks(readRaw()), live, live)),
    }),
    [raw, live],
  )
}
