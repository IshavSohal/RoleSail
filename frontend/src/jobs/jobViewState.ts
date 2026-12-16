import type { Job, JobBucket, TailoringStatus } from '../types'

export const buckets: Array<{ key: JobBucket; label: string }> = [
  { key: 'jobs', label: 'Jobs' },
  { key: 'tailored', label: 'Tailored' },
  { key: 'needs_drafts', label: 'Needs drafts' },
  { key: 'drafts_done', label: 'Done' },
  { key: 'followups_ready', label: 'Follow-ups ready' },
]

export const detailTabs = ['details', 'match', 'resume', 'report', 'outreach'] as const
export type DetailTab = typeof detailTabs[number]

export function matchesBucket(job: Job, bucket: JobBucket): boolean {
  if (bucket === 'followups_ready') return Boolean(job.outreach_summary?.followups_ready)
  return bucket === 'needs_drafts' || bucket === 'drafts_done'
    ? job.applied_tab === bucket
    : !job.applied && (bucket === 'tailored' ? job.has_tailored : !job.has_tailored)
}

export function hasReadyDrafts(job: Job): boolean {
  const summary = job.outreach_summary
  if (summary?.drafts_ready !== undefined) return summary.drafts_ready > 0
  if (job.applied_tab !== 'needs_drafts') return false
  return Boolean(summary && (summary.review_required || summary.ready > 0))
}

export function matchesScore(job: Job, score: string): boolean {
  return score === 'all' || job.score === Number(score)
}

export function validBucket(value: string | null): JobBucket {
  return buckets.some((bucket) => bucket.key === value) ? value as JobBucket : 'jobs'
}

export function validTab(value: string | null): DetailTab {
  return detailTabs.includes(value as DetailTab) ? value as DetailTab : 'details'
}

export function tailoringActive(status?: TailoringStatus): boolean {
  return status?.status === 'running' || Boolean(status?.queued.length)
}

export function getInboxWidth(): number {
  const current = localStorage.getItem('rolesailJobInboxWidth')
  const legacy = localStorage.getItem('applypilotJobInboxWidth')
  if (!current && legacy) localStorage.setItem('rolesailJobInboxWidth', legacy)
  const saved = current ?? legacy
  if (saved === null) return 340
  const value = Number(saved)
  return Number.isFinite(value) ? Math.max(260, Math.min(600, value)) : 340
}
