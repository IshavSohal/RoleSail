"""Read models used by the browser dashboard.

The dashboard is a client-rendered application.  This module is deliberately
free of HTTP and markup concerns so the same serialization rules can be
tested directly and consumed by any future UI.
"""

from __future__ import annotations

import re
import sqlite3
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

from rolesail.config import load_search_config
from rolesail.database import get_connection, normalize_posted_at
from rolesail.outreach.repository import outreach_review_rows

# Applications created before outreach shipped do not have a draft workflow
# to finish, so they remain in the completed/legacy bucket.
OUTREACH_INTRODUCED_AT = datetime.fromisoformat("2026-09-10T23:26:04-04:00")
# Outreach is unlikely to start after this long, so idle applications leave
# "Needs drafts" on their own.
NEEDS_DRAFTS_EXPIRY = timedelta(days=7)
TAILORED_NOTIFICATION_WINDOW = timedelta(days=7)
_DONE_STATUSES = {
    "drafted": "Drafts created",
    "manual": "Marked done",
    "legacy": "Applied (legacy)",
    "expired": "Expired",
}


def _timestamp(value: str | None) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value or "")
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _applied_state(
    applied_at: str | None,
    has_email_draft: bool,
    has_ready_drafts: bool,
    done_at: str | None,
    now: datetime | None,
) -> tuple[str, str]:
    """Return an application's bucket and the reason it landed there."""
    if not applied_at:
        return "active", "active"
    if has_email_draft:
        return "drafts_done", "drafted"
    applied = _timestamp(applied_at)
    done = _timestamp(done_at)
    # A manual move predating the latest application belongs to an earlier one.
    if done and (applied is None or done >= applied):
        return "drafts_done", "manual"
    if applied is None:
        return "needs_drafts", "pending"
    if applied < OUTREACH_INTRODUCED_AT:
        return "drafts_done", "legacy"
    if has_ready_drafts:
        return "needs_drafts", "pending"
    if (now or datetime.now(UTC)) - applied > NEEDS_DRAFTS_EXPIRY:
        return "drafts_done", "expired"
    return "needs_drafts", "pending"


def applied_view(
    applied_at: str | None,
    has_email_draft: bool = False,
    *,
    has_ready_drafts: bool = False,
    done_at: str | None = None,
    now: datetime | None = None,
) -> str:
    """Classify an application for the dashboard's applied buckets.

    Applications wait in ``needs_drafts`` for ``NEEDS_DRAFTS_EXPIRY`` and then
    move to ``drafts_done``, unless prepared drafts are still awaiting review.
    ``done_at`` records a manual move to ``drafts_done``.
    """
    return _applied_state(applied_at, has_email_draft, has_ready_drafts, done_at, now)[0]


def job_applied_view(url: str, conn: sqlite3.Connection) -> str:
    """Classify one stored job with the same inputs as the dashboard read model."""
    row = conn.execute(
        """
        SELECT applied_at, outreach_done_at,
               EXISTS (SELECT 1 FROM outreach_recipients r
                         JOIN outreach_batches b ON b.id = r.batch_id
                        WHERE b.job_url = jobs.url AND
                              (r.gmail_draft_id IS NOT NULL OR
                               r.apollo_message_id IS NOT NULL)) AS has_email_draft
          FROM jobs WHERE url = ?
        """,
        (url,),
    ).fetchone()
    if not row:
        return "active"
    has_ready_drafts = any(
        review["job_url"] == url and review["initial_ready_at"]
        for review in outreach_review_rows(conn)
    )
    return applied_view(
        row["applied_at"],
        bool(row["has_email_draft"]),
        has_ready_drafts=has_ready_drafts,
        done_at=row["outreach_done_at"],
    )


def format_posted_at(value: str | None, reference_at: str | None = None) -> str:
    """Format a source posting date for display."""
    value = normalize_posted_at(value, reference_at)
    if not value:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    parsed = None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        for pattern in ("%B %d, %Y", "%b %d, %Y", "%Y-%m-%d"):
            try:
                parsed = datetime.strptime(text, pattern).replace(tzinfo=UTC)
                break
            except ValueError:
                continue
    if parsed:
        label = parsed.strftime("%b %d, %Y").replace(" 0", " ")
        return f"Posted {label}"
    return f"Posted {text}"


def format_applied_at(value: str | None) -> str:
    """Format an application timestamp for display."""
    posted_label = format_posted_at(value)
    return posted_label.replace("Posted", "Applied", 1) if posted_label else ""


