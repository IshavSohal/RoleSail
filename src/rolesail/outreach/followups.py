"""Track Gmail outreach conversations and deliver one reviewed follow-up."""

from __future__ import annotations

import logging
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from email.utils import getaddresses

from rolesail import config
from rolesail.database import get_connection
from rolesail.outreach.gmail import GmailFollowupClient, followup_account, gmail_status, new_message_id
from rolesail.outreach.repository import is_suppressed

log = logging.getLogger(__name__)
FOLLOWUP_DELAY = timedelta(hours=48)
SYNC_INTERVAL = timedelta(minutes=5)
ACTION_GRACE = timedelta(minutes=2)

_MESSAGE_ID = re.compile(r"<[^<>\s@]+@[^<>\s@]+>")
_ACTION_STATES = {"sending", "drafting", "uncertain_send", "uncertain_draft"}
_TRACKED_RECIPIENT = """
    SELECT f.*, r.first_name, r.email, r.apollo_person_id, r.gmail_draft_id AS original_draft_id,
           r.gmail_thread_id AS draft_thread_id, r.gmail_message_id_header AS draft_message_id_header,
           j.applied_at, j.title
      FROM outreach_followups f
      JOIN outreach_recipients r ON r.id = f.recipient_id
      JOIN outreach_batches b ON b.id = r.batch_id
      JOIN jobs j ON j.url = b.job_url
"""


def _utc_now() -> datetime:
    return datetime.now(UTC)


def enable_for_account(email: str, conn: sqlite3.Connection | None = None) -> None:
    """Keep the first opt-in cutoff across token refreshes and account switches."""
    conn = conn or get_connection()
    conn.execute(
        "INSERT OR IGNORE INTO outreach_followup_accounts (email, enabled_at) VALUES (?, ?)",
        (email, _utc_now().isoformat()),
    )
    conn.commit()


def _account_cutoff(conn: sqlite3.Connection, email: str) -> datetime | None:
    row = conn.execute("SELECT enabled_at FROM outreach_followup_accounts WHERE email = ?", (email,)).fetchone()
    return datetime.fromisoformat(row[0]) if row else None


def _update(conn: sqlite3.Connection, row: sqlite3.Row, **changes) -> bool:
    # Every column comes from a service call below. The state predicate prevents a
    # concurrent review action from being overwritten by a background observation.
    assignments = ", ".join(f"{column} = ?" for column in changes)
    with conn:
        return bool(
            conn.execute(
                f"UPDATE outreach_followups SET {assignments} WHERE recipient_id = ? AND status = ?",
                (*changes.values(), row["recipient_id"], row["status"]),
            ).rowcount
        )


def stop_for_job(job_url: str, conn: sqlite3.Connection) -> None:
    """Stop pending follow-ups when the application is reverted."""
    conn.execute(
        "UPDATE outreach_followups SET status = 'stopped', error = ? "
        "WHERE status IN ('waiting_to_send', 'waiting_for_reply', 'ready', 'unavailable') "
        "AND recipient_id IN (SELECT r.id FROM outreach_recipients r JOIN outreach_batches b "
        "ON b.id = r.batch_id WHERE b.job_url = ?)",
        ("The job is no longer marked as applied.", job_url),
    )


def _headers(message: dict) -> dict[str, str]:
    return {item["name"].lower(): item["value"] for item in (message.get("payload") or {}).get("headers", [])}


def _addresses(headers: dict[str, str], *fields: str) -> set[str]:
    values = [headers[field] for field in fields if headers.get(field)]
    return {address.lower() for _, address in getaddresses(values) if address}


def _message_time(message: dict) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(message["internalDate"]) / 1000, UTC)
    except (KeyError, ValueError, TypeError, OverflowError, OSError):
        return None


def _sent_to(message: dict, account: str, recipient: str) -> bool:
    headers = _headers(message)
    return (
        "SENT" in message.get("labelIds", [])
        and "DRAFT" not in message.get("labelIds", [])
        and _addresses(headers, "from") == {account}
        and _addresses(headers, "to", "cc", "bcc") == {recipient}
        and _addresses(headers, "to") == {recipient}
    )


