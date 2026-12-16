"""Gmail OAuth, draft creation, and explicitly approved threaded follow-ups."""

from __future__ import annotations

import base64
import html
import json
import os
import tempfile
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import make_msgid
from pathlib import Path

from rolesail import config

GMAIL_COMPOSE_SCOPE = "https://www.googleapis.com/auth/gmail.compose"
GMAIL_READ_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
_THREAD_HEADERS = ("From", "To", "Cc", "Bcc", "Subject", "Message-ID", "In-Reply-To", "References", "Auto-Submitted")
_MESSAGE_FIELDS = "id,threadId,internalDate,labelIds,payload(headers)"


@dataclass(frozen=True)
class GmailDraftReference:
    id: str
    thread_id: str | None
    message_id_header: str


def new_message_id() -> str:
    return make_msgid(domain="rolesail.local")


def gmail_status(exc: Exception) -> int | None:
    return getattr(getattr(exc, "resp", None), "status", None)


def _html_body(body_text: str) -> str:
    """Give Gmail flowing paragraphs while preserving intentional line breaks."""
    body = body_text.replace("\r\n", "\n").replace("\r", "\n")
    paragraphs = body.split("\n\n")
    return "<div>" + "</div><div><br></div><div>".join(
        html.escape(paragraph).replace("\n", "<br>") for paragraph in paragraphs
    ) + "</div>"


def _google_modules():
    try:
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
        from googleapiclient.discovery import build
    except ImportError as exc:
        raise RuntimeError("Gmail support is not installed. Run: pip install 'rolesail[gmail]'") from exc
    return Credentials, InstalledAppFlow, build


def _write_private(path: Path, content: str) -> None:
    """Atomically persist an OAuth secret with owner-only permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".gmail-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(content)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _account_settings() -> dict:
    if not config.GMAIL_TOKEN_PATH.exists() or not config.GMAIL_ACCOUNT_PATH.exists():
        return {}
    try:
        data = json.loads(config.GMAIL_ACCOUNT_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def connected_account() -> str | None:
    """Return the configured address without contacting Gmail."""
    return str(_account_settings().get("email") or "").lower().strip() or None


def followup_account() -> str | None:
    account = _account_settings()
    return (str(account.get("email") or "").lower().strip() or None) if account.get("follow_ups") is True else None


def connect_gmail(credentials_path: Path, *, follow_ups: bool = False) -> str:
    """Run Google's loopback OAuth consent flow for the selected personal Gmail account."""
    if not credentials_path.is_file():
        raise ValueError(f"OAuth client JSON was not found: {credentials_path}")
    _, InstalledAppFlow, build = _google_modules()
    scopes = [GMAIL_COMPOSE_SCOPE, GMAIL_READ_SCOPE] if follow_ups else [GMAIL_COMPOSE_SCOPE]
    flow = InstalledAppFlow.from_client_secrets_file(str(credentials_path), scopes)
    credentials = flow.run_local_server(host="localhost", port=0, access_type="offline", prompt="consent")
    if not credentials.refresh_token:
        raise RuntimeError("Google did not return an offline refresh token. Reconnect and grant consent again.")
    granted_scopes = getattr(credentials, "granted_scopes", None)
    if granted_scopes is not None and not set(scopes).issubset(granted_scopes):
        raise RuntimeError("Google did not grant the requested Gmail permissions. Reconnect and grant consent again.")
    service = build("gmail", "v1", credentials=credentials, cache_discovery=False)
    email = str(service.users().getProfile(userId="me").execute()["emailAddress"]).strip().lower()
    if not email:
        raise RuntimeError("Google did not identify the connected Gmail account")
    _write_private(config.GMAIL_TOKEN_PATH, credentials.to_json())
    _write_private(config.GMAIL_ACCOUNT_PATH, json.dumps({"email": email, "follow_ups": follow_ups}))
    return email


