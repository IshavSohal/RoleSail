from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta
from email import policy
from email.parser import BytesParser
from types import SimpleNamespace

import pytest

from rolesail.dashboard_data import load_dashboard_jobs, load_notifications
from rolesail.database import init_db
from rolesail.outreach import followups
from rolesail.outreach.gmail import GmailFollowupClient
from rolesail.outreach.repository import save_draft
from rolesail.outreach.service import cancel_for_job, get_batch

ACCOUNT = "user@gmail.com"
RECIPIENT = "pat@example.com"
JOB = "https://example.com/jobs/engineer"
INITIAL_SEND = datetime(2026, 11, 27, 17, tzinfo=UTC)  # Friday
ORIGINAL_HEADER = "<outreach@rolesail.local>"


def gmail_message(identifier, date, *, sender=ACCOUNT, recipient=RECIPIENT, labels=None, **headers):
    headers = {"Subject": "Example Engineer role", "From": sender, "To": recipient, **headers}
    return {
        "id": identifier,
        "internalDate": str(int(date.timestamp() * 1000)),
        "labelIds": ["SENT"] if labels is None else labels,
        "payload": {"headers": [{"name": name, "value": value} for name, value in headers.items()]},
    }


class FakeGmail:
    email = ACCOUNT

    def __init__(self):
        self.threads = {"original-thread": []}
        self.drafts = {}
        self.sent_threads = {}
        self.reply_drafts = {}
        self.deliveries = []
        self.on_deliver = None

    def draft_metadata(self, draft_id):
        return self.drafts.get(draft_id)

    def thread_messages(self, thread_id):
        return self.threads.get(thread_id, [])

    def find_sent_thread(self, message_id):
        return self.sent_threads.get(message_id)

    def find_reply_draft(self, message_id):
        return self.reply_drafts.get(message_id)

    def deliver_reply(self, **data):
        self.deliveries.append(data)
        if self.on_deliver:
            self.on_deliver(data)
        thread = data["thread_id"]
        if data["action"] == "create_draft":
            return {"id": "reply-draft", "message": {"threadId": thread}}
        return {"id": "gmail-sent", "threadId": thread}

    def original_sent(self, timestamp=INITIAL_SEND, thread="original-thread"):
        self.threads[thread] = [gmail_message("original-sent", timestamp, **{"Message-ID": ORIGINAL_HEADER})]

    def recipient_replied(self, when, **headers):
        self.threads["original-thread"].append(
            gmail_message("inbound", when, sender=RECIPIENT, recipient=ACCOUNT, labels=["INBOX"], **headers)
        )


@pytest.fixture
def outreach(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=INITIAL_SEND - timedelta(days=1))
    monkeypatch.setattr(followups, "_utc_now", lambda: clock.now)
    monkeypatch.setattr(followups.config, "load_profile", lambda: {"outreach": {"signature": "Taylor Example"}})
    conn = init_db(tmp_path / "outreach.db")
    conn.execute(
        "INSERT INTO jobs (url, title, company, applied_at) VALUES (?, 'Engineer', 'Example', ?)",
        (JOB, clock.now.isoformat()),
    )
    conn.execute(
        "INSERT INTO outreach_batches (id, job_url, status, created_at, updated_at) "
        "VALUES ('batch', ?, 'drafted', ?, ?)",
        (JOB, clock.now.isoformat(), clock.now.isoformat()),
    )
    conn.execute(
        "INSERT INTO outreach_recipients "
        "(id, batch_id, apollo_person_id, first_name, email, email_status, status, subject, body_text, "
        "gmail_account_email, gmail_draft_id, gmail_thread_id, gmail_message_id_header, created_at, updated_at) "
        "VALUES ('pat', 'batch', 'person-1', 'Pat', ?, 'verified', 'drafted', 'Example Engineer role', "
        "'Original email', ?, 'original-draft', 'original-thread', ?, ?, ?)",
        (RECIPIENT, ACCOUNT, ORIGINAL_HEADER, clock.now.isoformat(), clock.now.isoformat()),
    )
    conn.commit()
    followups.enable_for_account(ACCOUNT, conn)
    return conn, clock, FakeGmail()


def current(conn):
    return get_batch("batch", conn)["recipients"][0]["followup"]


def ready_followups(conn):
    return [item for item in load_notifications(conn)["items"] if item["kind"] == "followups"]


def prepare_ready(outreach):
    conn, clock, gmail = outreach
    gmail.original_sent()
    clock.now = INITIAL_SEND + timedelta(hours=48)
    followups.sync_followups(conn=conn, gmail=gmail)
    assert current(conn)["status"] == "ready"


