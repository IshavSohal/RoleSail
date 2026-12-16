import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { api, notificationsKey } from '../api'
import { tailoringActive } from '../jobs/jobViewState'
import type { DashboardNotification } from '../types'

const dismissedKey = 'rolesailDismissedNotifications'
const toastLimit = 3

export interface NotificationToast {
  id: string
  notification?: DashboardNotification
  /** Set instead of `notification` when too many arrive at once to show individually. */
  summary?: number
}

export type NotificationFeed = ReturnType<typeof useNotificationFeed>

export function useNotificationFeed() {
  const queryClient = useQueryClient()
  const query = useQuery({ queryKey: notificationsKey, queryFn: api.notifications, refetchInterval: 30_000 })
  const tailoring = useQuery({
    queryKey: ['tailoring-status'],
    queryFn: api.tailoringStatus,
    refetchInterval: ({ state }) => tailoringActive(state.data) ? 1_000 : false,
  })
  const [dismissed, setDismissed] = useState<string[]>(readDismissed)
  const [toasts, setToasts] = useState<NotificationToast[]>([])
  const all = query.data?.items
  const items = useMemo(() => (all ?? []).filter((item) => !dismissed.includes(item.id)), [all, dismissed])

  // Dashboard tailoring finishes between regular polls; refresh as soon as the queue records a result.
  const finishedTailoring = tailoring.data ? tailoring.data.recent[0]?.id ?? '' : undefined
  const lastFinishedTailoring = useRef(finishedTailoring)
  useEffect(() => {
    if (lastFinishedTailoring.current !== undefined && finishedTailoring !== lastFinishedTailoring.current) {
      void queryClient.invalidateQueries({ queryKey: notificationsKey })
    }
    lastFinishedTailoring.current = finishedTailoring
  }, [finishedTailoring, queryClient])

  // The first response is the baseline: only entries that appear while the dashboard is open pop up.
  const knownIds = useRef<Set<string> | null>(null)
  useEffect(() => {
    if (!all) return
    const previous = knownIds.current
    knownIds.current = new Set(all.map((item) => item.id))
    if (!previous) return
    const fresh = all.filter((item) => !previous.has(item.id) && !dismissed.includes(item.id)).reverse()
    if (!fresh.length) return
    const next = fresh.length > toastLimit
      ? [{ id: `summary:${fresh.map((item) => item.id).join('|')}`, summary: fresh.length }]
      : fresh.map((notification) => ({ id: notification.id, notification }))
    setToasts((current) => [...current.filter((toast) => !next.some((item) => item.id === toast.id)), ...next].slice(-toastLimit))
  }, [all, dismissed])

  const closeToast = useCallback((id: string) => setToasts((current) => current.filter((toast) => toast.id !== id)), [])

  const dismiss = (ids: string[]) => {
    const present = new Set((all ?? []).map((item) => item.id))
    const next = [...new Set([...dismissed.filter((id) => present.has(id)), ...ids])]
    localStorage.setItem(dismissedKey, JSON.stringify(next))
    setDismissed(next)
    setToasts((current) => current.filter((toast) => !ids.includes(toast.id)))
  }

  return { items, isPending: query.isPending, isError: query.isError, toasts, closeToast, dismiss }
}

function readDismissed(): string[] {
  try {
    const saved: unknown = JSON.parse(localStorage.getItem(dismissedKey) ?? '[]')
    return Array.isArray(saved) ? saved.filter((id): id is string => typeof id === 'string') : []
  } catch {
    return []
  }
}