def _original(messages: list[dict], row: sqlite3.Row, message_id_header: str | None) -> dict | None:
    candidates = [
        message
        for message in messages
        if message.get("id")
        and _message_time(message)
        and _sent_to(message, row["gmail_account_email"], row["email"].strip().lower())
    ]
    if row["original_message_id"]:
        return next((message for message in candidates if message["id"] == row["original_message_id"]), None)
    exact = [
        message
        for message in candidates
        if message_id_header and _headers(message).get("message-id") == message_id_header
    ]
    if exact:
        return exact[0] if len(exact) == 1 else None
    # A known draft thread may survive an edit that changes its Message-ID.
    roots = [message for message in candidates if not _headers(message).get("in-reply-to")]
    return roots[0] if len(roots) == 1 else None


def _observe_thread(
    row: sqlite3.Row, gmail: GmailFollowupClient
) -> tuple[
    str | None,
    str | None,
    dict | None,
    list[dict],
    bool,
]:
    thread_id = row["thread_id"] or row["draft_thread_id"]
    message_id_header = row["original_message_id_header"] or row["draft_message_id_header"]
    messages = gmail.thread_messages(thread_id) if thread_id else []
    original = _original(messages, row, message_id_header)
    draft_exists = False
    if not original and not row["original_message_id"]:
        draft = gmail.draft_metadata(row["original_draft_id"])
        if draft:
            draft_exists = True
            message_id_header = _headers(draft).get("message-id") or message_id_header
            draft_thread = draft.get("threadId")
            if draft_thread and draft_thread != thread_id:
                thread_id = draft_thread
                messages = gmail.thread_messages(thread_id)
                original = _original(messages, row, message_id_header)
    if not original and message_id_header and _MESSAGE_ID.fullmatch(message_id_header):
        found_thread = gmail.find_sent_thread(message_id_header)
        if found_thread and found_thread != thread_id:
            found_messages = gmail.thread_messages(found_thread)
            found_original = next(
                (
                    message
                    for message in found_messages
                    if _headers(message).get("message-id") == message_id_header
                    and message.get("id")
                    and _message_time(message)
                    and _sent_to(message, row["gmail_account_email"], row["email"].strip().lower())
                ),
                None,
            )
            if found_original:
                thread_id, original, messages = found_thread, found_original, found_messages
    return thread_id, message_id_header, original, messages, draft_exists


def _starter(row: sqlite3.Row) -> str:
    try:
        profile = config.load_profile()
    except FileNotFoundError:
        profile = {}
    signature = profile.get("outreach", {}).get("signature") or profile.get("personal", {}).get("full_name") or ""
    greeting = f"Hi {row['first_name']}," if row["first_name"] else "Hi,"
    role = f"the {row['title']} role" if row["title"] else "the role"
    return (
        f"{greeting}\n\nI wanted to follow up on my note about {role}. "
        "If you have a moment, I'd still love to hear your perspective.\n\n"
        f"Thanks,\n{signature}"
    ).strip()


def _later_activity(
    messages: list[dict], original: dict, row: sqlite3.Row
) -> tuple[
    datetime | None,
    datetime | None,
    bool,
]:
    sent_at = _message_time(original)
    later_sent = None
    replied = None
    automated = False
    for message in messages:
        moment = _message_time(message)
        labels = message.get("labelIds", [])
        if message.get("id") == original["id"] or not moment or moment < sent_at or "DRAFT" in labels:
            continue
        if _sent_to(message, row["gmail_account_email"], row["email"].strip().lower()):
            later_sent = min(later_sent, moment) if later_sent else moment
            continue
        headers = _headers(message)
        sender = _addresses(headers, "from")
        if "SENT" not in labels and sender and row["gmail_account_email"] not in sender:
            is_auto = headers.get("auto-submitted", "no").strip().lower() != "no" or any(
                address.startswith(("mailer-daemon@", "postmaster@")) for address in sender
            )
            if replied is None or (automated and not is_auto) or (is_auto == automated and moment < replied):
                replied, automated = moment, is_auto
    return later_sent, replied, automated