def test_save_followup_only_while_ready(outreach):
    conn, _, gmail = outreach
    prepare_ready(outreach)
    save_draft("pat", "New reply", followup=True, conn=conn)
    assert current(conn)["body_text"] == "New reply"
    assert current(conn)["status"] == "ready"
    assert not gmail.deliveries
    review(conn, gmail, "skip")
    with pytest.raises(RuntimeError):
        save_draft("pat", "Late edit", followup=True, conn=conn)


def review(conn, gmail, action):
    followups.review_followup(
        "pat",
        action,
        body_text="Edited follow-up",
        confirmed_account=ACCOUNT,
        confirmed=True,
        conn=conn,
        gmail=gmail,
    )


def test_waits_for_verified_send_and_48_hours_including_weekends(outreach):
    conn, clock, gmail = outreach
    gmail.threads["original-thread"] = [gmail_message("scheduled", INITIAL_SEND, labels=["SCHEDULED"])]
    followups.sync_followups(conn=conn, gmail=gmail)
    assert current(conn)["status"] == "waiting_to_send"
    assert current(conn)["due_at"] is None

    gmail.original_sent()
    clock.now = INITIAL_SEND + timedelta(hours=47, minutes=55)
    followups.sync_followups(conn=conn, gmail=gmail)
    assert current(conn)["status"] == "waiting_for_reply"
    assert ready_followups(conn) == []

    clock.now += timedelta(minutes=5)
    followups.sync_followups(conn=conn, gmail=gmail)
    data = current(conn)
    assert data["status"] == "ready"
    assert data["original_sent_at"] == INITIAL_SEND.isoformat()
    assert "Engineer" in data["body_text"] and "Taylor Example" in data["body_text"]
    assert [(item["recipient_id"], item["count"]) for item in ready_followups(conn)] == [("pat", 1)]
    assert load_dashboard_jobs(conn)[0]["outreach_summary"]["followups_ready"] == 1
    assert gmail.deliveries == []


def test_preserves_opt_in_cutoff_and_excludes_previous_sends(outreach):
    conn, clock, gmail = outreach
    gmail.original_sent(clock.now - timedelta(minutes=1))
    clock.now = INITIAL_SEND + timedelta(days=5)
    followups.enable_for_account(ACCOUNT, conn)
    followups.sync_followups(conn=conn, gmail=gmail)
    assert current(conn)["status"] == "stopped"
    assert ready_followups(conn) == []


def test_enrolls_existing_draft_then_finds_its_changed_thread_after_dashboard_downtime(outreach):
    conn, clock, gmail = outreach
    conn.execute("UPDATE outreach_recipients SET gmail_thread_id = NULL, gmail_message_id_header = NULL")
    conn.commit()
    gmail.drafts["original-draft"] = {
        **gmail_message("old-draft", clock.now, labels=["DRAFT"], **{"Message-ID": ORIGINAL_HEADER}),
        "threadId": "original-thread",
    }
    followups.sync_followups(conn=conn, gmail=gmail)
    assert current(conn)["status"] == "waiting_to_send"

    gmail.drafts.clear()
    gmail.original_sent(thread="different-thread")
    gmail.sent_threads[ORIGINAL_HEADER] = "different-thread"
    clock.now = INITIAL_SEND + timedelta(days=7)
    followups.sync_followups(conn=conn, gmail=gmail)
    assert current(conn)["status"] == "ready"
    assert current(conn)["thread_id"] == "different-thread"


def test_unverified_original_recipient_never_becomes_ready(outreach):
    conn, clock, gmail = outreach
    clock.now = INITIAL_SEND + timedelta(days=7)
    gmail.threads["original-thread"] = [
        gmail_message(
            "original-sent",
            INITIAL_SEND,
            recipient="someone-else@example.com",
            **{"Message-ID": ORIGINAL_HEADER},
        )
    ]
    followups.sync_followups(conn=conn, gmail=gmail)
    assert current(conn)["status"] == "unavailable"
    assert gmail.deliveries == []


@pytest.mark.parametrize("action", ["send", "create_draft"])
def test_reply_arriving_during_review_blocks_both_gmail_actions(outreach, action):
    prepare_ready(outreach)
    conn, clock, gmail = outreach
    gmail.recipient_replied(clock.now)
    with pytest.raises(RuntimeError, match="conversation changed"):
        review(conn, gmail, action)
    assert current(conn)["status"] == "replied"
    assert ready_followups(conn) == []
    assert gmail.deliveries == []


