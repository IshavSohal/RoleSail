import { useCallback, useEffect, useRef, useState } from 'react'
import { useMutation, useMutationState, useQueryClient } from '@tanstack/react-query'
import { api } from '../api'
import type { DraftEdit, OutreachRecipient, OutreachResponse } from '../types'

function applyEdit(recipient: OutreachRecipient, edit?: DraftEdit): OutreachRecipient {
  if (!edit) return recipient
  if (edit.followup) {
    return recipient.followup?.status === 'ready'
      ? { ...recipient, followup: { ...recipient.followup, body_text: edit.body_text } }
      : recipient
  }
  return ['ready', 'needs_edit', 'failed'].includes(recipient.status)
    ? { ...recipient, subject: edit.subject, body_text: edit.body_text }
    : recipient
}

export function useDraftAutosave(jobUrl: string) {
  const client = useQueryClient()
  const mutationKey = ['save-outreach', jobUrl]
  const scope = { id: JSON.stringify(mutationKey) }
  const { mutate } = useMutation({
    mutationKey,
    // Keep writes ordered even when the job is closed and immediately reopened.
    scope,
    mutationFn: api.saveOutreachDraft,
    onSuccess: async (_, edit) => {
      const queryKey = ['outreach', jobUrl]
      await client.cancelQueries({ queryKey })
      client.setQueryData<OutreachResponse>(queryKey, (data) => data && ({
        ...data,
        batch: {
          ...data.batch,
          recipients: data.batch.recipients.map((r) => r.id === edit.recipient_id ? applyEdit(r, edit) : r),
        },
      }))
    },
  })
  const writes = useMutationState({
    filters: { mutationKey },
    select: ({ state }) => ({ edit: state.variables as DraftEdit, status: state.status, error: state.error }),
  })
  const latest = new Map(writes.map((write) => [write.edit.recipient_id, write]))
  const [typing, setTyping] = useState<Record<string, DraftEdit>>({})
  const pending = useRef(new Map<string, DraftEdit>())

  const flush = useCallback(() => {
    if (!pending.current.size) return
    for (const edit of pending.current.values()) mutate(edit)
    pending.current.clear()
    setTyping({})
  }, [mutate])

  useEffect(() => {
    window.addEventListener('pagehide', flush)
    return () => {
      window.removeEventListener('pagehide', flush)
      flush()
    }
  }, [flush])

  useEffect(() => {
    if (!Object.keys(typing).length) return
    const timer = window.setTimeout(flush, 350)
    return () => window.clearTimeout(timer)
  }, [typing, flush])

  function change(edit: DraftEdit) {
    pending.current.set(edit.recipient_id, edit)
    setTyping((current) => ({ ...current, [edit.recipient_id]: edit }))
  }

  function draft(recipient: OutreachRecipient) {
    const write = latest.get(recipient.id)
    return applyEdit(recipient, typing[recipient.id] ?? (write?.status === 'success' ? undefined : write?.edit))
  }

  const active = [...latest.values()].filter(({ edit }) => !typing[edit.recipient_id])
  const failures = active.filter(({ status }) => status === 'error')
  const saving = Object.keys(typing).length > 0 || active.some(({ status }) => status === 'pending')
  return { draft, change, saving, failures, scope, flush, retry: () => failures.forEach(({ edit }) => mutate(edit)) }
}