def _reconcile(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    gmail: GmailFollowupClient,
    cutoff: datetime,
    *,
    reset_confirmed: bool = False,
) -> dict | None:
    now = _utc_now()
    changes = {"checked_at": now.isoformat()}
    if not row["applied_at"] or is_suppressed(row["apollo_person_id"], row["email"], conn):
        _update(conn, row, **changes, status="stopped", error="This recipient is no longer eligible for follow-up.")
        return None

    thread_id, known_message_id, original, messages, draft_exists = _observe_thread(row, gmail)
    if thread_id:
        changes["thread_id"] = thread_id
    if known_message_id:
        changes["original_message_id_header"] = known_message_id
    if not original:
        if reset_confirmed:
            raise RuntimeError("Gmail could not verify the original conversation. Check it in Gmail.")
        if row["status"] in _ACTION_STATES or row["status"] in {"drafted", "sent"}:
            _update(conn, row, **changes)
        else:
            pending = draft_exists or any(
                {"DRAFT", "SCHEDULED"}.intersection(message.get("labelIds", [])) for message in messages
            )
            _update(conn, row, **changes, status="waiting_to_send" if pending else "unavailable", error=None)
        return None

    sent_at = _message_time(original)
    due_at = sent_at + FOLLOWUP_DELAY
    headers = _headers(original)
    message_id = headers.get("message-id", "")
    subject = headers.get("subject", "").strip()
    changes.update(
        original_message_id=original["id"],
        original_message_id_header=message_id,
        original_sent_at=sent_at.isoformat(),
        due_at=due_at.isoformat(),
    )
    if sent_at < cutoff:
        _update(conn, row, **changes, status="stopped", error="Outreach was sent before follow-ups were enabled.")
        return None

    later_sent, replied, automated = _later_activity(messages, original, row)
    if later_sent:
        changes["sent_at"] = row["sent_at"] or later_sent.isoformat()
    if replied:
        _update(
            conn,
            row,
            **changes,
            status="stopped" if automated else "replied",
            replied_at=replied.isoformat(),
            error="An automatic reply or delivery notice was received." if automated else None,
        )
        return None
    if later_sent:
        _update(conn, row, **changes, status="sent", error=None)
        return None

    status = row["status"]
    if status in _ACTION_STATES:
        action_message_id = row["action_message_id_header"]
        sent_thread = gmail.find_sent_thread(action_message_id)
        if sent_thread:
            _update(
                conn,
                row,
                **changes,
                status="sent",
                sent_at=now.isoformat(),
                error="Gmail sent the follow-up in a separate conversation." if sent_thread != thread_id else None,
            )
            return None
        if status in {"drafting", "uncertain_draft"}:
            draft = gmail.find_reply_draft(action_message_id)
            if draft and draft.get("id"):
                draft_thread = (draft.get("message") or {}).get("threadId")
                _update(
                    conn,
                    row,
                    **changes,
                    status="drafted",
                    gmail_draft_id=draft["id"],
                    exported_at=now.isoformat(),
                    error="Gmail created the draft in a separate conversation." if draft_thread != thread_id else None,
                )
                return None
            status = "uncertain_draft"
        else:
            status = "uncertain_send"
        if reset_confirmed:
            if not _update(
                conn,
                row,
                **changes,
                status="ready",
                action_started_at=None,
                action_message_id_header=None,
                error=None,
            ):
                raise RuntimeError("This follow-up changed while Gmail was being checked.")
            return None
        _update(
            conn,
            row,
            **changes,
            status=status,
            error="Gmail has not confirmed the outcome. Check the conversation in Gmail.",
        )
        return None
    if status in {"drafted", "sent"}:
        _update(conn, row, **changes)
        return None
    if not thread_id or not subject or any(char in subject for char in "\r\n") or not _MESSAGE_ID.fullmatch(message_id):
        _update(
            conn, row, **changes, status="unavailable", error="Gmail did not return the headers needed to follow up."
        )
        return None
    if now < due_at:
        _update(conn, row, **changes, status="waiting_for_reply", error=None)
        return None

    if not row["ready_at"]:
        changes.update(ready_at=now.isoformat(), body_text=_starter(row))
    if not _update(conn, row, **changes, status="ready", error=None):
        return None
    return {
        "thread_id": thread_id,
        "subject": subject,
        "reply_to": message_id,
        "references": " ".join(_MESSAGE_ID.findall(headers.get("references", ""))[-20:]),
    }