def posted_at_sort_key(value: str | None) -> float:
    """Return a sortable timestamp for absolute and relative source dates."""
    if not value:
        return float("-inf")
    text = str(value).strip()
    if not text:
        return float("-inf")

    normalized = re.sub(r"^posted\s+", "", text, flags=re.IGNORECASE).strip()
    now = datetime.now(UTC)
    relative = re.fullmatch(
        r"(?:(\d+)\+?\s+)?(hour|day|week|month)s?\s+ago",
        normalized,
        flags=re.IGNORECASE,
    )
    if relative:
        amount = int(relative.group(1) or 1)
        unit_days = {"hour": 1 / 24, "day": 1, "week": 7, "month": 30}
        return (
            now - timedelta(days=amount * unit_days[relative.group(2).lower()])
        ).timestamp()
    if normalized.lower() == "today":
        return now.timestamp()
    if normalized.lower() == "yesterday":
        return (now - timedelta(days=1)).timestamp()

    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        parsed = None
        for pattern in ("%B %d, %Y", "%b %d, %Y", "%Y-%m-%d"):
            try:
                parsed = datetime.strptime(normalized, pattern).replace(tzinfo=UTC)
                break
            except ValueError:
                continue
    if parsed is None:
        return float("-inf")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def _priority_terms() -> list[str]:
    return [
        str(term).lower().strip()
        for term in load_search_config().get("priority_titles", [])
        if term
    ]


def _event_time(value: str | None) -> float:
    parsed = _timestamp(value)
    return parsed.timestamp() if parsed else float("-inf")


def _outreach_notifications(conn: sqlite3.Connection) -> list[dict]:
    """Group messages awaiting review into one entry per job and kind."""
    rows = outreach_review_rows(conn)
    jobs_with_ready_drafts = {row["job_url"] for row in rows if row["initial_ready_at"]}
    entries = []
    for row in rows:
        if row["initial_ready_at"]:
            entries.append(("outreach_drafts", row["initial_ready_at"], row))
        if row["followup_ready_at"]:
            entries.append(("followups", row["followup_ready_at"], row))
    entries.sort(key=lambda entry: (_event_time(entry[1]), entry[2]["recipient_id"]))

    groups: dict[str, dict] = {}
    for kind, ready_at, row in entries:
        identifier = f"{kind}:{row['job_url']}"
        group = groups.setdefault(identifier, {
            "id": identifier,
            "kind": kind,
            "job_url": row["job_url"],
            "job_title": row["title"] or "Untitled role",
            "company": row["company"] or "Unknown company",
            "applied_tab": applied_view(
                row["applied_at"],
                row["has_draft"],
                has_ready_drafts=row["job_url"] in jobs_with_ready_drafts,
                done_at=row["outreach_done_at"],
            ),
            # The oldest waiting recipient is the review link's starting point.
            "recipient_id": row["recipient_id"],
            "count": 0,
            "needs_edit": 0,
        })
        group["count"] += 1
        group["needs_edit"] += int(kind == "outreach_drafts" and bool(row["needs_edit"]))
        group["created_at"] = ready_at
    return list(groups.values())


def _tailoring_notifications(conn: sqlite3.Connection) -> list[dict]:
    """Announce recent resumes, grouping jobs committed by the same tailoring run."""
    cutoff = (datetime.now(UTC) - TAILORED_NOTIFICATION_WINDOW).isoformat()
    rows = conn.execute(
        """
        SELECT url, title, company, site, tailored_at
          FROM jobs
         WHERE tailored_resume_path IS NOT NULL AND tailored_at >= ?
           AND COALESCE(applied_at, '') = ''
           AND COALESCE(discovery_status, 'accepted') = 'accepted'
         ORDER BY tailored_at, fit_score DESC, url
        """,
        (cutoff,),
    ).fetchall()
    groups: dict[str, dict] = {}
    for row in rows:
        # A run stamps every resume it saves with one timestamp, so a bulk
        # run becomes a single entry led by its best-scoring job.
        identifier = f"tailored:{row['tailored_at']}"
        group = groups.setdefault(identifier, {
            "id": identifier,
            "kind": "tailored",
            "job_url": row["url"],
            "job_title": row["title"] or "Untitled role",
            "company": row["company"] or row["site"] or "Unknown company",
            "count": 0,
            "created_at": row["tailored_at"],
        })
        group["count"] += 1
    return list(groups.values())


def load_notifications(conn: sqlite3.Connection | None = None) -> dict:
    """Build the dashboard notification feed, newest first, without reading from Gmail.

    Outreach entries remain until every grouped message is reviewed. Tailoring
    entries remain for a week or until the job is applied; the dashboard lets
    the user dismiss them sooner.
    """
    conn = conn or get_connection()
    items = _outreach_notifications(conn) + _tailoring_notifications(conn)
    items.sort(key=lambda item: (_event_time(item["created_at"]), item["id"]), reverse=True)
    return {"items": items}