def test_sent_manual_followup_removes_queue_and_later_automatic_reply_closes_thread(outreach):
    prepare_ready(outreach)
    conn, clock, gmail = outreach
    clock.now += timedelta(minutes=5)
    gmail.threads["original-thread"].append(
        gmail_message(
            "manual-followup",
            clock.now,
            **{"In-Reply-To": ORIGINAL_HEADER},
        )
    )
    followups.sync_followups(conn=conn, gmail=gmail)
    assert current(conn)["status"] == "sent"
    assert ready_followups(conn) == []
    clock.now += timedelta(minutes=5)
    gmail.recipient_replied(clock.now, **{"Auto-Submitted": "auto-replied"})
    followups.sync_followups(conn=conn, gmail=gmail)
    assert current(conn)["status"] == "stopped"
    assert current(conn)["replied_at"] == clock.now.isoformat()


@pytest.mark.parametrize("action, expected", [("send", "sent"), ("create_draft", "drafted"), ("skip", "skipped")])
def test_only_explicit_action_resolves_ready_item_once(outreach, action, expected):
    prepare_ready(outreach)
    conn, _, gmail = outreach

    def double_submit(_):
        with pytest.raises(RuntimeError, match="no longer ready"):
            review(conn, gmail, action)

    gmail.on_deliver = double_submit
    review(conn, gmail, action)
    assert current(conn)["status"] == expected
    assert ready_followups(conn) == []
    assert len(gmail.deliveries) == (0 if action == "skip" else 1)
    if gmail.deliveries:
        delivery = gmail.deliveries[0]
        assert delivery["subject"] == "Example Engineer role"
        assert delivery["reply_to"] == ORIGINAL_HEADER
        assert delivery["body_text"] == "Edited follow-up"


@pytest.mark.parametrize("action, uncertain", [("send", "uncertain_send"), ("create_draft", "uncertain_draft")])
def test_ambiguous_gmail_writes_reconcile_without_retrying(outreach, action, uncertain):
    prepare_ready(outreach)
    conn, clock, gmail = outreach

    def write_then_disconnect(data):
        if action == "send":
            gmail.threads["original-thread"].append(
                gmail_message(
                    "sent-reply",
                    clock.now,
                    **{
                        "Message-ID": data["message_id"],
                        "In-Reply-To": ORIGINAL_HEADER,
                    },
                )
            )
        else:
            gmail.reply_drafts[data["message_id"]] = {
                "id": "gmail-incomplete",
                "message": {"threadId": data["thread_id"]},
            }
        raise TimeoutError

    gmail.on_deliver = write_then_disconnect
    with pytest.raises(RuntimeError, match="may have completed"):
        review(conn, gmail, action)
    assert current(conn)["status"] == uncertain
    with pytest.raises(RuntimeError, match="no longer ready"):
        review(conn, gmail, action)
    clock.now += timedelta(minutes=5)
    followups.sync_followups(conn=conn, gmail=gmail)
    assert current(conn)["status"] == ("sent" if action == "send" else "drafted")
    assert len(gmail.deliveries) == 1


def test_uncertain_send_can_be_returned_to_review_after_confirmed_gmail_check(outreach):
    prepare_ready(outreach)
    conn, clock, gmail = outreach

    def discordant_result(_):
        raise TimeoutError

    gmail.on_deliver = discordant_result
    with pytest.raises(RuntimeError, match="may have completed"):
        review(conn, gmail, "send")
    with pytest.raises(ValueError, match="Wait two minutes"):
        review(conn, gmail, "reset")
    clock.now += timedelta(minutes=2)
    review(conn, gmail, "reset")
    assert current(conn)["status"] == "ready"
    assert current(conn)["body_text"] == "Edited follow-up"
    assert len(gmail.deliveries) == 1


def test_expired_credentials_leave_draft_ready_and_block_delivery(outreach, monkeypatch):
    prepare_ready(outreach)
    conn, _, _ = outreach

    def expired_credentials():
        raise RuntimeError("Reconnect Gmail")

    monkeypatch.setattr(followups, "followup_account", lambda: ACCOUNT)
    monkeypatch.setattr(followups, "GmailFollowupClient", expired_credentials)
    with pytest.raises(RuntimeError, match="Reconnect Gmail"):
        followups.review_followup(
            "pat",
            "send",
            body_text="Thanks",
            confirmed_account=ACCOUNT,
            confirmed=True,
            conn=conn,
        )
    assert current(conn)["status"] == "ready"


