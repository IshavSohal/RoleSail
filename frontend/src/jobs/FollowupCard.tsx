import { useEffect, useState } from 'react'
import { useMutation } from '@tanstack/react-query'
import type { useDraftAutosave } from './useDraftAutosave'
import { api } from '../api'
import type { FollowupAction, OutreachFollowup } from '../types'

const statusText: Record<OutreachFollowup['status'], string> = {
  waiting_to_send: 'Waiting for original send',
  waiting_for_reply: 'Waiting for reply',
  ready: 'Follow-up ready',
  drafting: 'Creating Gmail draft…',
  sending: 'Sending follow-up…',
  drafted: 'Gmail draft created',
  sent: 'Follow-up sent',
  replied: 'Reply received',
  stopped: 'Follow-up closed',
  skipped: 'Follow-up skipped',
  unavailable: 'Tracking unavailable',
  uncertain_draft: 'Gmail draft needs verification',
  uncertain_send: 'Send needs verification',
}

function timestamp(value: string) {
  return new Date(value).toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' })
}

export function FollowupCard({ id, name, email, followup, account, selected, autosave, refresh }: {
  id: string
  name: string
  email?: string
  followup: OutreachFollowup
  account?: string | null
  selected: boolean
  autosave: ReturnType<typeof useDraftAutosave>
  refresh: () => Promise<void>
}) {
  const [open, setOpen] = useState(selected)
  const body = followup.body_text ?? ''
  const available = account === followup.gmail_account_email
  const action = useMutation({
    scope: autosave.scope,
    mutationFn: (action: FollowupAction) => api.reviewFollowup({
      recipient_id: id,
      action,
      body_text: body.trim(),
      confirmed_account: account ?? undefined,
      confirmed: action === 'send' || action === 'reset',
    }),
    onSettled: refresh,
  })

  useEffect(() => {
    if (selected) setOpen(true)
  }, [selected])

  function submit(name: FollowupAction) {
    autosave.flush()
    action.mutate(name)
  }

  function send() {
    if (window.confirm(`Send this follow-up to ${email ?? name} from ${account} now?`)) submit('send')
  }

  const ready = followup.status === 'ready'
  const uncertain = followup.status === 'uncertain_draft' || followup.status === 'uncertain_send'
  const gmailThread = followup.thread_id
    ? `https://mail.google.com/mail/?authuser=${encodeURIComponent(followup.gmail_account_email)}#all/${encodeURIComponent(followup.thread_id)}`
    : undefined

  return (
    <section className="followup-card" aria-label={`Follow-up for ${name}`}>
      <div className="section-heading">
        <strong>{statusText[followup.status]}</strong>
        {gmailThread && <a href={gmailThread} target="_blank" rel="noreferrer">Open in Gmail</a>}
      </div>
      <ul className="outreach-timeline">
        {followup.original_sent_at && <li>Original sent <time dateTime={followup.original_sent_at}>{timestamp(followup.original_sent_at)}</time></li>}
        {followup.status === 'waiting_for_reply' && followup.due_at && <li>Follow-up due <time dateTime={followup.due_at}>{timestamp(followup.due_at)}</time></li>}
        {followup.exported_at && <li>Gmail draft created <time dateTime={followup.exported_at}>{timestamp(followup.exported_at)}</time></li>}
        {followup.sent_at && <li>Follow-up sent <time dateTime={followup.sent_at}>{timestamp(followup.sent_at)}</time></li>}
        {followup.replied_at && <li>Response detected <time dateTime={followup.replied_at}>{timestamp(followup.replied_at)}</time></li>}
      </ul>
      {ready && !open && <button className="button primary" onClick={() => setOpen(true)}>Review follow-up</button>}
      {ready && open && (
        <>
          <label className="field">Follow-up message
            <textarea rows={5} maxLength={4000} value={body} disabled={action.isPending} onChange={(event) => autosave.change({ recipient_id: id, followup: true, body_text: event.target.value })} />
          </label>
          {!available && <p className="muted">Reconnect {followup.gmail_account_email} with Gmail follow-ups enabled to deliver this message.</p>}
          <div className="button-row wrap">
            <button className="button primary" disabled={action.isPending || !available || !body.trim()} onClick={send}>Send now</button>
            <button className="button" disabled={action.isPending || !available || !body.trim()} onClick={() => submit('create_draft')}>Create Gmail draft</button>
            <button className="button subtle" disabled={action.isPending} onClick={() => submit('skip')}>Skip follow-up</button>
          </div>
        </>
      )}
      {uncertain && available && (
        <button className="button" disabled={action.isPending} onClick={() => {
          if (window.confirm('Check Gmail Sent and Drafts. Confirm only if you found no matching follow-up.')) submit('reset')
        }}>I checked Gmail</button>
      )}
      {followup.error && <p className="callout warning" role="status">{followup.error}</p>}
      {action.error && action.error.message !== followup.error && <p className="callout error" role="alert">{action.error.message}</p>}
    </section>
  )
}
