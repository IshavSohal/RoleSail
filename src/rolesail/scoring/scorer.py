"""Job fit scoring: LLM-powered evaluation of candidate-job match quality.

Scores jobs on a 1-10 scale by comparing the user's resume against each
job description. All personal data is loaded at runtime from the user's
profile and resume file.
"""

import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, date, datetime

from rolesail.config import RESUME_PATH, RESUME_TEX_PATH, load_profile, location_is_allowed
from rolesail.database import get_connection, get_jobs_by_stage
from rolesail.llm import get_client

log = logging.getLogger(__name__)

LOW_SCORE_REMOVAL_MAX = 5
ELIGIBILITY_SCORE_CAP = 6
ELIGIBILITY_REASONS = frozenset({
    "currently_enrolled",
    "internship_after_grad",
    "apprenticeship_program",
    "degree_mismatch",
    "graduation_window",
    "named_visa_ban",
    "us_person_required",
    "security_clearance",
    "location_out_of_scope",
})


# ── Scoring Prompt ────────────────────────────────────────────────────────

SCORE_PROMPT = """You are a job fit evaluator. Given a candidate's resume, structured candidate facts, and a job description, score how well the candidate fits the role.

SCORING CRITERIA:
- 9-10: Perfect match. Candidate has direct experience in nearly all required skills and qualifications.
- 7-8: Strong match. Candidate has most required skills, minor gaps easily bridged.
- 5-6: Moderate match. Candidate has some relevant skills but missing key requirements.
- 3-4: Weak match. Significant skill gaps, would need substantial ramp-up.
- 1-2: Poor match. Completely different field or experience level.

IMPORTANT FACTORS:
- Weight technical skills heavily (programming languages, frameworks, tools)
- A missing required language or framework that does not appear on the resume should prevent a 8-10 score
- Consider transferable experience (automation, scripting, API work)
- Factor in the candidate's project experience
- Treat the supplied candidate years as authoritative. Do not infer a larger total from resume dates.
- Internships, co-ops, PEY terms, and school dates do not increase the supplied professional-years total
- Distinguish mandatory experience requirements from preferred/nice-to-have experience
- Project or academic experience demonstrates skills but does not add to professional years unless the posting explicitly accepts it as equivalent
- Do not infer that the candidate is a current student when the facts say they have graduated
- Do not lower the score because the role is in the United States. US location is not a fit penalty for this candidate
- Do not treat TN work authorization as employer visa sponsorship
- SCORE is raw skill/level fit only. Application code applies years and eligibility caps.

EXPERIENCE EXTRACTION:
- REQUIRED_YEARS is the minimum number of professional years explicitly requested. For a range such as 5-7 years, return 5.
- "Up to N years", "at most N years", and similar ceilings are junior bands, not minimums. Return NONE for those.
- REQUIREMENT_TYPE is REQUIRED only for mandatory/minimum language, PREFERRED for preferred/nice-to-have language, or NONE when no numeric requirement is stated.
- If multiple mandatory totals are stated, return the highest applicable overall minimum. Do not use years tied only to one tool as the overall total.
- Return NONE for REQUIRED_YEARS when the posting has no explicit numeric overall experience requirement.

ELIGIBILITY EXTRACTION (separate from SCORE):
- ELIGIBILITY is ineligible only for hard gates the candidate cannot satisfy: current-student/enrollment requirements after graduation, internship/co-op/apprenticeship after graduation when not seeking internships, a required degree the candidate does not have, a graduation-date window the candidate already missed, a posting that names their visa class as ineligible, a US-person/ITAR/US-citizenship requirement they cannot meet, a required security clearance they do not hold, or a work location outside the candidate's target countries.
- US location, TN eligibility, and ordinary "authorization to work" questions are NOT ineligible.
- INELIGIBLE_REASONS must use only: currently_enrolled, internship_after_grad, apprenticeship_program, degree_mismatch, graduation_window, named_visa_ban, us_person_required, security_clearance, location_out_of_scope. Use none when eligible or unclear.

RESPOND IN EXACTLY THIS FORMAT (no other text):
SCORE: [1-10]
REQUIRED_YEARS: [minimum number or NONE]
REQUIREMENT_TYPE: [REQUIRED, PREFERRED, or NONE]
EXPERIENCE_EVIDENCE: [short verbatim phrase from the posting or NONE]
ELIGIBILITY: [eligible, ineligible, or unclear]
INELIGIBLE_REASONS: [comma-separated reasons or none]
KEYWORDS: [comma-separated ATS keywords from the job description that match or could match the candidate]
REASONING: [2-3 sentences explaining the score and any eligibility gate]"""


