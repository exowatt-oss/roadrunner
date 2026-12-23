import { describe, expect, it } from 'vitest'

import { deployVerdict, kindOf, liveProgress, monogram, repoHue, ribbonParts, triggerText, vsTypical } from './runs'

describe('runs', () => {
  it('falls back to the event when the backend sent no kind', () => {
    expect(kindOf({ kind: 'deploy', event: 'push' })).toBe('deploy')
    expect(kindOf({ event: 'pull_request' })).toBe('pr')
    expect(kindOf({ event: 'manual' })).toBe('manual')
    expect(kindOf({ event: 'push' })).toBe('push')
  })

  it('makes short, distinct monograms', () => {
    expect(monogram('acme-apps/web-app')).toBe('WA')
    expect(monogram('acme-apps/agent-core')).toBe('AC')
    expect(monogram('acme-org/inventory-sync')).toBe('IS')
    expect(monogram('acme-org/compliance-app')).toBe('CA')
    expect(monogram('acme-org/p3x')).toBe('P3')
    expect(monogram('acme-org/QA')).toBe('QA')
    expect(monogram('acme-org/reports')).toBe('Re')
    const hues = ['web-app', 'agent-core', 'inventory-sync', 'api-service', 'demo-repo', 'reports', 'inventory-management', 'compliance-app', 'qa', 'legal-tracker', 'docs-site'].map(repoHue)
    expect(new Set(hues).size).toBe(hues.length)
  })

  it('compares with p50 in words', () => {
    expect(vsTypical(140, 100)).toBe('40s slower than p50')
    expect(vsTypical(70, 100)).toBe('30s faster than p50')
    expect(vsTypical(102, 100)).toBe('about typical')
    expect(vsTypical(400, 100)).toBe('5m 0s slower than p50')
    expect(vsTypical(null, 100)).toBeNull()
  })

  it('never claims a live run is done', () => {
    expect(liveProgress(50, 100)).toBe(0.5)
    expect(liveProgress(500, 100)).toBe(0.97)
    expect(liveProgress(5, null)).toBeNull()
  })

  it('splits a run into queue, CI and deploy', () => {
    expect(ribbonParts({ queue_s: 3, ci_s: 40, deploy_s: 90, duration_s: 133 }).map((p) => p.key)).toEqual(['queue', 'ci', 'deploy'])
    expect(ribbonParts({ duration_s: 50 })).toEqual([{ key: 'ci', seconds: 50 }])
  })

  it('says what the deploy step decided', () => {
    expect(deployVerdict('deployed', { event: 'push', status: 'success' }, 'ecr-ssm')?.text).toBe('Deployed via ECR + SSM')
    expect(deployVerdict('off', { event: 'push', status: 'success' })?.tone).toBe('plain')
    expect(deployVerdict(null, { event: 'pull_request', status: 'success' })?.text).toBe('PR checks never deploy')
    expect(triggerText({ trigger: 'watcher', event: 'manual' })).toMatch(/outage watcher/i)
    expect(triggerText({ trigger: 'webhook', event: 'pull_request', author: 'r' })).toBe('Webhook · pull request by r')
  })
})