def load_dashboard_jobs(conn: sqlite3.Connection | None = None) -> list[dict]:
    """Return the complete, sorted job read model consumed by the SPA."""
    connection = conn or get_connection()
    jobs = connection.execute(
        """
        SELECT url, title, company, company_logo, salary, description, location,
               site, strategy, full_description, application_url, detail_error,
               posted_at, discovered_at, fit_score, score_reasoning, applied_at,
               outreach_done_at, tailored_resume_path,
               COALESCE(tailor_attempts, 0) AS tailor_attempts,
               (SELECT id FROM outreach_batches WHERE job_url = jobs.url)
                   AS outreach_batch_id,
               (SELECT status FROM outreach_batches WHERE job_url = jobs.url)
                   AS outreach_status,
               (SELECT COUNT(*) FROM outreach_recipients r
                  JOIN outreach_batches b ON b.id = r.batch_id
                 WHERE b.job_url = jobs.url AND r.status = 'ready')
                   AS outreach_ready,
               (SELECT COUNT(*) FROM outreach_recipients r
                  JOIN outreach_batches b ON b.id = r.batch_id
                 WHERE b.job_url = jobs.url AND r.status = 'sent')
                   AS outreach_sent,
               (SELECT COUNT(*) FROM outreach_recipients r
                  JOIN outreach_batches b ON b.id = r.batch_id
                 WHERE b.job_url = jobs.url AND r.status = 'failed')
                   AS outreach_failed,
               (SELECT COUNT(*) FROM outreach_recipients r
                  JOIN outreach_batches b ON b.id = r.batch_id
                 WHERE b.job_url = jobs.url AND
                       (r.gmail_draft_id IS NOT NULL OR
                        r.apollo_message_id IS NOT NULL))
                   AS email_draft_count
          FROM jobs
         WHERE COALESCE(discovery_status, 'accepted') = 'accepted'
        """
    ).fetchall()

    review = outreach_review_rows(conn)
    draft_counts = Counter(row["job_url"] for row in review if row["initial_ready_at"])
    followup_counts = Counter(row["job_url"] for row in review if row["followup_ready_at"])
    priority_terms = _priority_terms()

    def is_priority_job(job: sqlite3.Row) -> bool:
        title = (job["title"] or "").lower()
        return any(
            re.search(rf"\b{re.escape(term)}\b", title) for term in priority_terms
        )

    jobs = sorted(
        jobs,
        key=lambda job: (
            job["fit_score"] is None,
            -(job["fit_score"] or 0),
            -posted_at_sort_key(job["posted_at"] or job["discovered_at"]),
            not is_priority_job(job),
            job["site"] or "",
            job["title"] or "",
        ),
    )

    now = datetime.now(UTC)
    result: list[dict] = []
    for job in jobs:
        stored = Path(job["tailored_resume_path"]) if job["tailored_resume_path"] else None
        has_pdf = bool(stored and stored.with_suffix(".pdf").is_file())
        has_tex = bool(stored and stored.suffix.lower() == ".tex" and stored.is_file())
        has_report = bool(
            stored and stored.with_name(f"{stored.stem}_REPORT.json").is_file()
        )
        email_draft_count = int(job["email_draft_count"] or 0)
        bucket, reason = _applied_state(
            job["applied_at"],
            bool(email_draft_count),
            draft_counts[job["url"]] > 0,
            job["outreach_done_at"],
            now,
        )
        if bucket == "drafts_done":
            if job["outreach_status"] == "completed":
                status = "Outreach sent"
            else:
                status = _DONE_STATUSES[reason]
        elif bucket == "needs_drafts":
            status = "Needs drafts"
        elif stored:
            status = "Tailored"
        elif job["fit_score"] is not None:
            status = "Scored"
        else:
            status = "Discovered"

        result.append(
            {
                "url": job["url"] or "",
                "title": job["title"] or "Untitled role",
                "company": job["company"] or job["site"] or "Unknown company",
                "company_logo": job["company_logo"] or "",
                "location": job["location"] or "Location unavailable",
                "site": job["site"] or "Unknown",
                "strategy": job["strategy"] or "",
                "salary": job["salary"] or "",
                "posted_at": job["posted_at"] or job["discovered_at"] or "",
                "posted_label": format_posted_at(
                    job["posted_at"] or job["discovered_at"], job["discovered_at"]
                ),
                "score": job["fit_score"],
                "reasoning": job["score_reasoning"] or "",
                "description": job["full_description"] or job["description"] or "",
                "detail_error": job["detail_error"] or "",
                "application_url": job["application_url"] or job["url"] or "",
                "applied": bool(job["applied_at"]),
                "applied_at": job["applied_at"] or "",
                "applied_label": format_applied_at(job["applied_at"]),
                "applied_tab": bucket,
                "status": status,
                "priority": is_priority_job(job),
                "has_tailored": bool(stored),
                "has_pdf": has_pdf,
                "has_tex": has_tex,
                "has_report": has_report,
                "can_tailor": bool(
                    not job["applied_at"]
                    and job["full_description"]
                    and not stored
                    and job["tailor_attempts"] < 5
                ),
                "can_retailor": bool(
                    not job["applied_at"]
                    and job["full_description"]
                    and stored
                ),
                "tailor_attempts": int(job["tailor_attempts"] or 0),
                "outreach_summary": (
                    {
                        "batch_id": job["outreach_batch_id"],
                        "status": job["outreach_status"],
                        "ready": int(job["outreach_ready"] or 0),
                        "sent": int(job["outreach_sent"] or 0),
                        "failed": int(job["outreach_failed"] or 0),
                        "drafts_ready": draft_counts[job["url"]],
                        "followups_ready": followup_counts[job["url"]],
                        "review_required": job["outreach_status"]
                        == "ready_for_review",
                    }
                    if job["outreach_batch_id"]
                    else None
                ),
            }
        )
    return result