class GmailDraftClient:
    """Create initial outreach drafts in the verified account."""

    def __init__(self) -> None:
        self._connect([GMAIL_COMPOSE_SCOPE])

    def _connect(self, scopes: list[str]) -> None:
        expected = connected_account()
        if not expected:
            raise RuntimeError("Gmail is not connected. Run: rolesail gmail-connect --credentials PATH")
        Credentials, _, build = _google_modules()
        try:
            credentials = Credentials.from_authorized_user_file(str(config.GMAIL_TOKEN_PATH), scopes)
            self._service = build("gmail", "v1", credentials=credentials, cache_discovery=False)
            self.email = str(self._service.users().getProfile(userId="me").execute()["emailAddress"]).strip().lower()
        except Exception as exc:
            raise RuntimeError("Could not access Gmail. Re-run rolesail gmail-connect to refresh the connection.") from exc
        if self.email != expected:
            raise RuntimeError("Connected Gmail account changed. Re-run rolesail gmail-connect before creating drafts.")

    def create_draft(self, *, recipient_email: str, subject: str, body_text: str) -> str:
        return self.create_tracked_draft(recipient_email=recipient_email, subject=subject, body_text=body_text).id

    def create_tracked_draft(self, *, recipient_email: str, subject: str, body_text: str) -> GmailDraftReference:
        message_id = new_message_id()
        message = self._message(recipient_email, subject, body_text, message_id)
        result = self._service.users().drafts().create(userId="me", body={"message": message}).execute()
        draft_id = str(result.get("id") or "")
        if not draft_id:
            raise RuntimeError("Gmail did not return a draft ID; check Gmail Drafts before retrying")
        return GmailDraftReference(draft_id, (result.get("message") or {}).get("threadId"), message_id)

    def _message(
        self, recipient_email: str, subject: str, body_text: str, message_id: str, *,
        thread_id: str | None = None, reply_to: str | None = None, references: str = "",
    ) -> dict:
        message = EmailMessage()
        message["From"] = self.email
        message["To"] = recipient_email
        message["Subject"] = subject
        message["Message-ID"] = message_id
        if reply_to:
            message["In-Reply-To"] = reply_to
            message["References"] = " ".join(dict.fromkeys([*references.split(), reply_to]))
        message.set_content(body_text)
        message.add_alternative(_html_body(body_text), subtype="html")
        raw = base64.urlsafe_b64encode(message.as_bytes()).decode("ascii")
        return {"raw": raw, "threadId": thread_id} if thread_id else {"raw": raw}


class GmailFollowupClient(GmailDraftClient):
    """Read metadata and send or save a confirmed reply to a tracked thread."""

    def __init__(self) -> None:
        expected = followup_account()
        if not expected:
            raise RuntimeError("Reconnect Gmail with rolesail gmail-connect --credentials PATH --follow-ups.")
        self._connect([GMAIL_COMPOSE_SCOPE, GMAIL_READ_SCOPE])
        if self.email != expected:
            raise RuntimeError("The Gmail follow-up account has changed. Reconnect the original account.")

    def draft_metadata(self, draft_id: str) -> dict | None:
        try:
            result = self._service.users().drafts().get(
                userId="me", id=draft_id, format="metadata", fields=f"message({_MESSAGE_FIELDS})",
            ).execute()
        except Exception as exc:
            if gmail_status(exc) == 404:
                return None
            raise
        return result.get("message")

    def thread_messages(self, thread_id: str) -> list[dict]:
        try:
            result = self._service.users().threads().get(
                userId="me", id=thread_id, format="metadata", metadataHeaders=list(_THREAD_HEADERS),
                fields=f"messages({_MESSAGE_FIELDS})",
            ).execute()
        except Exception as exc:
            if gmail_status(exc) == 404:
                return []
            raise
        return result.get("messages", [])

    def find_sent_thread(self, message_id: str) -> str | None:
        result = self._service.users().messages().list(
            userId="me", q=f"rfc822msgid:{message_id.strip('<>')}", labelIds=["SENT"],
            maxResults=2, fields="messages(threadId),nextPageToken",
        ).execute()
        messages = result.get("messages", [])
        if len(messages) == 1 and not result.get("nextPageToken"):
            return messages[0].get("threadId")
        return None

    def find_reply_draft(self, message_id: str) -> dict | None:
        result = self._service.users().drafts().list(
            userId="me", q=f"rfc822msgid:{message_id.strip('<>')}", maxResults=2,
            fields="drafts(id,message(threadId)),nextPageToken",
        ).execute()
        drafts = result.get("drafts", [])
        if len(drafts) == 1 and not result.get("nextPageToken"):
            return drafts[0]
        return None

    def deliver_reply(
        self, *, action: str, recipient_email: str, subject: str, body_text: str,
        message_id: str, thread_id: str, reply_to: str, references: str,
    ) -> dict:
        message = self._message(
            recipient_email, subject, body_text, message_id,
            thread_id=thread_id, reply_to=reply_to, references=references,
        )
        users = self._service.users()
        if action == "create_draft":
            return users.drafts().create(userId="me", body={"message": message}, fields="id,message(threadId)").execute()
        if action == "send":
            return users.messages().send(userId="me", body=message, fields="id,threadId").execute()
        raise ValueError("Unknown Gmail follow-up action")
