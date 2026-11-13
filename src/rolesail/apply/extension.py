"""Local browser-extension protocol for review-gated application form filling."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import httpx

from rolesail import config
from rolesail.database import get_connection, init_db

log = logging.getLogger(__name__)

MAX_FIELDS = 120
MAX_FIELD_TEXT = 1000
PAIRING_TTL = timedelta(minutes=10)
JEV_CONFIDENCE = 0.85
_TRACKING_QUERY_KEYS = {"source", "src", "gh_src", "lever-source", "utm_campaign", "utm_content", "utm_medium", "utm_source"}

_ALIASES: dict[str, tuple[str, ...]] = {
    "full_name": ("full name", "legal name", "your name", "candidate name"),
    "first_name": ("first name", "given name", "firstname", "fname"),
    "last_name": ("last name", "family name", "surname", "lastname", "lname"),
    "preferred_name": ("preferred name", "nickname"),
    "pronouns": ("pronouns",),
    "email": ("email", "email address", "e-mail"),
    "phone": ("phone", "phone number", "mobile", "telephone"),
    "address": ("street address", "address line 1", "address"),
    "city": ("city", "town"),
    "province_state": ("state", "province", "state/province", "region"),
    "country": ("country", "country of residence", "current country"),
    "postal_code": ("postal code", "zip code", "zipcode", "zip"),
    "linkedin_url": ("linkedin", "linkedin profile", "linkedin url"),
    "github_url": ("github", "github profile", "github url"),
    "portfolio_url": ("portfolio", "portfolio url"),
    "website_url": ("website", "personal website", "website url"),
    "years_experience": ("years of experience", "total experience", "years experience"),
    "current_title": ("current title", "current job title"),
    "employer": ("current employer", "current company", "employer", "company name"),
    "employment_title": ("job title", "position title", "role title"),
    "employment_start": ("employment start", "job start date", "start month"),
    "employment_end": ("employment end", "job end date", "end month"),
    "school": ("school", "university", "college", "institution"),
    "degree": ("degree", "qualification"),
    "discipline": ("field of study", "major", "discipline"),
    "education_start": ("education start", "school start"),
    "education_end": ("graduation date", "graduation year", "education end", "school end"),
    "salary": ("salary expectation", "expected salary", "desired salary"),
    "start_date": ("start date", "available start", "earliest start", "availability"),
    "work_authorized": ("authorized to work", "legally authorized", "work authorization"),
    "sponsorship": ("require sponsorship", "need sponsorship", "visa sponsorship", "sponsorship"),
    "work_permit_type": ("work permit type", "visa type", "immigration status"),
    "clearance": ("security clearance", "clearance"),
    "relocation": ("willing to relocate", "relocation"),
    "gender": ("gender", "sex"),
    "race_ethnicity": ("race", "ethnicity", "race/ethnicity"),
    "veteran_status": ("veteran", "veteran status"),
    "disability_status": ("disability", "disability status"),
    "citizenship": ("citizenship", "citizen of", "nationality", "country of origin"),
    "referral_source": ("how did you hear", "referral source", "how you heard"),
    "resume": ("resume", "résumé", "cv", "curriculum vitae"),
}
_SENSITIVE_KEYS = (
    "citizenship",
    "work_authorized",
    "sponsorship",
    "work_permit_type",
    "clearance",
    "gender",
    "race_ethnicity",
    "veteran_status",
    "disability_status",
)
_SENSITIVE_TERMS = ("gender", "sex", "race", "ethnic", "veteran", "disability", "citizen", "nationality", "national origin", "country of origin", "visa", "sponsor", "clearance", "authorized to work", "legally entitled")
_GENERATIVE_HINTS = ("why", "describe", "tell us", "explain", "interest", "motivation", "anything else", "cover letter")


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _bounded_text(
    value: object,
    name: str,
    *,
    required: bool = False,
    max_length: int = MAX_FIELD_TEXT,
) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be text")  # noqa: TRY004 -- HTTP validation error
    value = value.strip()
    if required and not value:
        raise ValueError(f"{name} is required")
    if len(value) > max_length:
        raise ValueError(f"{name} is too long")
    return value


def normalize_page_url(raw_url: object) -> str:
    """Normalize a browser page URL for safe comparison with stored jobs."""
    url = _bounded_text(raw_url, "Page URL", required=True)
    if len(url) > 2048:
        raise ValueError("Page URL is too long")
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Page URL must be an HTTP(S) URL without credentials")
    query = urlencode(
        [(key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True) if key.lower() not in _TRACKING_QUERY_KEYS]
    )
    path = (parsed.path or "/").rstrip("/") or "/"
    return urlunparse((parsed.scheme.lower(), parsed.netloc.lower(), path, "", query, ""))


def _url_identity(url: str) -> tuple[str, str, str]:
    normalized = normalize_page_url(url)
    parsed = urlparse(normalized)
    return parsed.netloc, parsed.path, parsed.query


def _greenhouse_job_id(url: str) -> str | None:
    parsed = urlparse(url)
    if "greenhouse.io" not in (parsed.hostname or "").lower():
        return None
    match = re.search(r"/jobs/(\d+)(?:/|$)", parsed.path)
    if match:
        return match.group(1)
    query = dict(parse_qsl(parsed.query))
    token = query.get("token") or query.get("gh_jid")
    return token if token and token.isdigit() else None


def find_job(page_url: str, conn: sqlite3.Connection | None = None) -> sqlite3.Row | None:
    """Find a dashboard job by its discovery or canonical application URL."""
    conn = conn or get_connection()
    target = _url_identity(page_url)
    target_greenhouse_id = _greenhouse_job_id(page_url)
    rows = conn.execute(
        "SELECT url, application_url, title, company, full_description, description, tailored_resume_path "
        "FROM jobs"
    ).fetchall()
    for row in rows:
        for candidate in (row["url"], row["application_url"]):
            if not candidate:
                continue
            try:
                if _url_identity(candidate) == target or (
                    target_greenhouse_id and _greenhouse_job_id(candidate) == target_greenhouse_id
                ):
                    return row
            except ValueError:
                continue
    return None


def create_pairing_code(server, *, name: str = "RoleSail Chrome extension") -> dict:
    """Create a short-lived code kept only in dashboard process memory."""
    code = f"{secrets.randbelow(1_000_000):06d}"
    expires = datetime.now(UTC) + PAIRING_TTL
    with server.extension_pairing_lock:
        server.extension_pairing_codes = {
            existing: pairing
            for existing, pairing in server.extension_pairing_codes.items()
            if pairing["expires_at"] >= datetime.now(UTC)
        }
        server.extension_pairing_codes[code] = {"expires_at": expires, "name": name}
    return {"code": code, "expires_at": expires.isoformat()}


def exchange_pairing_code(server, code: object, conn: sqlite3.Connection | None = None) -> dict:
    """Exchange a one-time pairing code for a persistent opaque bearer token."""
    code = _bounded_text(code, "Pairing code", required=True)
    with server.extension_pairing_lock:
        pairing = server.extension_pairing_codes.pop(code, None)
    if not pairing or pairing["expires_at"] < datetime.now(UTC):
        raise PermissionError("Pairing code is invalid or expired")
    token = secrets.token_urlsafe(32)
    client_id = str(uuid.uuid4())
    conn = conn or get_connection()
    conn.execute(
        "INSERT INTO extension_clients (id, token_hash, name, created_at) VALUES (?, ?, ?, ?)",
        (client_id, hashlib.sha256(token.encode()).hexdigest(), pairing["name"], _now()),
    )
    conn.commit()
    return {"token": token, "client_id": client_id}


def authenticate(token: object, conn: sqlite3.Connection | None = None) -> str:
    """Authenticate an extension token and return its client ID."""
    token = _bounded_text(token, "Bearer token", required=True)
    conn = conn or get_connection()
    digest = hashlib.sha256(token.encode()).hexdigest()
    row = conn.execute(
        "SELECT id FROM extension_clients WHERE token_hash = ? AND revoked_at IS NULL", (digest,)
    ).fetchone()
    if not row:
        raise PermissionError("Extension is not paired with this dashboard")
    conn.execute("UPDATE extension_clients SET last_used_at = ? WHERE id = ?", (_now(), row["id"]))
    conn.commit()
    return str(row["id"])


def _profile_values() -> tuple[dict[str, object], bool]:
    profile = config.load_profile()
    personal = profile.get("personal", {}) if isinstance(profile.get("personal"), dict) else {}
    work = profile.get("work_authorization", {}) if isinstance(profile.get("work_authorization"), dict) else {}
    experience = profile.get("experience", {}) if isinstance(profile.get("experience"), dict) else {}
    compensation = profile.get("compensation", {}) if isinstance(profile.get("compensation"), dict) else {}
    availability = profile.get("availability", {}) if isinstance(profile.get("availability"), dict) else {}
    eeo = profile.get("eeo_voluntary", {}) if isinstance(profile.get("eeo_voluntary"), dict) else {}
    application = profile.get("application", {}) if isinstance(profile.get("application"), dict) else {}
    employment = application.get("employment_history", [])
    employment = employment[0] if isinstance(employment, list) and employment and isinstance(employment[0], dict) else {}
    education = application.get("education_history", [])
    education = education[0] if isinstance(education, list) and education and isinstance(education[0], dict) else {}
    full_name = str(personal.get("full_name") or "").strip()
    names = full_name.split(maxsplit=1)
    values: dict[str, object] = {
        "full_name": full_name,
        "first_name": personal.get("first_name") or (names[0] if names else ""),
        "last_name": personal.get("last_name") or (names[1] if len(names) > 1 else ""),
        "preferred_name": personal.get("preferred_name"),
        "pronouns": personal.get("pronouns"),
        "email": personal.get("email"), "phone": personal.get("phone"), "address": personal.get("address"),
        "city": personal.get("city"), "province_state": personal.get("province_state"), "country": personal.get("country"),
        "postal_code": personal.get("postal_code"), "linkedin_url": personal.get("linkedin_url"),
        "github_url": personal.get("github_url"), "portfolio_url": personal.get("portfolio_url"), "website_url": personal.get("website_url"),
        "years_experience": experience.get("years_of_experience_total"),
        "current_title": experience.get("current_title") or experience.get("current_job_title"),
        "employer": employment.get("company") or experience.get("current_company"),
        "employment_title": employment.get("title") or experience.get("current_title") or experience.get("current_job_title"),
        "employment_start": employment.get("start_date"), "employment_end": employment.get("end_date"),
        "school": education.get("school"), "degree": education.get("degree"), "discipline": education.get("discipline"),
        "education_start": education.get("start_date"), "education_end": education.get("end_date"),
        "salary": compensation.get("salary_expectation"), "start_date": availability.get("earliest_start_date"),
        "work_authorized": work.get("legally_authorized_to_work"), "sponsorship": work.get("require_sponsorship"),
        "work_permit_type": work.get("work_permit_type"),
        "clearance": application.get("security_clearance"), "relocation": application.get("willing_to_relocate"),
        "citizenship": application.get("citizenship"), "gender": eeo.get("gender"),
        "race_ethnicity": eeo.get("race_ethnicity"), "veteran_status": eeo.get("veteran_status"),
        "disability_status": eeo.get("disability_status"),
        "referral_source": personal.get("referral_source"),
    }
    return values, application.get("autofill_eeo") is True


def _field_text(field: dict) -> str:
    return " ".join(str(field.get(key) or "") for key in ("label", "name", "id", "placeholder", "autocomplete")).strip().lower()


def _classify(field: dict) -> str | None:
    text = _field_text(field)
    autocomplete = str(field.get("autocomplete") or "").lower()
    autocomplete_map = {
        "name": "full_name", "given-name": "first_name", "family-name": "last_name", "email": "email", "tel": "phone",
        "street-address": "address", "address-line1": "address", "address-level2": "city", "address-level1": "province_state",
        "country": "country", "country-name": "country", "postal-code": "postal_code", "url": "website_url",
    }
    if autocomplete in autocomplete_map:
        return autocomplete_map[autocomplete]
    ordered_keys = [*_SENSITIVE_KEYS, *(key for key in _ALIASES if key not in _SENSITIVE_KEYS)]
    for key in ordered_keys:
        aliases = _ALIASES[key]
        if any(alias in text for alias in aliases):
            return key
    return None


def _is_sensitive_field(field: dict) -> bool:
    key = _classify(field)
    text = _field_text(field)
    return key in _SENSITIVE_KEYS or any(term in text for term in _SENSITIVE_TERMS)


def _option_value(options: object, value: object) -> str | None:
    if not isinstance(options, list):
        return None
    sought = str(value or "").strip().casefold()
    if not sought:
        return None
    yes = sought in {"yes", "true", "1"} or sought.startswith("yes")
    no = sought in {"no", "false", "0"} or sought.startswith("no")
    candidates = []
    for option in options[:100]:
        if not isinstance(option, dict):
            continue
        label = str(option.get("label") or option.get("value") or "").strip()
        normalized = label.casefold()
        if normalized == sought:
            return str(option.get("value") or label)
        if sought in normalized or normalized in sought:
            candidates.append(str(option.get("value") or label))
        if yes and normalized in {"yes", "true"}:
            return str(option.get("value") or label)
        if no and normalized in {"no", "false"}:
            return str(option.get("value") or label)
    return candidates[0] if len(candidates) == 1 else None


def _boolean_value(value: object) -> bool | None:
    if isinstance(value, bool):
        return value
    normalized = str(value or "").strip().casefold()
    if normalized in {"yes", "true", "1"} or normalized.startswith("yes"):
        return True
    if normalized in {"no", "false", "0"} or normalized.startswith("no"):
        return False
    return None


def _field_option_value(field: dict, value: object) -> str | None:
    if str(field.get("type") or "").lower() == "checkbox":
        boolean = _boolean_value(value)
        if boolean is not None:
            return "true" if boolean else "false"
    return _option_value(field.get("options"), value)


def _text_value(value: object) -> str:
    if isinstance(value, bool):
        return "Yes" if value else "No"
    return str(value)


def _question_key(question: str) -> str:
    normalized = re.sub(r"\s+", " ", question.strip().casefold())
    return hashlib.sha256(normalized.encode()).hexdigest()


def _extract_json(text: str) -> object:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE)
    start = min((pos for pos in (text.find("{"), text.find("[")) if pos >= 0), default=-1)
    if start < 0:
        raise ValueError("Model did not return JSON")
    return json.loads(text[start:])


def _jev_classify(fields: list[dict], allowed_keys: list[str]) -> dict[str, str]:
    api_key = os.environ.get("TYPESAFE_API_KEY", "").strip()
    if not api_key or not fields:
        return {}
    endpoint = os.environ.get("JEV_API_URL", "https://api.typesafe.ai/v1/systemone").strip()
    model = os.environ.get("JEV_MODEL", "jev-latest").strip()
    fields = fields[:40]
    state = {
        "task": "Classify application form fields. Never infer or return candidate values.",
        "canonical_definitions": {key: list(_ALIASES[key]) for key in allowed_keys},
        "fields": {
            field["field_id"]: {
                "text": _field_text(field),
                "type": field.get("type"),
                "options": field.get("options", []),
            }
            for field in fields
        },
    }
    criteria = {key: None for key in allowed_keys} | {
        "unmapped": "The field does not clearly represent any canonical key."
    }
    questions = {
        field["field_id"]: {
            "type": "choice",
            "instructions": (
                f"Which canonical key best describes fields.{field['field_id']}? "
                "Choose unmapped when the meaning is ambiguous."
            ),
            "criteria": criteria,
        }
        for field in fields
    }
    try:
        response = httpx.post(
            endpoint,
            headers={"Authorization": f"Bearer {api_key}"},
            json={"model": model, "state": state, "questions": questions},
            timeout=30,
        )
        response.raise_for_status()
        data = response.json()
        accepted = {}
        answers = data.get("answers", {}) if isinstance(data, dict) else {}
        if isinstance(answers, dict):
            for field_id, answer in answers.items():
                if isinstance(answer, dict):
                    key, confidence = answer.get("choice"), answer.get("confidence", 0)
                else:
                    key, confidence = None, 0
                if key in allowed_keys and isinstance(confidence, int | float) and confidence >= JEV_CONFIDENCE:
                    accepted[str(field_id)] = str(key)
        from rolesail.usage import record_usage
        usage = data.get("usage", {}) if isinstance(data, dict) else {}
        record_usage(provider="typesafe", model=str(data.get("model") or model), tokens={"input": usage.get("input_tokens"), "output": usage.get("output_tokens")}, stage="application_form_mapping")
        return accepted
    except Exception as exc:  # noqa: BLE001 -- optional provider must never block deterministic filling
        log.warning("Optional Jev form mapping failed: %s", type(exc).__name__)
        return {}


def _generate_answers(fields: list[dict], job: sqlite3.Row, conn: sqlite3.Connection) -> dict[str, str]:
    answers: dict[str, str] = {}
    uncached: list[dict] = []
    for field in fields:
        question = str(field.get("label") or field.get("name") or "").strip()
        key = _question_key(question)
        cached = conn.execute(
            "SELECT answer FROM application_answers WHERE job_url = ? AND question_key = ?", (job["url"], key)
        ).fetchone()
        if cached:
            answers[field["field_id"]] = cached["answer"]
        else:
            uncached.append({**field, "question": question, "question_key": key})
    if not uncached:
        return answers
    profile = config.load_profile()
    application = profile.get("application", {}) if isinstance(profile.get("application"), dict) else {}
    outreach = profile.get("outreach", {}) if isinstance(profile.get("outreach"), dict) else {}
    resume_text = ""
    tailored = job["tailored_resume_path"]
    if tailored:
        text_path = Path(tailored).with_suffix(".txt")
        if text_path.is_file():
            resume_text = text_path.read_text(encoding="utf-8", errors="replace")[:12000]
    prompt = {
        "instruction": "Answer the application questions factually and concisely in the candidate's writing style. Do not invent experience. Return only a JSON object mapping each id to its answer.",
        "questions": [{"id": item["field_id"], "question": item["question"]} for item in uncached],
        "job": {"title": job["title"], "company": job["company"], "description": (job["full_description"] or job["description"] or "")[:12000]},
        "candidate_profile": {key: value for key, value in profile.items() if key not in {"personal", "eeo_voluntary"}},
        "writing_samples": application.get("writing_samples") or outreach.get("writing_samples") or [],
        "tailored_resume": resume_text,
    }
    try:
        from rolesail.llm import get_client
        from rolesail.usage import usage_context
        with usage_context(stage="application_answer_generation"):
            result = _extract_json(get_client().ask(json.dumps(prompt), max_tokens=1600))
        if not isinstance(result, dict):
            return answers
        now = _now()
        for item in uncached:
            answer = result.get(item["field_id"])
            if not isinstance(answer, str) or not answer.strip():
                continue
            answer = answer.strip()[:5000]
            answers[item["field_id"]] = answer
            conn.execute(
                "INSERT INTO application_answers (job_url, question_key, question, answer, source, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'llm', ?, ?) ON CONFLICT(job_url, question_key) DO UPDATE SET "
                "question = excluded.question, answer = excluded.answer, source = excluded.source, updated_at = excluded.updated_at",
                (job["url"], item["question_key"], item["question"], answer, now, now),
            )
        conn.commit()
    except Exception as exc:  # noqa: BLE001 -- prose generation is an optional fill enhancement
        log.warning("Application answer generation failed: %s", type(exc).__name__)
    return answers


def build_fill_plan(payload: dict, conn: sqlite3.Connection | None = None) -> dict:
    """Build a bounded, reviewable set of DOM operations for one page."""
    if conn is None:
        conn = init_db()
    page_url = normalize_page_url(payload.get("page_url"))
    fields = payload.get("fields")
    if not isinstance(fields, list) or len(fields) > MAX_FIELDS:
        raise ValueError(f"Fields must be a list with at most {MAX_FIELDS} entries")
    clean_fields = []
    for index, raw in enumerate(fields):
        if not isinstance(raw, dict):
            raise ValueError("Every field must be an object")  # noqa: TRY004 -- HTTP validation error
        field_id = _bounded_text(raw.get("field_id"), f"Field {index} ID", required=True)
        field_type = _bounded_text(raw.get("type", "text"), f"Field {index} type") or "text"
        field = {
            key: _bounded_text(raw.get(key) or "", f"Field {index} {key}")
            for key in ("label", "name", "id", "placeholder", "autocomplete")
        }
        raw_options = raw.get("options", [])
        if not isinstance(raw_options, list):
            raise ValueError(f"Field {index} options must be a list")  # noqa: TRY004
        options = []
        for option_index, option in enumerate(raw_options[:100]):
            if not isinstance(option, dict):
                raise ValueError(f"Field {index} option {option_index} must be an object")  # noqa: TRY004
            options.append(
                {
                    "value": _bounded_text(option.get("value") or "", f"Field {index} option value"),
                    "label": _bounded_text(option.get("label") or "", f"Field {index} option label"),
                }
            )
        clean_fields.append(
            field
            | {
                "field_id": field_id,
                "type": field_type,
                "options": options,
                "required": raw.get("required") is True,
            }
        )
    job = find_job(page_url, conn)
    values, autofill_eeo = _profile_values()
    operations: list[dict] = []
    unresolved: list[dict] = []
    generative: list[dict] = []
    for field in clean_fields:
        field_type = field["type"].lower()
        if field_type in {"password", "hidden", "submit", "button", "reset"}:
            continue
        key = _classify(field)
        if key == "resume":
            if job and job["tailored_resume_path"] and Path(job["tailored_resume_path"]).with_suffix(".pdf").is_file():
                operations.append({"field_id": field["field_id"], "action": "upload", "artifact": {"job_url": job["url"], "kind": "pdf"}, "source": "tailored_resume", "review": False})
            else:
                unresolved.append(field)
            continue
        if key in {"gender", "race_ethnicity", "veteran_status", "disability_status"} and not autofill_eeo:
            unresolved.append(field)
            continue
        value = values.get(key) if key else None
        if key and value is not None and value != "":
            if field_type in {"select", "radio", "checkbox"}:
                option = _field_option_value(field, value)
                if option is None:
                    unresolved.append(field)
                    continue
                action = "check" if field_type == "checkbox" else "select"
                operations.append({"field_id": field["field_id"], "action": action, "value": option, "source": "profile", "review": False})
            else:
                operations.append({"field_id": field["field_id"], "action": "set_text", "value": _text_value(value), "source": "profile", "review": False})
            continue
        text = _field_text(field)
        if job and field_type in {"textarea", "text"} and any(hint in text for hint in _GENERATIVE_HINTS):
            generative.append(field)
        else:
            unresolved.append(field)

    jev_candidates = [field for field in unresolved if _classify(field) is None and not _is_sensitive_field(field)]
    jev_map = _jev_classify(jev_candidates, [key for key in _ALIASES if key not in _SENSITIVE_KEYS])
    remaining = []
    for field in unresolved:
        key = jev_map.get(field["field_id"])
        value = values.get(key) if key else None
        if value is None or value == "":
            remaining.append(field)
            continue
        if field["type"].lower() in {"select", "radio", "checkbox"}:
            option = _field_option_value(field, value)
            if option is None:
                remaining.append(field)
                continue
            action = "check" if field["type"].lower() == "checkbox" else "select"
            value = option
        else:
            action = "set_text"
        operations.append({"field_id": field["field_id"], "action": action, "value": _text_value(value), "source": "jev_profile_mapping", "review": False})

    if job and generative:
        for field_id, answer in _generate_answers(generative, job, conn).items():
            operations.append({"field_id": field_id, "action": "set_text", "value": answer, "source": "generated", "review": True})
    answered = {operation["field_id"] for operation in operations}
    unresolved_ids = [field["field_id"] for field in remaining + generative if field["field_id"] not in answered]
    run_id = str(uuid.uuid4())
    ats = "greenhouse" if "greenhouse" in urlparse(page_url).netloc or "greenhouse" in page_url else "generic"
    parsed_page = urlparse(page_url)
    audit_url = urlunparse((parsed_page.scheme, parsed_page.netloc, parsed_page.path, "", "", ""))
    conn.execute(
        "INSERT INTO extension_fill_runs (id, job_url, page_url, ats, started_at, unresolved_count) VALUES (?, ?, ?, ?, ?, ?)",
        (run_id, job["url"] if job else None, audit_url, ats, _now(), len(unresolved_ids)),
    )
    conn.commit()
    return {
        "run_id": run_id,
        "matched_job": {"url": job["url"], "title": job["title"], "company": job["company"]} if job else None,
        "operations": operations,
        "unresolved_field_ids": unresolved_ids,
        "warnings": [] if job else ["This page is not matched to a RoleSail job. Only saved profile fields can be filled."],
    }


def save_answer(payload: dict, conn: sqlite3.Connection | None = None) -> dict:
    """Save an edited generated answer in the matched job's private cache."""
    conn = conn or get_connection()
    job_url = _bounded_text(payload.get("job_url"), "Job URL", required=True)
    question = _bounded_text(payload.get("question"), "Question", required=True)
    answer = _bounded_text(payload.get("answer"), "Answer", required=True, max_length=5000)
    row = conn.execute("SELECT url FROM jobs WHERE url = ?", (job_url,)).fetchone()
    if not row:
        row = find_job(job_url, conn)
    if not row:
        raise ValueError("Job not found")
    job_url = row["url"]
    now = _now()
    conn.execute(
        "INSERT INTO application_answers (job_url, question_key, question, answer, source, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, 'edited', ?, ?) ON CONFLICT(job_url, question_key) DO UPDATE SET "
        "question = excluded.question, answer = excluded.answer, source = 'edited', updated_at = excluded.updated_at",
        (job_url, _question_key(question), question, answer, now, now),
    )
    conn.commit()
    return {"saved": True}


def record_fill_result(payload: dict, conn: sqlite3.Connection | None = None) -> dict:
    """Complete a fill audit record using counts only, never field values."""
    conn = conn or get_connection()
    run_id = _bounded_text(payload.get("run_id"), "Run ID", required=True)
    counts = {}
    for key in ("filled_count", "generated_count", "unresolved_count", "failed_count"):
        value = payload.get(key, 0)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0 or value > MAX_FIELDS:
            raise ValueError(f"{key} must be a non-negative integer")
        counts[key] = value
    cursor = conn.execute(
        "UPDATE extension_fill_runs SET completed_at = ?, filled_count = ?, generated_count = ?, "
        "unresolved_count = ?, failed_count = ?, error = ? WHERE id = ?",
        (_now(), counts["filled_count"], counts["generated_count"], counts["unresolved_count"], counts["failed_count"], str(payload.get("error") or "")[:500] or None, run_id),
    )
    conn.commit()
    return {"updated": cursor.rowcount == 1}