def _as_years(value: object) -> float | None:
    """Return a non-negative years value, or None when it is unavailable."""
    if value is None or isinstance(value, bool):
        return None
    try:
        years = float(value)
    except (TypeError, ValueError):
        return None
    return years if years >= 0 else None


def _experience_score_cap(
    candidate_years: float | None,
    required_years: float | None,
    requirement_type: str,
) -> int | None:
    """Return the maximum score allowed by a mandatory experience shortfall."""
    if candidate_years is None or required_years is None or requirement_type != "REQUIRED":
        return None

    shortfall = required_years - candidate_years
    if shortfall <= 0:
        return None
    if shortfall <= 1:
        return 7
    if shortfall <= 2:
        return 6
    if shortfall <= 3:
        return 5
    return 4


def _evidence_is_grounded(evidence: str, job_description: str) -> bool:
    """Return whether experience evidence appears verbatim in the posting."""
    normalized_evidence = " ".join(evidence.lower().split())
    normalized_description = " ".join(job_description.lower().split())
    return bool(normalized_evidence) and normalized_evidence in normalized_description


_YEAR_REQUIREMENT_RE = re.compile(
    r"(?P<minimum>\d+(?:\.\d+)?)\s*"
    r"(?:(?:[-\u2013\u2014]|to)\s*\d+(?:\.\d+)?|\+)?\s*"
    r"(?:years?|yrs?)\b",
    re.IGNORECASE,
)
_PREFERRED_MARKERS = (
    "preferred",
    "ideally",
    "nice to have",
    "nice-to-have",
    "an asset",
    "a plus",
    "bonus",
)
_CEILING_BEFORE_RE = re.compile(
    r"\b(?:up to|at most|no more than|maximum of|max(?:imum)?|fewer than|less than)\s*$",
    re.IGNORECASE,
)
_CEILING_AFTER_RE = re.compile(
    r"^\s*(?:or less|or fewer|maximum|max)\b",
    re.IGNORECASE,
)


def _is_ceiling_years_match(line: str, match: re.Match[str]) -> bool:
    """Return whether a year match is an upper bound rather than a minimum."""
    return bool(
        _CEILING_BEFORE_RE.search(line[: match.start()])
        or _CEILING_AFTER_RE.match(line[match.end() :])
    )


def _posting_required_years(job_description: str) -> float | None:
    """Extract the strongest unambiguously mandatory experience minimum.

    This is a deterministic backstop for inconsistent LLM extraction. Each
    line is treated as one qualification; alternatives on the same line use
    the least-demanding path, while separate mandatory qualifications use the
    highest minimum. Preferred sections and non-experience durations are
    ignored.
    """
    required: list[float] = []
    in_preferred_section = False

    for raw_line in re.split(r"[\r\n]+", job_description):
        line = " ".join(raw_line.split())
        if not line:
            continue
        lowered = line.lower()

        # Track common section headings, including headings followed by items
        # on the same line. A new required/minimum heading ends the section.
        if re.match(r"^(?:minimum|required|basic|must[- ]have) qualifications?\b", lowered):
            in_preferred_section = False
        elif re.match(r"^(?:preferred|nice[- ]to[- ]have|bonus)\b", lowered):
            in_preferred_section = True

        if "experience" not in lowered:
            continue
        if in_preferred_section or any(marker in lowered for marker in _PREFERRED_MARKERS):
            continue

        matches = [
            match
            for match in _YEAR_REQUIREMENT_RE.finditer(line)
            if not _is_ceiling_years_match(line, match)
        ]
        if not matches:
            continue

        # Avoid unrelated durations elsewhere in a long prose line. The
        # number must be reasonably close to the word "experience".
        # Require a real "experience" word; substring hits like "inexperienced"
        # or "experiences" must not crash the nearby-year check.
        experience_positions = [m.start() for m in re.finditer(r"\bexperience\b", lowered)]
        if not experience_positions:
            continue
        values = [
            float(match.group("minimum"))
            for match in matches
            if min(abs(match.start() - pos) for pos in experience_positions) <= 100
        ]
        if values:
            required.append(min(values))

    return max(required) if required else None