def test_unapplied_and_wrong_account_prevent_delivery(outreach):
    prepare_ready(outreach)
    conn, _, gmail = outreach
    with pytest.raises(ValueError, match="Confirm the Gmail account"):
        followups.review_followup(
            "pat",
            "create_draft",
            body_text="Thanks",
            confirmed_account="other@gmail.com",
            conn=conn,
            gmail=gmail,
        )
    conn.execute("UPDATE jobs SET applied_at = NULL WHERE url = ?", (JOB,))
    cancel_for_job(JOB, conn)
    assert current(conn)["status"] == "stopped"
    assert ready_followups(conn) == []
    assert gmail.deliveries == []


def test_initial_draft_notifications_group_unexported_recipients_per_job(outreach):
    conn, clock, _ = outreach
    conn.execute("UPDATE outreach_batches SET status = 'ready_for_review'")
    for recipient_id, status in [("alex", "ready"), ("jamie", "needs_edit"), ("lee", "excluded")]:
        conn.execute(
            "INSERT INTO outreach_recipients (id, batch_id, apollo_person_id, email, email_status, "
            "status, subject, body_text, created_at, updated_at) VALUES (?, 'batch', ?, ?, 'verified', ?, "
            "'Example Engineer role', 'Draft body', ?, ?)",
            (
                recipient_id,
                recipient_id,
                f"{recipient_id}@example.com",
                status,
                clock.now.isoformat(),
                clock.now.isoformat(),
            ),
        )
    conn.commit()
    items = load_notifications(conn)["items"]
    assert items == [{
        "id": f"outreach_drafts:{JOB}",
        "kind": "outreach_drafts",
        "job_url": JOB,
        "job_title": "Engineer",
        "company": "Example",
        "applied_tab": "drafts_done",
        "recipient_id": "alex",
        "count": 2,
        "needs_edit": 1,
        "created_at": clock.now.isoformat(),
    }]
    assert load_dashboard_jobs(conn)[0]["outreach_summary"]["drafts_ready"] == 2


def test_followup_schema_upgrade_preserves_existing_outreach(tmp_path):
    path = tmp_path / "legacy.db"
    conn = init_db(path)
    conn.execute("DROP TABLE outreach_followups")
    conn.execute("DROP TABLE outreach_followup_accounts")
    for column in ("gmail_thread_id", "gmail_message_id_header", "draft_edited"):
        conn.execute(f"ALTER TABLE outreach_recipients DROP COLUMN {column}")
    conn.execute(
        "INSERT INTO outreach_recipients (id, batch_id, apollo_person_id, gmail_draft_id, apollo_message_id, "
        "created_at, updated_at) VALUES ('old', 'batch', 'person', 'original-draft', 'apollo-id', 'now', 'now')"
    )
    conn.commit()
    upgraded = init_db(path)
    row = upgraded.execute("SELECT * FROM outreach_recipients WHERE id = 'old'").fetchone()
    assert row["gmail_draft_id"] == "original-draft"
    assert row["apollo_message_id"] == "apollo-id"
    assert row["draft_edited"] == 0
    assert row["gmail_thread_id"] is None
    assert upgraded.execute("SELECT COUNT(*) FROM outreach_followups").fetchone()[0] == 0


@pytest.mark.parametrize("action", ["send", "create_draft"])
def test_gmail_replies_use_the_original_thread_subject_and_rfc_headers(action):
    calls = []

    class Service:
        def users(self):
            return self

        def drafts(self):
            return self

        def messages(self):
            return self

        def create(self, **kwargs):
            calls.append(("create_draft", kwargs))
            return self

        def send(self, **kwargs):
            calls.append(("send", kwargs))
            return self

        def execute(self):
            return {}

    client = GmailFollowupClient.__new__(GmailFollowupClient)
    client._service = Service()
    client.email = ACCOUNT
    client.deliver_reply(
        action=action,
        recipient_email=RECIPIENT,
        subject="Example Engineer role",
        body_text="Follow-up",
        message_id="<followup@rolesail.local>",
        thread_id="original-thread",
        reply_to=ORIGINAL_HEADER,
        references="<earlier@example.com>",
    )
    called, kwargs = calls[0]
    assert called == action
    message = kwargs["body"]["message"] if action == "create_draft" else kwargs["body"]
    assert message["threadId"] == "original-thread"
    decoded = BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(message["raw"]))
    assert decoded["Subject"] == "Example Engineer role"
    assert decoded["In-Reply-To"] == ORIGINAL_HEADER
    assert decoded["References"] == f"<earlier@example.com> {ORIGINAL_HEADER}"
