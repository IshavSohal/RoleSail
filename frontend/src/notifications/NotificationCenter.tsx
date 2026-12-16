import { useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import type { DashboardNotification } from '../types'
import type { NotificationFeed, NotificationToast } from './useNotificationFeed'

const toastDuration = 8_000

export function NotificationBell({ feed }: { feed: NotificationFeed }) {
  const [open, setOpen] = useState(false)
  const container = useRef<HTMLDivElement>(null)
  const button = useRef<HTMLButtonElement>(null)
  const count = feed.items.length
  const tailored = feed.items.filter((item) => item.kind === 'tailored')

  useEffect(() => {
    if (!open) return
    const closeOutside = (event: MouseEvent) => {
      if (!container.current?.contains(event.target as Node)) setOpen(false)
    }
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return
      setOpen(false)
      button.current?.focus()
    }
    document.addEventListener('mousedown', closeOutside)
    window.addEventListener('keydown', closeOnEscape)
    return () => {
      document.removeEventListener('mousedown', closeOutside)
      window.removeEventListener('keydown', closeOnEscape)
    }
  }, [open])

  return (
    <div className="notification-center" ref={container}>
      <button ref={button} className="bell-button" onClick={() => setOpen((current) => !current)}
        aria-label={count ? `Notifications, ${count} new` : 'Notifications'} aria-expanded={open} aria-controls="notification-menu">
        <BellIcon />
        {count > 0 && <span className="notification-count" aria-hidden="true">{count > 99 ? '99+' : count}</span>}
      </button>
      {open && (
        <section id="notification-menu" className="notification-menu" aria-label="Notifications">
          <header>
            <h2>Notifications</h2>
            {tailored.length > 0 && <button className="text-button" onClick={() => feed.dismiss(tailored.map((item) => item.id))}>Clear tailored</button>}
          </header>
          {feed.isError && <p className="callout error" role="alert">Could not refresh notifications.</p>}
          {feed.isPending ? <p className="notification-empty">Loading notifications…</p>
            : !count ? <p className="notification-empty">You’re all caught up.</p>
              : (
                <ul>
                  {feed.items.map((item) => (
                    <li key={item.id} className={`notification-entry ${item.kind}`}>
                      <NotificationLink item={item} onOpen={() => {
                        setOpen(false)
                        if (item.kind === 'tailored') feed.dismiss([item.id])
                      }} />
                      {item.kind === 'tailored' && <button className="icon-button" onClick={() => feed.dismiss([item.id])} aria-label={`Dismiss ${describe(item).title}`}>×</button>}
                    </li>
                  ))}
                </ul>
              )}
        </section>
      )}
    </div>
  )
}

export function NotificationToasts({ feed }: { feed: NotificationFeed }) {
  return (
    <section className="toast-stack" aria-label="New notifications" aria-live="polite">
      {feed.toasts.map((toast) => <ToastCard key={toast.id} toast={toast} feed={feed} />)}
    </section>
  )
}

function ToastCard({ toast, feed }: { toast: NotificationToast; feed: NotificationFeed }) {
  const [paused, setPaused] = useState(false)
  const { closeToast } = feed
  useEffect(() => {
    if (paused) return
    const timer = window.setTimeout(() => closeToast(toast.id), toastDuration)
    return () => window.clearTimeout(timer)
  }, [closeToast, paused, toast.id])
  const item = toast.notification

  return (
    <div className={`toast notification-entry ${item?.kind ?? 'summary'}`}
      onMouseEnter={() => setPaused(true)} onMouseLeave={() => setPaused(false)}
      onFocus={() => setPaused(true)} onBlur={() => setPaused(false)}>
      {item
        ? <NotificationLink item={item} onOpen={() => item.kind === 'tailored' ? feed.dismiss([item.id]) : closeToast(toast.id)} />
        : <div className="notification-link"><strong>{toast.summary} new notifications</strong><span>Open the bell at the top of the screen to review them.</span></div>}
      <button className="icon-button" onClick={() => closeToast(toast.id)} aria-label="Close notification">×</button>
    </div>
  )
}

function NotificationLink({ item, onOpen }: { item: DashboardNotification; onOpen: () => void }) {
  const { title, detail, href } = describe(item)
  return (
    <Link className="notification-link" to={href} onClick={onOpen}>
      <strong>{title}</strong>
      <span>{detail}</span>
      <time dateTime={item.created_at}>{timeAgo(item.created_at)}</time>
    </Link>
  )
}

function describe(item: DashboardNotification): { title: string; detail: string; href: string } {
  const role = `${item.job_title} at ${item.company}`
  if (item.kind === 'tailored') {
    return item.count > 1
      ? { title: `${item.count} resumes tailored`, detail: `${role} and ${plural(item.count - 1, 'more job', 'more jobs')}`, href: '/?bucket=tailored' }
      : { title: 'Resume tailored', detail: role, href: `/?${new URLSearchParams({ job: item.job_url, bucket: 'tailored', tab: 'resume' })}` }
  }
  const followup = item.kind === 'followups'
  const href = `/?${new URLSearchParams({
    job: item.job_url, bucket: item.applied_tab, tab: 'outreach', recipient: item.recipient_id, review: followup ? 'follow-up' : 'draft',
  })}`
  const messages = followup ? plural(item.count, 'follow-up', 'follow-ups') : plural(item.count, 'draft', 'drafts')
  const edits = item.needs_edit ? ` · ${item.needs_edit} need${item.needs_edit === 1 ? 's' : ''} editing` : ''
  return { title: followup ? 'Follow-ups ready' : 'Outreach drafts ready', detail: `${messages} for ${role}${edits}`, href }
}

function plural(count: number, one: string, many: string): string {
  return `${count} ${count === 1 ? one : many}`
}

function timeAgo(value: string): string {
  const minutes = Math.floor((Date.now() - new Date(value).getTime()) / 60_000)
  if (!Number.isFinite(minutes)) return ''
  if (minutes < 1) return 'Just now'
  if (minutes < 60) return `${minutes}m ago`
  if (minutes < 24 * 60) return `${Math.floor(minutes / 60)}h ago`
  return `${Math.floor(minutes / (24 * 60))}d ago`
}

function BellIcon() {
  return (
    <svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
      <path d="M6 8a6 6 0 1 1 12 0c0 7 3 9 3 9H3s3-2 3-9" />
      <path d="M10.3 21a1.94 1.94 0 0 0 3.4 0" />
    </svg>
  )
}