def _grounded_required_years(job_description: str) -> float | None:
    """Return a posting-grounded mandatory minimum despite LLM field drift."""
    posting_years = _posting_required_years(job_description)
    if posting_years is not None:
        return posting_years

    # Never enforce a number that cannot be independently located in a hard
    # requirement. This also protects preferred qualifications that the model
    # accidentally labels as mandatory.
    return None


_MONTH_NUMBERS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
    "spr": 3, "sum": 6, "fal": 9, "aut": 9, "win": 12,
}
_INTERNSHIP_TITLE_RE = re.compile(r"\b(?:intern(?:ship)?|co-?op)\b", re.IGNORECASE)
_APPRENTICE_TITLE_RE = re.compile(r"\bapprentice(?:ship)?\b", re.IGNORECASE)
_US_COUNTRIES = frozenset({
    "united states",
    "united states of america",
    "usa",
    "us",
    "u.s.",
    "u.s.a.",
})
_US_PERSON_MARKER = (
    r"(?:(?:a|an)\s+)?(?:\(?[a-z0-9]+\)\s*)*(?:(?:a|an)\s+)?"
    r"(?:united states|u\.?s\.?)\s+(?:citizen|person)"
)
_US_PERSON_RE = re.compile(
    r"\bu\.?s\.?\s+persons?\b"
    rf"|(?:applicant|candidates?|you)\s+must\s+(?:either\s+)?be\s+{_US_PERSON_MARKER}"
    rf"|(?:must|required to)\s+be\s+{_US_PERSON_MARKER}"
    r"|\bu\.?s\.?\s+citizenship(?:\s+and\s+eligibility)?(?:\s+is|\s+are)?\s+required"
    r"|\bonly\s+u\.?s\.?\s+citizens?\b"
    r"|\bu\.?s\.?\s+citizens?\s+(?:only|required)\b"
    r"|\bapplicants must be a u\.?s\.?\s+citizen",
    re.IGNORECASE,
)
_CLEARANCE_TITLE_RE = re.compile(
    r"\b(?:top secret|ts/?sci|(?:ci\s+)?poly(?:graph)?|security clearance)\b",
    re.IGNORECASE,
)
_CLEARANCE_REQUIRED_RE = re.compile(
    r"(?:active|current|possess|must (?:have|hold|possess)|required)\b.{0,48}"
    r"(?:top secret|ts/?sci|secret clearance|security clearance|polygraph)"
    r"|(?:top secret|ts/?sci|secret clearance|polygraph).{0,40}"
    r"(?:required|mandatory)"
    r"|this role will require a security clearance",
    re.IGNORECASE,
)
_ENROLLMENT_RE = re.compile(
    r"(?:currently|must be|need to be)\s+(?:enrolled|a current student|pursuing)"
    r"|returning to school"
    r"|enrolled (?:in|full[- ]time)",
    re.IGNORECASE,
)
_MASTERS_TITLE_RE = re.compile(
    r"\b(?:intern(?:ship)?|co-?op)\b.*\b(?:ms|m\.s\.|master'?s)\b"
    r"|\b(?:ms|m\.s\.|master'?s)\b.*\b(?:intern(?:ship)?|co-?op)\b",
    re.IGNORECASE,
)
_MASTERS_REQUIRED_RE = re.compile(
    r"(?:must|required|minimum).{0,40}(?:master'?s|m\.s\.|graduate degree)",
    re.IGNORECASE,
)
_TN_BAN_RE = re.compile(
    r"temporary visas?.{0,240}\btn\b"
    r"|\btn\b.{0,80}not eligible"
    r"|not eligible.{0,80}\btn\b",
    re.IGNORECASE,
)
_GRAD_WINDOW_LINE_RE = re.compile(
    r"(?:expected )?graduat(?:e|ing|ion)|class of 20",
    re.IGNORECASE,
)
_GRAD_DATE_RE = re.compile(
    r"(?:(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|"
    r"jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|"
    r"nov(?:ember)?|dec(?:ember)?|spring|summer|fall|autumn|winter)\.?,?\s+)?"
    r"(20\d{2})",
    re.IGNORECASE,
)


def _today() -> date:
    return datetime.now(UTC).date()


