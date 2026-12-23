import { describe, expect, it } from 'vitest'

import { describeStatus } from './status'

describe('describeStatus', () => {
  it('maps every system’s vocabulary onto a tone + label', () => {
    expect(describeStatus('success')).toEqual({ tone: 'ok', label: 'Success' })
    expect(describeStatus('failure').tone).toBe('fail')
    expect(describeStatus('cancelled').label).toBe('Canceled')
    expect(describeStatus('busy').tone).toBe('run')
    expect(describeStatus('unconfigured').label).toBe('Not connected')
    expect(describeStatus('weird')).toEqual({ tone: 'idle', label: 'Weird' })
    expect(describeStatus(null).label).toBe('Unknown')
  })
})
