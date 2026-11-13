import threading
from types import SimpleNamespace

import pytest

from rolesail import config
from rolesail.apply import extension
from rolesail.apply.extension import (
    authenticate,
    build_fill_plan,
    create_pairing_code,
    exchange_pairing_code,
    normalize_page_url,
    record_fill_result,
)
from rolesail.database import init_db


def _profile(*, autofill_eeo: bool = False) -> dict:
    return {
        "personal": {
            "full_name": "Ada Lovelace",
            "email": "ada@example.com",
            "country": "United Kingdom",
        },
        "work_authorization": {"require_sponsorship": "No"},
        "experience": {"years_of_experience_total": 5},
        "eeo_voluntary": {"gender": "Woman"},
        "application": {"autofill_eeo": autofill_eeo, "citizenship": "British"},
    }


def _job(conn) -> None:
    conn.execute(
        "INSERT INTO jobs (url, application_url, title, company) VALUES (?, ?, ?, ?)",
        (
            "https://example.com/jobs/123",
            "https://boards.greenhouse.io/example/jobs/123?gh_src=campaign",
            "Engineer",
            "Example",
        ),
    )
    conn.commit()


def test_extension_pairing_tokens_are_one_time(tmp_path):
    conn = init_db(tmp_path / "extension.db")
    server = SimpleNamespace(extension_pairing_lock=threading.Lock(), extension_pairing_codes={})

    pairing = create_pairing_code(server)
    credentials = exchange_pairing_code(server, pairing["code"], conn)

    assert authenticate(credentials["token"], conn) == credentials["client_id"]
    with pytest.raises(PermissionError, match="invalid or expired"):
        exchange_pairing_code(server, pairing["code"], conn)
    with pytest.raises(PermissionError, match="not paired"):
        authenticate("not-a-token", conn)


def test_fill_plan_matches_job_and_uses_deterministic_profile_fields(tmp_path, monkeypatch):
    conn = init_db(tmp_path / "fill.db")
    _job(conn)
    monkeypatch.setattr(config, "load_profile", lambda: _profile())
    payload = {
        "page_url": "https://job-boards.greenhouse.io/example/jobs/123?utm_source=test",
        "fields": [
            {"field_id": "name", "type": "text", "label": "Full name"},
            {"field_id": "email", "type": "email", "autocomplete": "email"},
            {"field_id": "sponsor", "type": "checkbox", "label": "Do you require sponsorship?"},
            {"field_id": "gender", "type": "select", "label": "Gender", "options": [{"value": "woman", "label": "Woman"}]},
            {"field_id": "citizenship", "type": "text", "label": "Country of citizenship"},
            {"field_id": "mystery", "type": "text", "label": "Favorite color"},
            {"field_id": "password", "type": "password", "label": "Password"},
        ],
    }

    plan = build_fill_plan(payload, conn)
    operations = {operation["field_id"]: operation for operation in plan["operations"]}

    assert plan["matched_job"]["url"] == "https://example.com/jobs/123"
    assert operations["name"]["value"] == "Ada Lovelace"
    assert operations["email"]["value"] == "ada@example.com"
    assert operations["sponsor"]["value"] == "false"
    assert operations["citizenship"]["value"] == "British"
    assert "gender" not in operations
    assert "password" not in operations
    assert plan["unresolved_field_ids"] == ["gender", "mystery"]

    result = record_fill_result(
        {
            "run_id": plan["run_id"],
            "filled_count": 3,
            "generated_count": 0,
            "unresolved_count": 2,
            "failed_count": 0,
        },
        conn,
    )
    assert result == {"updated": True}
    row = conn.execute("SELECT completed_at, filled_count FROM extension_fill_runs").fetchone()
    assert row["completed_at"]
    assert row["filled_count"] == 3


def test_eeo_autofill_requires_explicit_opt_in(tmp_path, monkeypatch):
    conn = init_db(tmp_path / "eeo.db")
    monkeypatch.setattr(config, "load_profile", lambda: _profile(autofill_eeo=True))

    plan = build_fill_plan(
        {
            "page_url": "https://example.org/apply",
            "fields": [
                {
                    "field_id": "gender",
                    "type": "select",
                    "label": "Gender",
                    "options": [{"value": "woman", "label": "Woman"}],
                }
            ],
        },
        conn,
    )

    assert plan["operations"][0]["value"] == "woman"
    assert plan["warnings"]


def test_normalize_page_url_removes_fragment_and_tracking_parameters():
    assert normalize_page_url("HTTPS://Example.com/jobs/1/?utm_source=x&keep=yes#apply") == (
        "https://example.com/jobs/1?keep=yes"
    )


def test_jev_uses_typed_choice_questions_and_confidence_threshold(monkeypatch):
    captured = {}

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "model": "jev-latest",
                "answers": {
                    "field-1": {"type": "choice", "choice": "email", "confidence": 0.91},
                    "field-2": {"type": "choice", "choice": "phone", "confidence": 0.50},
                },
                "usage": {"input_tokens": 50, "output_tokens": 4},
            }

    def post(url, **kwargs):
        captured["url"] = url
        captured.update(kwargs)
        return Response()

    usage_calls = []
    monkeypatch.setenv("TYPESAFE_API_KEY", "test-key")
    monkeypatch.setattr(extension.httpx, "post", post)
    monkeypatch.setattr("rolesail.usage.record_usage", lambda **kwargs: usage_calls.append(kwargs))

    result = extension._jev_classify(
        [
            {"field_id": "field-1", "type": "text", "label": "Contact"},
            {"field_id": "field-2", "type": "text", "label": "Telephone"},
        ],
        ["email", "phone"],
    )

    assert result == {"field-1": "email"}
    assert captured["url"] == "https://api.typesafe.ai/v1/systemone"
    assert captured["json"]["model"] == "jev-latest"
    assert captured["json"]["questions"]["field-1"]["type"] == "choice"
    assert usage_calls[0]["tokens"] == {"input": 50, "output": 4}