def _candidate_facts(profile: dict | None, resume_text: str) -> dict:
    """Return structured facts the scorer can treat as authoritative."""
    profile = profile or {}
    experience = profile.get("experience") or {}
    personal = profile.get("personal") or {}
    work = profile.get("work_authorization") or {}
    application = profile.get("application") or {}
    graduation = _parse_graduation_date(
        experience.get("graduation_date"),
        resume_text,
    )
    seeking_internships = experience.get("seeking_internships")
    if seeking_internships is None:
        seeking_internships = not (graduation and graduation <= _today())
    return {
        "years": _as_years(experience.get("years_of_experience_total")),
        "education_level": str(experience.get("education_level") or "").strip(),
        "graduation_date": graduation,
        "seeking_internships": bool(seeking_internships),
        "country": str(personal.get("country") or "").strip(),
        "citizenship": str(application.get("citizenship") or "").strip(),
        "work_permit_type": str(work.get("work_permit_type") or "").strip(),
        "security_clearance": str(application.get("security_clearance") or "").strip(),
        "require_sponsorship": work.get("require_sponsorship"),
    }


def _parse_graduation_date(profile_value: object, resume_text: str) -> date | None:
    """Parse a graduation date from the profile or the resume education line."""
    parsed = _parse_month_year(str(profile_value or ""))
    if parsed:
        return parsed
    for line in resume_text.splitlines():
        lowered = line.lower()
        if "20" not in line or not any(token in lowered for token in ("bsc", "bachelor", "honors", "degree")):
            continue
        matches = list(_GRAD_DATE_RE.finditer(line))
        if matches:
            month_token, year = matches[-1].group(1), int(matches[-1].group(2))
            month = _MONTH_NUMBERS.get((month_token or "apr").lower()[:3], 4)
            return date(year, month, 1)
    return None


def _parse_month_year(value: str) -> date | None:
    match = _GRAD_DATE_RE.search(value or "")
    if not match:
        return None
    month_token, year = match.group(1), int(match.group(2))
    month = _MONTH_NUMBERS.get((month_token or "jun").lower()[:3], 6)
    return date(year, month, 1)


def _format_candidate_facts(facts: dict, candidate_years: float | None) -> str:
    """Build the authoritative candidate-facts block for the scoring prompt."""
    years = candidate_years if candidate_years is not None else facts.get("years")
    graduation = facts.get("graduation_date")
    if isinstance(graduation, date):
        status = "graduated" if graduation <= _today() else "expected graduation"
        graduation_text = f"{status} {graduation.strftime('%B %Y')}"
    else:
        graduation_text = "unknown"
    sponsorship = facts.get("require_sponsorship")
    if sponsorship is True:
        sponsorship_text = "requires employer sponsorship"
    elif sponsorship is False:
        sponsorship_text = "does not require employer sponsorship; TN-eligible for US roles"
    else:
        sponsorship_text = "see profile"
    return (
        f"CANDIDATE PROFESSIONAL EXPERIENCE: "
        f"{years if years is not None else 'UNKNOWN'} years\n"
        f"EDUCATION LEVEL: {facts.get('education_level') or 'UNKNOWN'}\n"
        f"GRADUATION: {graduation_text}. Do not describe this candidate as a current student "
        f"if they have already graduated.\n"
        f"SEEKING INTERNSHIPS: {'yes' if facts.get('seeking_internships') else 'no'}\n"
        f"LOCATION / WORK AUTH: country={facts.get('country') or 'UNKNOWN'}; "
        f"permit={facts.get('work_permit_type') or 'UNKNOWN'}; {sponsorship_text}\n"
        "TARGET COUNTRIES: Canada and United States. US roles are in-scope.\n"
        f"US PERSON: {_us_person_fact_label(facts)}. "
        "Ordinary US work authorization and TN eligibility are not US-person status.\n"
        f"SECURITY CLEARANCE: {_clearance_fact_label(facts)}"
    )


def _deterministic_ineligibility(job: dict, facts: dict) -> list[str]:
    """Return hard eligibility failures that do not depend on the LLM."""
    title = str(job.get("title") or "")
    description = str(job.get("full_description") or job.get("description") or "")
    blob = f"{title}\n{description}"
    reasons: list[str] = []
    graduated = isinstance(facts.get("graduation_date"), date) and facts["graduation_date"] <= _today()

    if _INTERNSHIP_TITLE_RE.search(title) and graduated and not facts.get("seeking_internships"):
        reasons.append("internship_after_grad")
    if _APPRENTICE_TITLE_RE.search(title) and graduated and not facts.get("seeking_internships"):
        reasons.append("apprenticeship_program")
    if _ENROLLMENT_RE.search(blob) and graduated:
        reasons.append("currently_enrolled")
    if _requires_masters(title, description) and _is_bachelors(facts.get("education_level")):
        reasons.append("degree_mismatch")
    if _TN_BAN_RE.search(description):
        reasons.append("named_visa_ban")
    if _graduation_window_missed(description, facts.get("graduation_date")):
        reasons.append("graduation_window")
    if _requires_us_person(blob) and _known_non_us_person(facts):
        reasons.append("us_person_required")
    if _requires_security_clearance(title, blob) and not _has_security_clearance(facts):
        reasons.append("security_clearance")
    if _location_out_of_scope(job.get("location")):
        reasons.append("location_out_of_scope")
    return reasons


