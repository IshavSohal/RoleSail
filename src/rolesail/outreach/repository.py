"""Persistence helpers for outreach batches and recipients."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta

from rolesail.database import get_connection
from rolesail.outreach.composition import _flowing_email_body

SAME_COMPANY_COOLDOWN_DAYS = 30

def _batch_row(identifier: str, conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM outreach_batches WHERE id = ? OR job_url = ? LIMIT 1",
        (identifier, identifier),
    ).fetchone()


def get_batch(identifier: str, conn: sqlite3.Connection | None = None) -> dict | None:
    conn = conn or get_connection()
    row = _batch_row(identifier, conn)
    if not row:
        return None
    batch = dict(row)
    batch["company_research"] = _loads(batch.pop("company_research_json", None), {})
    recipients = conn.execute(
        "SELECT * FROM outreach_recipients WHERE batch_id = ? "
        "ORDER BY relevance_score DESC, created_at",
        (batch["id"],),
    ).fetchall()
    followups = {
        row["recipient_id"]: dict(row)
        for row in conn.execute(
            "SELECT f.recipient_id, f.gmail_account_email, f.status, f.thread_id, f.original_sent_at, "
            "f.due_at, f.ready_at, f.body_text, f.exported_at, f.sent_at, f.replied_at, f.checked_at, f.error "
            "FROM outreach_followups f JOIN outreach_recipients r ON r.id = f.recipient_id "
            "WHERE r.batch_id = ?",
            (batch["id"],),
        )
    }
    batch["recipients"] = []
    for recipient in recipients:
        item = dict(recipient)
        item["source_facts"] = _loads(item.pop("source_facts_json", None), [])
        item["followup"] = followups.get(item["id"])
        # Only legacy/generated prose needs reflow. Keep manual edits verbatim.
        if not item.pop("draft_edited") and item.get("body_text"):
            item["body_text"] = _flowing_email_body(item["body_text"])
        batch["recipients"].append(item)
    return batch


def save_draft(
    recipient_id: str, body_text: str, *, subject: str | None = None, followup: bool = False,
    conn: sqlite3.Connection | None = None,
) -> None:
    """Save unfinished review text without changing eligibility or authorizing delivery."""
    if not isinstance(recipient_id, str) or not recipient_id or not isinstance(followup, bool):
        raise ValueError("Invalid outreach draft identifier")
    if not isinstance(body_text, str) or len(body_text) > 4000:
        raise ValueError("Draft messages must be at most 4000 characters")
    conn = conn or get_connection()
    if followup:
        result = conn.execute(
            "UPDATE outreach_followups SET body_text = ? WHERE recipient_id = ? AND status = 'ready'",
            (body_text, recipient_id),
        )
    else:
        if not isinstance(subject, str) or len(subject) > 200 or "\n" in subject or "\r" in subject:
            raise ValueError("Draft subjects must be one line of at most 200 characters")
        result = conn.execute(
            "UPDATE outreach_recipients SET subject = ?, body_text = ?, draft_edited = 1, updated_at = ? "
            "WHERE id = ? AND status IN ('ready', 'needs_edit', 'failed') AND gmail_draft_id IS NULL "
            "AND batch_id IN (SELECT id FROM outreach_batches WHERE status IN ('ready_for_review', 'failed', 'partial_failed'))",
            (subject, body_text, datetime.now(UTC).isoformat(), recipient_id),
        )
    conn.commit()
    if not result.rowcount:
        raise RuntimeError("This outreach draft is no longer editable")


def outreach_review_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Return locally prepared messages that still need recipient review."""
    return conn.execute("""
        SELECT * FROM (
            SELECT j.url AS job_url, j.title, j.company, j.applied_at, j.outreach_done_at,
                   r.id AS recipient_id,
                   r.first_name, r.last_name, r.email,
                   EXISTS (SELECT 1 FROM outreach_recipients other WHERE other.batch_id = b.id
                           AND (other.gmail_draft_id IS NOT NULL OR other.apollo_message_id IS NOT NULL)) AS has_draft,
                   CASE WHEN b.status IN ('ready_for_review', 'failed', 'partial_failed')
                        AND r.status IN ('ready', 'needs_edit', 'failed')
                        AND r.gmail_draft_id IS NULL AND r.apollo_message_id IS NULL
                        AND r.email_status = 'verified' AND r.subject <> '' AND r.body_text <> ''
                        THEN r.updated_at END AS initial_ready_at,
                   r.status = 'needs_edit' AS needs_edit,
                   CASE WHEN f.status = 'ready' THEN f.ready_at END AS followup_ready_at
              FROM outreach_batches b
              JOIN jobs j ON j.url = b.job_url
              JOIN outreach_recipients r ON r.batch_id = b.id
              LEFT JOIN outreach_followups f ON f.recipient_id = r.id
             WHERE j.applied_at <> '' AND COALESCE(j.discovery_status, 'accepted') = 'accepted'
               AND r.email <> '' AND NOT EXISTS (
                   SELECT 1 FROM outreach_suppressions s
                   WHERE s.key IN ('person:' || r.apollo_person_id, 'email:' || lower(r.email))
               )
        ) WHERE initial_ready_at IS NOT NULL OR followup_ready_at IS NOT NULL
    """).fetchall()


def _loads(value: str | None, default):
    try:
        return json.loads(value) if value else default
    except (TypeError, json.JSONDecodeError):
        return default


def already_contacted(email: str, domain: str, conn: sqlite3.Connection) -> bool:
    cutoff = (
        datetime.now(UTC) - timedelta(days=SAME_COMPANY_COOLDOWN_DAYS)
    ).isoformat()
    return bool(
        conn.execute(
            "SELECT 1 FROM outreach_recipients r "
            "JOIN outreach_batches b ON b.id = r.batch_id "
            "WHERE lower(r.email) = lower(?) AND b.company_domain = ? "
            "AND r.status = 'sent' AND r.sent_at >= ? LIMIT 1",
            (email, domain, cutoff),
        ).fetchone()
    )


def is_suppressed(person_id: str, email: str, conn: sqlite3.Connection) -> bool:
    keys = [f"person:{person_id}", f"email:{email.lower()}"]
    return bool(
        conn.execute(
            "SELECT 1 FROM outreach_suppressions WHERE key IN (?, ?) LIMIT 1",
            keys,
        ).fetchone()
    )