def sync_followups(
    *,
    conn: sqlite3.Connection | None = None,
    gmail: GmailFollowupClient | None = None,
    batch_size: int = 50,
) -> None:
    """Refresh enrolled conversations using only Gmail metadata."""
    account = gmail.email if gmail is not None else followup_account()
    if not account:
        return
    conn = conn or get_connection()
    cutoff = _account_cutoff(conn, account)
    if not cutoff:
        return
    with conn:
        conn.execute(
            "INSERT OR IGNORE INTO outreach_followups (recipient_id, gmail_account_email, status) "
            "SELECT r.id, r.gmail_account_email, 'waiting_to_send' "
            "FROM outreach_recipients r JOIN outreach_batches b ON b.id = r.batch_id "
            "JOIN jobs j ON j.url = b.job_url "
            "WHERE r.gmail_account_email = ? AND r.gmail_draft_id IS NOT NULL "
            "AND r.email <> '' AND j.applied_at <> ''",
            (account,),
        )
    now = _utc_now()
    rows = conn.execute(
        _TRACKED_RECIPIENT + " WHERE f.gmail_account_email = ? AND f.status NOT IN ('skipped', 'stopped', 'replied') "
        "AND (f.checked_at IS NULL OR f.checked_at <= ?) "
        "AND (f.status NOT IN ('sending', 'drafting') OR f.action_started_at <= ?) "
        "ORDER BY f.checked_at LIMIT ?",
        (account, (now - SYNC_INTERVAL).isoformat(), (now - ACTION_GRACE).isoformat(), batch_size),
    ).fetchall()
    if rows:
        gmail = gmail or GmailFollowupClient()
        if gmail.email != account:
            raise RuntimeError("The connected Gmail account changed during follow-up sync.")
        for row in rows:
            _reconcile(conn, row, gmail, cutoff)