def _requires_masters(title: str, description: str) -> bool:
    if _MASTERS_TITLE_RE.search(title):
        return True
    return bool(_MASTERS_REQUIRED_RE.search(description))


def _is_bachelors(education_level: object) -> bool:
    text = str(education_level or "").lower()
    return "bachelor" in text and "master" not in text and "phd" not in text


def _requires_us_person(blob: str) -> bool:
    """Return whether the posting requires US person or US citizenship status."""
    return bool(_US_PERSON_RE.search(blob))


def _is_us_person(facts: dict) -> bool:
    """Return whether profile facts establish US-person status."""
    text = " ".join(
        str(facts.get(key) or "")
        for key in ("country", "citizenship", "work_permit_type")
    ).lower()
    if re.search(r"\b(?:u\.?s\.?|united states|american)\s+citizen", text):
        return True
    if re.search(r"green card|permanent resident|\blpr\b", text):
        return True
    country = str(facts.get("country") or "").strip().lower()
    return country in _US_COUNTRIES


def _known_non_us_person(facts: dict) -> bool:
    """Return whether the candidate is known not to be a US person.

    Unknown country/citizenship is left alone so US users with a blank
    profile are not capped on ITAR postings.
    """
    country = str(facts.get("country") or "").strip().lower()
    citizenship = str(facts.get("citizenship") or "").strip().lower()
    if not country and not citizenship:
        return False
    return not _is_us_person(facts)


def _us_person_fact_label(facts: dict) -> str:
    if _is_us_person(facts):
        return "yes"
    if _known_non_us_person(facts):
        return "no"
    return "unknown"


def _clearance_fact_label(facts: dict) -> str:
    if _has_security_clearance(facts):
        return str(facts.get("security_clearance") or "").strip()
    return "none"


def _requires_security_clearance(title: str, blob: str) -> bool:
    """Return whether the posting requires an existing US security clearance."""
    return bool(_CLEARANCE_TITLE_RE.search(title) or _CLEARANCE_REQUIRED_RE.search(blob))


def _has_security_clearance(facts: dict) -> bool:
    clearance = str(facts.get("security_clearance") or "").strip().lower()
    return bool(clearance) and clearance not in {"none", "no", "n/a", "na"}


def _location_out_of_scope(location: object) -> bool:
    """Return whether a known work location is outside the search countries."""
    text = str(location or "").strip()
    if not text:
        return False
    return not location_is_allowed(text)


def _graduation_window_missed(description: str, graduated: date | None) -> bool:
    """Return whether the posting's graduation window starts after the candidate graduated."""
    if not isinstance(graduated, date):
        return False
    starts: list[date] = []
    for raw_line in description.splitlines():
        line = " ".join(raw_line.split())
        if not line or not _GRAD_WINDOW_LINE_RE.search(line):
            continue
        if re.search(r"\b(?:alumni|our graduates|proud to)\b", line, re.IGNORECASE):
            continue
        matches = list(_GRAD_DATE_RE.finditer(line))
        if not matches:
            continue
        for match in matches:
            month_token = match.group(1)
            year = int(match.group(2))
            month = _MONTH_NUMBERS.get((month_token or "jan").lower()[:3], 1)
            starts.append(date(year, month, 1))
    if not starts:
        return False
    return min(starts) > graduated


def _normalize_eligibility(value: object) -> str:
    text = str(value or "unclear").strip().lower()
    if text in {"eligible", "ineligible", "unclear"}:
        return text
    return "unclear"


def _normalize_ineligible_reasons(value: object) -> list[str]:
    if isinstance(value, list):
        tokens = [str(item).strip().lower() for item in value]
    else:
        text = str(value or "").strip()
        if not text or text.lower() == "none":
            tokens = []
        else:
            tokens = [part.strip().lower() for part in text.split(",")]
    return [reason for reason in tokens if reason in ELIGIBILITY_REASONS]


def _eligibility_score_cap(reasons: list[str]) -> int | None:
    return ELIGIBILITY_SCORE_CAP if reasons else None


def _parse_score_response(response: str) -> dict:
    """Parse the LLM's score response into structured data.

    Args:
        response: Raw LLM response text.

    Returns:
        Parsed score fields, including the numeric experience requirement.
    """
    score = 0
    keywords = ""
    reasoning = response
    required_years = None
    requirement_type = "NONE"
    experience_evidence = ""
    eligibility = "unclear"
    ineligible_reasons: list[str] = []

    for line in response.split("\n"):
        line = line.strip()
        if line.startswith("SCORE:"):
            try:
                score = int(re.search(r"\d+", line).group())
                score = max(1, min(10, score))
            except (AttributeError, ValueError):
                score = 0
        elif line.startswith("REQUIRED_YEARS:"):
            value = line.replace("REQUIRED_YEARS:", "", 1).strip()
            if value.upper() != "NONE":
                match = re.search(r"\d+(?:\.\d+)?", value)
                required_years = _as_years(match.group() if match else None)
        elif line.startswith("REQUIREMENT_TYPE:"):
            value = line.replace("REQUIREMENT_TYPE:", "", 1).strip().upper()
            if value in {"REQUIRED", "PREFERRED", "NONE"}:
                requirement_type = value
        elif line.startswith("EXPERIENCE_EVIDENCE:"):
            value = line.replace("EXPERIENCE_EVIDENCE:", "", 1).strip()
            experience_evidence = "" if value.upper() == "NONE" else value
        elif line.startswith("ELIGIBILITY:"):
            eligibility = _normalize_eligibility(line.replace("ELIGIBILITY:", "", 1))
        elif line.startswith("INELIGIBLE_REASONS:"):
            ineligible_reasons = _normalize_ineligible_reasons(
                line.replace("INELIGIBLE_REASONS:", "", 1)
            )
        elif line.startswith("KEYWORDS:"):
            keywords = line.replace("KEYWORDS:", "", 1).strip()
        elif line.startswith("REASONING:"):
            reasoning = line.replace("REASONING:", "", 1).strip()

    return {
        "score": score,
        "keywords": keywords,
        "reasoning": reasoning,
        "required_years": required_years,
        "requirement_type": requirement_type,
        "experience_evidence": experience_evidence,
        "eligibility": eligibility,
        "ineligible_reasons": ineligible_reasons,
    }


def _empty_score_result(reasoning: str = "") -> dict:
    return {
        "score": 0,
        "keywords": "",
        "reasoning": reasoning,
        "required_years": None,
        "requirement_type": "NONE",
        "experience_evidence": "",
        "eligibility": "unclear",
        "ineligible_reasons": [],
    }


def _apply_score_caps(
    result: dict,
    job: dict,
    candidate_years: float | None,
    facts: dict,
) -> dict:
    """Apply deterministic years and eligibility caps after the model scores."""
    raw_score = result["score"]
    description = job.get("full_description") or ""
    grounded_required_years = _grounded_required_years(description)
    years_cap = _experience_score_cap(
        candidate_years,
        grounded_required_years,
        "REQUIRED" if grounded_required_years is not None else result["requirement_type"],
    )
    if raw_score and years_cap is not None and raw_score > years_cap:
        result["score"] = years_cap
        result["required_years"] = grounded_required_years
        result["requirement_type"] = "REQUIRED"
        evidence = (
            f" Requirement evidence: {result['experience_evidence']}."
            if result["experience_evidence"] else ""
        )
        result["reasoning"] = (
            f"{result['reasoning']} Experience guardrail applied: candidate has "
            f"{candidate_years:g} years versus {grounded_required_years:g} required; "
            f"raw score {raw_score} was capped at {years_cap}.{evidence}"
        ).strip()
        raw_score = result["score"]

    reasons = _deterministic_ineligibility(job, facts)
    model_reasons = result.get("ineligible_reasons") or []
    result["ineligible_reasons"] = reasons
    if reasons:
        result["eligibility"] = "ineligible"
    elif result.get("eligibility") == "ineligible":
        # Keep the skill score. Only independently confirmed gates may cap it.
        result["eligibility"] = "unclear"
        hinted = ", ".join(model_reasons) or "unspecified"
        result["reasoning"] = (
            f"{result['reasoning']} Model suggested ineligibility ({hinted}) "
            "but no deterministic eligibility gate matched."
        ).strip()
    else:
        result["eligibility"] = result.get("eligibility") or "unclear"
    eligibility_cap = _eligibility_score_cap(reasons)
    if raw_score and eligibility_cap is not None and raw_score > eligibility_cap:
        result["score"] = eligibility_cap
        result["reasoning"] = (
            f"{result['reasoning']} Eligibility guardrail applied: "
            f"{', '.join(reasons)}; raw score {raw_score} was capped at {eligibility_cap}."
        ).strip()
    return result