def review_followup(
    recipient_id: str,
    action: str,
    *,
    body_text: str = "",
    confirmed_account: str = "",
    confirmed: bool = False,
    conn: sqlite3.Connection | None = None,
    gmail: GmailFollowupClient | None = None,
) -> None:
    """Apply one explicit user action to a ready follow-up."""
    if not isinstance(recipient_id, str) or not recipient_id:
        raise ValueError("Choose a follow-up recipient.")
    if action not in ("send", "create_draft", "skip", "reset"):
        raise ValueError("Choose a valid follow-up action.")
    conn = conn or get_connection()
    row = conn.execute(_TRACKED_RECIPIENT + " WHERE f.recipient_id = ?", (recipient_id,)).fetchone()
    expected_states = {"uncertain_send", "uncertain_draft"} if action == "reset" else {"ready"}
    if not row or row["status"] not in expected_states or not row["applied_at"]:
        raise RuntimeError("This follow-up is no longer ready to review.")
    if action == "skip":
        if not _update(conn, row, status="skipped"):
            raise RuntimeError("This follow-up is no longer ready to review.")
        return
    if action == "reset":
        if confirmed is not True:
            raise ValueError("Confirm that you checked Gmail Sent and Drafts before retrying.")
        started = datetime.fromisoformat(row["action_started_at"])
        if _utc_now() - started < ACTION_GRACE:
            raise ValueError("Wait two minutes for Gmail to update, then check Sent and Drafts again.")
    elif not isinstance(body_text, str) or not body_text.strip() or len(body_text.strip()) > 4000:
        raise ValueError("Enter a follow-up message of up to 4,000 characters.")
    if action == "send" and confirmed is not True:
        raise ValueError("Confirm before sending the follow-up.")
    email = confirmed_account.strip().lower() if isinstance(confirmed_account, str) else ""
    if email != row["gmail_account_email"] or (gmail is None and email != followup_account()):
        raise ValueError("Confirm the Gmail account used for the original email.")
    cutoff = _account_cutoff(conn, email)
    if not cutoff:
        raise RuntimeError("Enable Gmail follow-ups for this account first.")

    try:
        gmail = gmail or GmailFollowupClient()
        if gmail.email != email:
            raise ValueError("Reconnect the Gmail account used for the original email.")
        reply = _reconcile(conn, row, gmail, cutoff, reset_confirmed=action == "reset")
    except (ValueError, RuntimeError):
        raise
    except Exception as exc:
        log.warning("Gmail follow-up verification failed for recipient %s (HTTP %s)", recipient_id, gmail_status(exc))
        raise RuntimeError("Could not verify the Gmail conversation. Try again after refreshing Gmail.") from exc
    if action == "reset":
        return
    if not reply:
        raise RuntimeError("This conversation changed in Gmail. Review its updated status.")

    message_id = new_message_id()
    now = _utc_now().isoformat()
    pending, uncertain = ("sending", "uncertain_send") if action == "send" else ("drafting", "uncertain_draft")
    with conn:
        claimed = conn.execute(
            "UPDATE outreach_followups SET status = ?, action_message_id_header = ?, action_started_at = ?, "
            "checked_at = ?, body_text = ?, error = NULL WHERE recipient_id = ? AND status = 'ready' "
            "AND thread_id = ? AND original_message_id_header = ? "
            "AND EXISTS (SELECT 1 FROM outreach_recipients r JOIN outreach_batches b ON b.id = r.batch_id "
            "JOIN jobs j ON j.url = b.job_url WHERE r.id = ? AND j.applied_at <> '' "
            "AND NOT EXISTS (SELECT 1 FROM outreach_suppressions s WHERE s.key "
            "IN ('email:' || lower(r.email), 'person:' || r.apollo_person_id)))",
            (
                pending,
                message_id,
                now,
                now,
                body_text.strip(),
                recipient_id,
                reply["thread_id"],
                reply["reply_to"],
                recipient_id,
            ),
        ).rowcount
    if not claimed:
        raise RuntimeError("This follow-up is no longer ready to review.")

    try:
        result = gmail.deliver_reply(
            action=action,
            recipient_email=row["email"],
            body_text=body_text.strip(),
            message_id=message_id,
            **reply,
        )
        result_thread = (
            (result.get("message") or {}).get("threadId") if action == "create_draft" else result.get("threadId")
        )
        if not result.get("id") or result_thread != reply["thread_id"]:
            raise RuntimeError("Gmail did not confirm delivery in the original conversation.")
    except Exception as exc:
        rejected = gmail_status(exc) in {400, 401, 403, 404}
        status = "ready" if rejected else uncertain
        error = (
            "Gmail rejected the action. Check your connection and try again."
            if rejected
            else "Gmail may have completed the action. Check the conversation in Gmail."
        )
        log.warning("Gmail follow-up action failed for recipient %s (HTTP %s)", recipient_id, gmail_status(exc))
        conn.execute(
            "UPDATE outreach_followups SET status = ?, error = ? WHERE recipient_id = ? AND status = ?",
            (status, error, recipient_id, pending),
        )
        conn.commit()
        raise RuntimeError(error) from exc

    completed = _utc_now().isoformat()
    with conn:
        if action == "send":
            conn.execute(
                "UPDATE outreach_followups SET status = 'sent', sent_at = ?, error = NULL "
                "WHERE recipient_id = ? AND status = ?",
                (completed, recipient_id, pending),
            )
        else:
            conn.execute(
                "UPDATE outreach_followups SET status = 'drafted', gmail_draft_id = ?, exported_at = ?, error = NULL "
                "WHERE recipient_id = ? AND status = ?",
                (result["id"], completed, recipient_id, pending),
            )