def format_score_reasoning(result: dict) -> str:
    """Persist keywords, eligibility, and reasoning for the dashboard match tab."""
    reasons = result.get("ineligible_reasons") or []
    eligibility = result.get("eligibility") or "unclear"
    if reasons:
        eligibility_line = f"ELIGIBILITY: {eligibility} ({', '.join(reasons)})"
    else:
        eligibility_line = f"ELIGIBILITY: {eligibility}"
    parts = [eligibility_line]
    if result.get("keywords"):
        parts.append(result["keywords"])
    if result.get("reasoning"):
        parts.append(result["reasoning"])
    return "\n".join(parts)


def score_job(
    resume_text: str,
    job: dict,
    candidate_years: float | None = None,
    profile: dict | None = None,
) -> dict:
    """Score a single job against the resume.

    Args:
        resume_text: The candidate's full resume text.
        job: Job dict with keys: title, company, site, location, full_description.
        candidate_years: Authoritative professional years from the profile.
        profile: Optional user profile for education, work auth, and graduation.

    Returns:
        Parsed score data, including experience and eligibility details.
    """
    facts = _candidate_facts(profile, resume_text)
    if candidate_years is None:
        candidate_years = facts.get("years")
    company = (job.get("company") or job.get("site") or "N/A")
    job_text = (
        f"TITLE: {job['title']}\n"
        f"COMPANY: {company}\n"
        f"LOCATION: {job.get('location', 'N/A')}\n\n"
        f"DESCRIPTION:\n{(job.get('full_description') or '')[:6000]}"
    )

    messages = [
        {"role": "system", "content": SCORE_PROMPT},
        {
            "role": "user",
            "content": (
                f"{_format_candidate_facts(facts, candidate_years)}\n\n"
                f"RESUME:\n{resume_text}\n\n---\n\nJOB POSTING:\n{job_text}"
            ),
        },
    ]

    try:
        client = get_client()
        # Reasoning models count internal reasoning against the completion
        # budget. A 512-token limit can yield an empty visible response for
        # complex postings even though the request succeeds.
        response = client.chat(messages, max_tokens=1024, temperature=0.2)
        result = _apply_score_caps(
            _parse_score_response(response),
            job,
            candidate_years,
            facts,
        )
        return result
    except Exception as e:  # noqa: BLE001 - provider and transport failures must not stop a batch
        log.error("LLM error scoring job '%s': %s", job.get("title", "?"), e)
        return _empty_score_result(f"LLM error: {e}")


def _score_one(
    resume_text: str,
    job: dict,
    candidate_years: float | None,
    profile: dict | None,
) -> tuple[dict, dict]:
    """Score one job without touching the shared database connection."""
    return job, score_job(
        resume_text,
        job,
        candidate_years=candidate_years,
        profile=profile,
    )


def _remove_stored_low_scores(conn) -> int:
    """Delete stored valid scores at or below the configured removal ceiling."""
    cursor = conn.execute(
        "DELETE FROM jobs WHERE fit_score BETWEEN 1 AND ?",
        (LOW_SCORE_REMOVAL_MAX,),
    )
    conn.commit()
    return max(getattr(cursor, "rowcount", 0), 0)


def run_scoring(
    limit: int = 0,
    rescore: bool = False,
    workers: int = 3,
    target_url: str | None = None,
    untailored_only: bool = False,
) -> dict:
    """Score unscored jobs that have full descriptions.

    Args:
        limit: Maximum number of jobs to score in this run.
        rescore: If True, re-score jobs that already have a fit score.
        workers: Maximum number of concurrent LLM scoring requests.
        target_url: When supplied, score only this job. This is used for jobs
            imported directly by URL so unrelated pending jobs are untouched.
        untailored_only: When rescoring, only include accepted jobs that have a
            score, no tailored resume, and have not been marked applied.

    Returns:
        {"scored": int, "removed": int, "errors": int, "elapsed": float,
         "distribution": list}
    """
    resume_path = RESUME_TEX_PATH if RESUME_TEX_PATH.exists() else RESUME_PATH
    resume_text = resume_path.read_text(encoding="utf-8")
    profile = load_profile()
    candidate_years = _as_years(
        (profile.get("experience") or {}).get("years_of_experience_total")
    )
    if candidate_years is None:
        log.warning(
            "Profile has no valid experience.years_of_experience_total; "
            "required-experience score caps will not be applied."
        )
    conn = get_connection()

    if target_url:
        query = (
            "SELECT * FROM jobs WHERE url = ? AND full_description IS NOT NULL "
            "AND COALESCE(discovery_status, 'accepted') = 'accepted'"
        )
        params: tuple[object, ...] = (target_url,)
        if not rescore:
            query += " AND fit_score IS NULL"
        jobs = conn.execute(query, params).fetchall()
    elif rescore:
        query = (
            "SELECT * FROM jobs WHERE full_description IS NOT NULL "
            "AND COALESCE(discovery_status, 'accepted') = 'accepted'"
        )
        if untailored_only:
            query += (
                " AND fit_score IS NOT NULL"
                " AND tailored_resume_path IS NULL"
                " AND applied_at IS NULL"
            )
        if limit > 0:
            query += f" LIMIT {limit}"
        jobs = conn.execute(query).fetchall()
    else:
        jobs = get_jobs_by_stage(conn=conn, stage="pending_score", limit=limit)

    if not jobs:
        removed = _remove_stored_low_scores(conn) if target_url is None else 0
        if removed:
            log.info("Removed %d stored job(s) with score <= %d.", removed, LOW_SCORE_REMOVAL_MAX)
        log.info("No unscored jobs with descriptions found.")
        return {
            "scored": 0,
            "removed": removed,
            "errors": 0,
            "elapsed": 0.0,
            "distribution": [],
        }

    # Convert sqlite3.Row to dicts if needed
    if jobs and not isinstance(jobs[0], dict):
        columns = jobs[0].keys()
        jobs = [dict(zip(columns, row)) for row in jobs]

    if workers < 1:
        raise ValueError("workers must be at least 1")

    worker_count = min(workers, len(jobs))
    log.info("Scoring %d jobs with %d worker(s)...", len(jobs), worker_count)
    t0 = time.time()
    completed = 0
    removed = 0
    errors = 0

    # Initialize the singleton before threads start so client construction is
    # deterministic. Its limiter coordinates request starts across all workers.
    get_client()
    with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="score") as pool:
        futures = [
            pool.submit(_score_one, resume_text, job, candidate_years, profile)
            for job in jobs
        ]
        for future in as_completed(futures):
            job, result = future.result()
            completed += 1

            if result["score"] == 0:
                errors += 1

            # Only the coordinating thread writes to SQLite. Valid low scores
            # are removed immediately; score 0 is an error, not a fit rating.
            if target_url is None and 1 <= result["score"] <= LOW_SCORE_REMOVAL_MAX:
                conn.execute("DELETE FROM jobs WHERE url = ?", (job["url"],))
                removed += 1
            else:
                now = datetime.now(UTC).isoformat()
                conn.execute(
                    "UPDATE jobs SET fit_score = ?, score_reasoning = ?, scored_at = ? WHERE url = ?",
                    (
                        result["score"],
                        format_score_reasoning(result),
                        now,
                        job["url"],
                    ),
                )
            conn.commit()

            log.info(
                "[%d/%d] score=%d  %s",
                completed,
                len(jobs),
                result["score"],
                job.get("title", "?")[:60],
            )

    # A normal scoring run processes only pending jobs, so also remove any
    # valid low scores left by older versions or interrupted runs.
    if target_url is None:
        removed += _remove_stored_low_scores(conn)

    elapsed = time.time() - t0
    log.info(
        "Done: %d scored, %d removed in %.1fs (%.1f jobs/sec)",
        completed,
        removed,
        elapsed,
        completed / elapsed if elapsed > 0 else 0,
    )

    # Score distribution
    dist = conn.execute("""
        SELECT fit_score, COUNT(*) FROM jobs
        WHERE fit_score IS NOT NULL
        GROUP BY fit_score ORDER BY fit_score DESC
    """).fetchall()
    distribution = [(row[0], row[1]) for row in dist]

    return {
        "scored": completed,
        "removed": removed,
        "errors": errors,
        "elapsed": elapsed,
        "distribution": distribution,
    }
