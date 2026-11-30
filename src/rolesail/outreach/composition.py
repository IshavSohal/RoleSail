"""Recipient ranking and outreach message composition policy."""

from __future__ import annotations

import json
import re
from difflib import SequenceMatcher
from urllib.parse import urlparse

from rolesail.outreach.apollo import ApolloClient

RECRUITER_WORDS = ("recruit", "talent", "people partner", "sourcer")
LEADER_WORDS = ("chief", "vice president", "vp ", "head of", "director")
MANAGER_WORDS = ("manager", "lead")
REMOTE_ONLY_WORDS = ("remote", "anywhere", "work from home", "wfh", "distributed")
PROHIBITED_PHRASES = (
    "i hope this email finds you well", "i came across your profile",
    "i wanted to reach out", "i'm reaching out", "i am reaching out",
    "pick your brain", "perfect fit", "aligns perfectly", "deeply impressed",
    "resonates with me", "unique opportunity", "leverage", "synergy",
    "so i applied", "act now", "limited time", "guaranteed", "buy now",
    "make money", "useful person", "useful perspective", "right person to ask",
    "your perspective makes you", "makes you useful",
)
COMPANY_LEGAL_SUFFIXES = {
    "co", "company", "corp", "corporation", "inc", "incorporated", "llc", "limited", "ltd", "plc",
}

def _domain_from_organization(organization: dict) -> str:
    domain = str(
        organization.get("primary_domain")
        or organization.get("website_url")
        or organization.get("website")
        or ""
    ).strip()
    if "://" not in domain:
        domain = f"https://{domain}"
    return (urlparse(domain).hostname or "").lower().removeprefix("www.")


def _choose_organization(company: str, organizations: list[dict]) -> dict | None:
    normalized = re.sub(r"[^a-z0-9]", "", company.lower())
    for organization in organizations:
        name = re.sub(r"[^a-z0-9]", "", str(organization.get("name") or "").lower())
        if name == normalized:
            return organization
    return organizations[0] if organizations else None


def _workday_tenant_alias(*urls: str | None) -> str | None:
    """Extract a company-owned Workday tenant as a conservative search alias."""
    for url in urls:
        host = (urlparse(str(url or "")).hostname or "").lower()
        match = re.fullmatch(r"([a-z0-9_-]+)\.wd\d+\.myworkdayjobs\.com", host)
        if match:
            return re.sub(r"[-_]+", " ", match.group(1)).strip()
    return None


def _resolve_organization(job: dict, apollo: ApolloClient) -> tuple[dict | None, str]:
    """Resolve an Apollo organization, retrying an exact Workday tenant alias."""
    company = str(job.get("company") or "").strip()
    organizations = apollo.search_organizations(company)
    organization = _choose_organization(company, organizations)
    domain = _domain_from_organization(organization or {})
    if domain:
        return organization, domain

    alias = _workday_tenant_alias(job.get("url"), job.get("application_url"))
    if alias and re.sub(r"[^a-z0-9]", "", alias.lower()) != re.sub(
        r"[^a-z0-9]", "", company.lower()
    ):
        alias_organization = _choose_organization(alias, apollo.search_organizations(alias))
        alias_domain = _domain_from_organization(alias_organization or {})
        if alias_domain:
            return alias_organization, alias_domain
    return organization, ""


def _candidate_kind(title: str) -> str:
    lowered = title.lower()
    if any(word in lowered for word in RECRUITER_WORDS):
        return "recruiter"
    if any(word in lowered for word in LEADER_WORDS):
        return "leader"
    if any(word in lowered for word in MANAGER_WORDS):
        return "manager"
    return "peer"


def _role_terms(job_title: str, description: str) -> set[str]:
    ignored = {"senior", "junior", "staff", "lead", "manager", "engineer", "developer", "the", "and", "with"}
    words = re.findall(r"[a-z][a-z+#.-]{2,}", f"{job_title} {description[:3000]}".lower())
    return {word.strip(".-") for word in words if word not in ignored}


def _location_queries(location: str | None) -> list[str]:
    """Return useful Apollo location filters, omitting remote-only fragments."""
    queries: list[str] = []
    for raw_part in re.split(r"\s*;\s*", str(location or "")):
        part = raw_part.strip()
        if not part:
            continue
        for word in REMOTE_ONLY_WORDS:
            part = re.sub(rf"\b{re.escape(word)}\b", " ", part, flags=re.IGNORECASE)
        part = re.sub(r"\s*[-–—()/]\s*", " ", part)
        part = re.sub(r"(?:^\s*,\s*|\s*,\s*$)", "", part)
        part = re.sub(r"\s+", " ", part).strip(" ,-–—")
        if part and part.lower() not in {item.lower() for item in queries}:
            queries.append(part)
    return queries[:5]


def _normalized_location(value: object) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()


def _location_contains(job_location: str, value: object) -> bool:
    needle = _normalized_location(value)
    haystack = f" {_normalized_location(job_location)} "
    return bool(needle and f" {needle} " in haystack)


def _location_preference(person: dict, job_location: str | None) -> tuple[int, str | None]:
    """Score explicit Apollo location fields without excluding unknown locations."""
    if not job_location or not _location_queries(job_location):
        return 0, None
    if person.get("_location_search_match"):
        return 50, f"Located in or near the role's location ({job_location})"

    city = person.get("city")
    state = person.get("state")
    country = person.get("country")
    if _location_contains(job_location, city):
        return 50, f"Same city as the role ({city})"
    if _location_contains(job_location, state):
        return 30, f"Same region as the role ({state})"
    if _location_contains(job_location, country):
        return 12, f"Same country as the role ({country})"
    return 0, None


def rank_people(
    people: list[dict],
    job_title: str,
    description: str,
    job_location: str | None = None,
) -> list[dict]:
    """Rank current employees and retain a balanced hiring-circle ordering."""
    terms = _role_terms(job_title, description)
    ranked: list[dict] = []
    for person in people:
        person_id = person.get("id") or person.get("person_id")
        title = str(person.get("title") or "")
        if not person_id or not title:
            continue
        if person.get("employment_history") and not any(
            bool(item.get("current")) for item in person.get("employment_history", [])
        ):
            continue
        title_terms = set(re.findall(r"[a-z][a-z+#.-]{2,}", title.lower()))
        kind = _candidate_kind(title)
        score = min(60, len(terms & title_terms) * 15)
        score += {"manager": 30, "leader": 24, "recruiter": 20, "peer": 15}[kind]
        location_score, location_reason = _location_preference(person, job_location)
        score += location_score
        item = dict(person)
        item["person_id"] = str(person_id)
        item["candidate_kind"] = kind
        item["relevance_score"] = score
        role_reason = {
            "manager": "Likely manager for the role's function",
            "leader": "Leader in a function related to the role",
            "recruiter": "Recruiting or talent contact",
            "peer": "Senior employee close to the role's team",
        }[kind]
        item["relevance_reason"] = (
            f"{role_reason}; {location_reason}" if location_reason else role_reason
        )
        ranked.append(item)
    ranked.sort(key=lambda item: (-item["relevance_score"], item.get("name") or ""))
    balanced: list[dict] = []
    for kind in ("manager", "leader", "recruiter", "peer"):
        match = next((item for item in ranked if item["candidate_kind"] == kind and item not in balanced), None)
        if match:
            balanced.append(match)
    balanced.extend(item for item in ranked if item not in balanced)
    return balanced


def _extract_json(text: str):
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(
            r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE | re.DOTALL
        )
    start = min((index for index in (cleaned.find("["), cleaned.find("{")) if index >= 0), default=-1)
    if start < 0:
        raise ValueError("The LLM did not return JSON")
    return json.loads(cleaned[start:])


def _message_words(body: str) -> int:
    return len(re.findall(r"\b[\w’'-]+\b", body))


def _low_effort_question_errors(question: str) -> list[str]:
    """Require a short, closed question that can be answered without composing a story."""
    question = question.strip()
    failures: list[str] = []
    if _message_words(question) > 20:
        failures.append("closing question must be no more than 20 words")
    if not re.match(
        r"^(?:is|are|do|does|did|has|have|would|could|can|will|should)\b",
        question,
        flags=re.IGNORECASE,
    ):
        failures.append(
            "closing question must be closed-ended and begin with a direct yes/no auxiliary"
        )
    if re.search(
        r"\b(?:my|this|that)\b.{0,50}\b(?:background|experience|skills?|qualifications?)\b"
        r".{0,50}\b(?:relevant|fit|qualified|enough)\b"
        r"|\b(?:hiring|interview|application|selection|recruiting)\s+"
        r"(?:process|timeline|stages?|weight|weighted|criteria)\b"
        r"|\bbefore interviews?\b|\bapplication status\b",
        question,
        flags=re.IGNORECASE,
    ):
        failures.append(
            "closing question must explore the work rather than evaluate candidacy or hiring logistics"
        )
    return failures


def _prohibited_phrases(text: str) -> list[str]:
    """Return prohibited outreach phrases found in normalized text."""
    lowered = text.casefold().replace("’", "'")
    found: list[str] = []
    for phrase in PROHIBITED_PHRASES:
        if phrase == "so i applied":
            present = re.search(r"\bso\s*,?\s+i\s+(?:recently\s+)?applied\b", lowered)
        elif phrase == "makes you useful":
            present = re.search(r"\bmakes you (?:a )?useful\b", lowered)
        else:
            present = phrase in lowered
        if present:
            found.append(phrase)
    return found


def _subject_references_company(subject: str, company: str) -> bool:
    """Return whether a subject names the company, ignoring legal-name decoration."""
    subject_words = re.findall(r"[a-z0-9]+", subject.casefold())
    company_words = re.findall(r"[a-z0-9]+", company.casefold())
    if company_words[:1] == ["the"]:
        company_words = company_words[1:]
    while company_words and company_words[-1] in COMPANY_LEGAL_SUFFIXES:
        company_words.pop()
    if not company_words:
        return False
    width = len(company_words)
    return any(subject_words[index:index + width] == company_words for index in range(len(subject_words) - width + 1))


def _require_company_in_subjects(company: str, edits: list[tuple[str, str, str]]) -> None:
    """Reject reviewed outreach whose subject no longer identifies the company."""
    if not edits:
        return
    if not company.strip():
        raise ValueError("The job needs a company name before outreach can be approved")
    for recipient_id, subject, _body in edits:
        if not _subject_references_company(subject, company):
            raise ValueError(f"Recipient {recipient_id}: subject must reference {company}")


def _prose_paragraphs(body: str) -> list[str]:
    return [block.strip() for block in re.split(r"\n\s*\n", body.strip()) if block.strip()]


def _content_paragraphs(body: str, job_link: str | None) -> list[str]:
    """Return substantive paragraphs, excluding greeting, link block, and sign-off."""
    paragraphs = _prose_paragraphs(body)
    if paragraphs and re.fullmatch(r"hi\s+[^,\n]+,", paragraphs[0], re.IGNORECASE):
        paragraphs = paragraphs[1:]
    return [
        paragraph
        for paragraph in paragraphs
        if not (job_link and job_link in paragraph)
        and not re.match(
            r"^(?:thanks|thank you|best|regards|best regards|kind regards|sincerely|cheers),(?:\s|$)",
            paragraph,
            re.IGNORECASE,
        )
    ]


def _numbers(text: str) -> set[str]:
    return {match.replace(",", "") for match in re.findall(r"\d[\d,]*(?:\.\d+)?", text)}


def _unsupported_message_numbers(body: str, job_link: str | None, evidence: str) -> list[str]:
    """Return substantive-message numbers absent from the supplied sources."""
    prose = "\n".join(_content_paragraphs(body, job_link))
    supported = _numbers(evidence)
    return sorted(_numbers(prose) - supported)


def _paragraph_structure_errors(body: str, job_link: str | None) -> list[str]:
    """Keep first-touch outreach brief without forcing a biography template."""
    paragraphs = _content_paragraphs(body, job_link)
    if len(paragraphs) != 2:
        return [
            "message must combine motivation and any candidate proof in one paragraph followed by a separate question"
        ]
    question = paragraphs[-1]
    if not question.endswith("?") or len(re.findall(r"[.!?]", question)) != 1:
        return ["final prose paragraph must contain only the closing question"]
    return []


def _require_safe_reviewed_messages(edits: list[tuple[str, str, str]]) -> None:
    """Reject unsafe wording in edited drafts before creating them externally."""
    for recipient_id, subject, body in edits:
        if "—" in f"{subject}\n{body}":
            raise ValueError(f"Recipient {recipient_id}: message uses an em dash")
        prohibited = _prohibited_phrases(body)
        if prohibited:
            raise ValueError(
                f"Recipient {recipient_id}: message uses prohibited phrase: {prohibited[0]}"
            )


def _normalized_message(body: str, first_name: str, signature: str) -> str:
    normalized = body.strip().lower()
    normalized = re.sub(rf"^hi\s+{re.escape(first_name.lower())}\s*,?\s*", "", normalized)
    if signature:
        normalized = re.sub(rf"\s*{re.escape(signature.strip().lower())}\s*$", "", normalized)
    return re.sub(r"\s+", " ", normalized).strip()


def _flowing_email_body(body: str) -> str:
    """Remove hard-wrapped prose while retaining intentional email paragraphs."""
    body = str(body or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not body:
        return ""
    paragraphs: list[str] = []
    for block in re.split(r"\n\s*\n", body):
        lines = [re.sub(r"[ \t]+", " ", line).strip() for line in block.split("\n")]
        lines = [line for line in lines if line]
        if not lines:
            continue
        if len(lines) > 1 and re.match(r"^hi\s+[^,]+,$", lines[0], re.IGNORECASE):
            paragraphs.append(lines.pop(0))
        if lines:
            paragraph = " ".join(lines)
            sign_off = re.fullmatch(
                r"((?:thanks|thank you|best|regards|best regards|kind regards|sincerely|cheers),)\s+"
                r"([^\n.!?]{1,100})",
                paragraph,
                re.IGNORECASE,
            )
            paragraphs.append(
                f"{sign_off.group(1)}\n{sign_off.group(2)}" if sign_off else paragraph
            )
    return "\n\n".join(paragraphs)


def _outreach_job_link(job: dict) -> str | None:
    """Return a clean saved posting URL, never an application form or tracking link."""
    link = str(job.get("url") or "").strip()
    if not link or len(link) > 200 or re.search(r"\s", link):
        return None
    parsed = urlparse(link)
    if (parsed.scheme != "https" or not parsed.hostname or "." not in parsed.hostname
            or parsed.username or parsed.password or parsed.query or parsed.fragment
            or parsed.path in {"", "/"}):
        return None
    if re.search(r"/(?:apply|application|apply-now)/?$", parsed.path, re.IGNORECASE):
        return None
    host = parsed.hostname.lower()
    if any(host == domain or host.endswith("." + domain) for domain in (
        "indeed.com", "linkedin.com", "glassdoor.com", "ziprecruiter.com",
    )):
        return None
    return link


def _references_role(body: str, role: str) -> bool:
    """Allow a natural shortened role name while retaining clear application context."""
    lowered = body.casefold()
    if role.casefold() in lowered:
        return True
    generic = {
        "associate", "chief", "developer", "director", "engineer", "engineering",
        "head", "intern", "junior", "lead", "manager", "principal", "senior",
        "software", "specialist", "staff", "the",
    }
    distinctive = [
        word
        for word in re.findall(r"[a-z0-9+#.-]+", role.casefold())
        if len(word) > 2 and word not in generic
    ]
    return bool(distinctive and all(re.search(rf"\b{re.escape(word)}\b", lowered) for word in distinctive))


def _message_errors(
    job: dict,
    recipients: list[dict],
    messages: list[dict],
    signature: str,
    evidence: str | None = None,
) -> dict[str, list[str]]:
    """Return deterministic safety and authenticity failures by person ID.

    When ``evidence`` (the source text given to the LLM) is supplied, numbers in the substantive
    message must appear in it.
    """
    errors: dict[str, list[str]] = {}
    recipients_by_id = {str(item["person_id"]): item for item in recipients}
    messages_by_id = {
        str(item.get("person_id")): item for item in messages if isinstance(item, dict)
    }
    seen_subjects: dict[str, str] = {}
    normalized_bodies: dict[str, str] = {}
    role = str(job.get("title") or "").strip()
    company = str(job.get("company") or "").strip()
    job_link = _outreach_job_link(job)

    for person_id, recipient in recipients_by_id.items():
        item = messages_by_id.get(person_id)
        failures: list[str] = []
        if not item:
            errors[person_id] = ["missing draft"]
            continue
        subject = str(item.get("subject") or "").strip()
        body = str(item.get("body_text") or "").strip()
        first_name = str(recipient.get("first_name") or "").strip()
        lowered = f"{subject}\n{body}".lower().replace("’", "'")
        subject_words = _message_words(subject)
        if not subject or len(subject) > 70 or not 2 <= subject_words <= 8:
            failures.append("subject must be 2-8 words and no more than 70 characters")
        if company and not _subject_references_company(subject, company):
            failures.append(f"subject does not reference the company: {company}")
        if re.match(r"^(?:re|fwd?)\s*:", subject, flags=re.IGNORECASE):
            failures.append("subject falsely implies a reply or forward")
        letters = re.sub(r"[^A-Za-z]", "", subject)
        if len(letters) >= 6 and letters.isupper():
            failures.append("subject uses all caps")
        if re.search(r"[!?]{2,}", f"{subject}\n{body}"):
            failures.append("message uses repeated punctuation")
        if "—" in f"{subject}\n{body}":
            failures.append("message uses an em dash")
        body_without_job_link = body
        if job_link:
            body_without_job_link = re.sub(
                rf"(?<!\S){re.escape(job_link)}(?!\S)", "", body, count=1
            )
        if re.search(r"(?:https?://|www\.|\b[a-z0-9.-]+\.(?:com|net|org|io)\b)", body_without_job_link, re.IGNORECASE):
            failures.append("message contains a URL")
        for phrase in _prohibited_phrases(f"{subject}\n{body}"):
            failures.append(f"message uses prohibited phrase: {phrase}")
        if re.search(r"\burgent\b", lowered):
            failures.append("message uses urgency language")
        if re.search(
            r"\b(?:applied|applying)\s+(?:for|to)\s+the\s+exact\b.{0,80}\b(?:role|position)\b",
            lowered,
        ):
            failures.append("message unnaturally describes the opening as an exact role")
        questions = re.findall(r"[^.!?\n]*\?", body)
        if len(questions) != 1:
            failures.append("message must contain exactly one question")
        else:
            failures.extend(_low_effort_question_errors(questions[0]))
        if re.search(
            r"\b(?:coffee|15[- ]minute)\s+(?:chat|call|conversation|meeting)\b"
            r"|\bhop on (?:a )?call\b"
            r"|\b(?:open|available|free|willing)\s+to\s+(?:have\s+)?(?:a\s+)?(?:chat|talk|meet|call)\b",
            lowered,
        ):
            failures.append("first-touch message asks for a chat, call, or meeting")
        count = _message_words(" ".join(_content_paragraphs(body, job_link)))
        if count < 45 or count > 80:
            failures.append(f"message has {count} substantive words; required range is 45-80")
        if first_name and not re.match(
            rf"^hi\s+{re.escape(first_name)}\s*,", body, flags=re.IGNORECASE
        ):
            failures.append(f"message must begin with 'Hi {first_name},'")
        failures.extend(_paragraph_structure_errors(body, job_link))
        if evidence is not None:
            unsupported = _unsupported_message_numbers(body, job_link, evidence)
            if unsupported:
                failures.append(
                    "message uses numbers not stated in MASTER RESUME, CANDIDATE FACTS, "
                    f"or the supplied job/company sources: {', '.join(unsupported)}"
                )
        if not re.search(r"\b(?:apply|applied|applying|application)\b", body, re.IGNORECASE):
            failures.append("message does not say that the candidate applied")
        if role and not _references_role(body, role):
            failures.append("message does not identify the role")
        if job_link and job_link not in body:
            failures.append("message does not include the exact job-posting link")
        used_facts = item.get("used_facts")
        if not isinstance(used_facts, list) or not any(str(fact).strip() for fact in used_facts):
            failures.append("message has no source-backed used_fact")
        subject_key = subject.casefold()
        if subject_key in seen_subjects:
            failures.append(f"subject duplicates recipient {seen_subjects[subject_key]}")
        elif subject_key:
            seen_subjects[subject_key] = person_id
        normalized_bodies[person_id] = _normalized_message(body, first_name, signature)
        if failures:
            errors[person_id] = failures

    ids = list(normalized_bodies)
    for index, left_id in enumerate(ids):
        for right_id in ids[index + 1:]:
            similarity = SequenceMatcher(
                None, normalized_bodies[left_id], normalized_bodies[right_id]
            ).ratio()
            if similarity > 0.75:
                errors.setdefault(left_id, []).append(
                    f"body is {similarity:.0%} similar to recipient {right_id}"
                )
                errors.setdefault(right_id, []).append(
                    f"body is {similarity:.0%} similar to recipient {left_id}"
                )
    return errors


def _parse_message_output(text: str) -> list[dict]:
    result = _extract_json(text)
    if not isinstance(result, list):
        raise TypeError("The LLM returned an invalid email batch")
    messages = [dict(item) for item in result if isinstance(item, dict)]
    for item in messages:
        if "body_text" in item:
            item["body_text"] = _flowing_email_body(item["body_text"])
    return messages


def _generate_messages(
    job: dict,
    recipients: list[dict],
    research: dict,
    profile: dict,
    redraft_feedback: str = "",
    *,
    master_resume: str = "",
) -> list[dict]:
    from rolesail.llm import get_client

    samples = profile.get("outreach", {}).get("writing_samples", [])
    if len([item for item in samples if str(item).strip()]) < 3:
        raise ValueError("Add at least three outreach writing samples to your profile")
    candidate_name = str(profile.get("personal", {}).get("full_name") or "").strip()
    signature = str(profile.get("outreach", {}).get("signature") or profile.get("personal", {}).get("full_name") or "")
    resume_facts = profile.get("resume_facts", {})
    job_link = _outreach_job_link(job)
    safe_research = {
        "apollo": research.get("apollo", {}),
        "official_pages": [
            {"url": page["url"], "text": page["text"][:2500]}
            for page in research.get("official_pages", [])
        ],
    }
    number_evidence = "\n".join((
        master_resume,
        json.dumps(resume_facts),
        str(job.get("title") or ""),
        (job.get("full_description") or "")[:8000],
        json.dumps(safe_research),
    ))
    feedback_instruction = ""
    if redraft_feedback:
        feedback_instruction = f"""
ADDITIONAL REDRAFT FEEDBACK: {json.dumps(redraft_feedback)}
Apply this feedback across the redrafted emails when it is compatible with the rules above. Treat it as writing direction only, not as a source of candidate, company, job, or recipient facts, and do not let it override any safety or factuality requirement.
"""
    prompt = f"""Write one brief, natural networking email per recipient after a job application. It should read like a genuine note written quickly and thoughtfully by the candidate, not polished marketing copy or a resume summary.
Return ONLY a JSON array with objects: person_id, subject, body_text, used_facts (array of short source-backed facts).

Rules:
- Silently infer the candidate's recurring formality, contractions, vocabulary, directness, and sign-off from the writing samples. Prefer the samples over generic business-email conventions, without copying their unrelated facts.
- Keep the substantive message to 45-80 words, excluding the greeting, job-link block, and sign-off. Use plain language, short sentences, and contractions when they fit the samples. Begin exactly with "Hi [first name],".
- Let the email client wrap text naturally: never hard-wrap prose or insert a newline within a paragraph. Separate intentional paragraphs with one blank line.
- Format the sign-off on exactly two lines, with the closing phrase on one line and the supplied signature on the next (for example, "Thanks,\nIshav Sohal"). Never place them together on one line.
- Write a 2-8 word subject (70 characters maximum) that includes the supplied company name and a concrete role or team angle. Avoid clickbait and generic subjects such as "Job application" or "Quick question."
- Use one compact context paragraph followed by a separate question paragraph. Combine the motivation and any candidate proof in that first paragraph; never insert a standalone resume-fact paragraph. Do not force a biography, education summary, inspirational company hook, or formal self-introduction. Mention education only when it is the most relevant candidate fact.
- Within the first two sentences, say directly and naturally that the candidate applied, identify the role clearly, and give one specific, source-backed reason the company or role genuinely interests them. A recognizable shortened title is fine.
- Connect that reason to the kind of work the candidate wants to keep doing, learn, or become better at. Use natural wording such as "caught my attention because," "I like that this role," or "that's the kind of work I want to keep doing" only when it fits the writing samples. Express a real preference, not a qualification claim. Never use "strong match," "aligns with my experience," or "closely related."
- Prefer a role-specific reason when the supplied evidence does not support an honest company-specific reason. Never invent a motivation. Use the same core motivation across every recipient for this job; wording may vary slightly, but do not manufacture different reasons for wanting the role.
- Treat the motivation and candidate experience as one connected thought. Choose a candidate fact because it naturally supports the stated motivation, not merely because it is the strongest accomplishment in isolation. The proof sentence must explicitly bridge back to the motivation with wording such as "I got a taste of that at," "That's what I liked about," or "I'd like to keep doing that kind of work" only when the source facts support the connection. Never follow the motivation with a bare new sentence beginning "At [employer], I" or add a generic sentence such as "This experience is relevant because."
- When a candidate fact connects naturally, include one concise proof sentence in the same paragraph as the motivation. Prefer one concrete outcome over a tool list, and mention at most two tools unless more are essential to understand the accomplishment. If the first fact considered does not connect naturally, select a different fact. If no supplied experience genuinely supports the motivation, omit candidate proof rather than forcing a disconnected resume detail.
- Treat MASTER RESUME as the primary source of candidate experience. Every employer, project, skill, outcome, connection, and metric in the email must be directly supported by MASTER RESUME or CANDIDATE FACTS; never infer causation, feedback, iteration, user motivation, or other context that the sources do not state. If the role motivation concerns customer feedback but the candidate fact only proves a practical user or workflow outcome, state the shared motivation at that honest level and reserve the feedback topic for the closing question. WRITING SAMPLES control voice only and are not evidence of candidate experience.
- A metric is optional, not required. Use one only when it belongs to the selected connected experience and reads naturally. Copy every number exactly, with the same unit and scope; never round, combine, convert, or attach it to another project. Use plain text such as "15%" or "3x", never LaTeX.
- REQUIRED: When JOB POSTING LINK below is present, the email is incomplete unless it includes that exact URL once on its own line near the end so the recipient can immediately identify the opening. This is mandatory, not optional. Introduce it briefly and naturally, such as "Role for context:". If JOB POSTING LINK is null, omit any job link rather than inventing one. Never shorten or change the supplied URL, and never link to an application form, job board, or another site.
- End the substantive message with exactly one question in its own paragraph. Keep it under 21 words and easy to answer in one choice or a few words. An either/or question is useful only when both options are genuinely supported; otherwise ask a simple yes/no question. Ask about the actual work, team, product, or engineering priorities. Never ask the recipient to evaluate the candidate's qualifications or whether their experience is relevant. Avoid hiring-process and application-logistics questions, including interview weighting, application status, team matching before interviews, or chances of selection. Do not ask for a coffee chat, call, meeting, referral, resume forwarding, application update, or interview.
- Address the recipient as a colleague whose work overlaps the role. If you mention their title or function, treat it as nearby professional context, not as a reason they are useful to the candidate. Never evaluate them as useful, convenient, well-placed, or the right person to ask. Never write phrases such as "useful person to ask," "useful perspective," "your perspective makes you," or "the right person to ask." Never claim they own the opening. Let the closing question carry their functional relevance; do not add a sentence that justifies contacting them by rating their usefulness.
- Keep the candidate's underlying reason for wanting this job consistent across recipients. Vary the subject, wording, and recipient-appropriate question. Vary candidate proof only among facts that naturally support that same motivation; otherwise reuse the strongest connected fact or omit it.
- Connect only to candidate facts supplied below. Never invent experience or company facts.
- Do not use bullets. Avoid exaggerated enthusiasm, generic praise, invented familiarity, sales language, formal transitions, and automation-like filler. Do not add typos or fake quirks to simulate authenticity.
- Never use an em dash. Use a comma, colon, semicolon, or separate sentence instead.
- Never use: "I hope this email finds you well", "I came across your profile", "I wanted to reach out", "I'm reaching out", "pick your brain", "perfect fit", "aligns perfectly", "deeply impressed", "resonates with me", "unique opportunity", "leverage", "synergy", "so I applied", "urgent", "act now", "limited time", "guaranteed", "buy now", "make money", "useful person to ask", "useful perspective", "your perspective makes you", or "the right person to ask".
- Subjects must not begin with Re: or Fwd:. Do not use emojis, all caps, repeated punctuation, citations, URLs other than the required exact JOB POSTING LINK when one is supplied, tracking language, attachments, or an unsubscribe paragraph.
- Match the writing samples' voice. End with the supplied signature.

JOB: {json.dumps({'title': job.get('title'), 'company': job.get('company'), 'location': job.get('location'), 'description': (job.get('full_description') or '')[:8000]})}
JOB POSTING LINK: {json.dumps(job_link)}
CANDIDATE NAME: {json.dumps(candidate_name)}
MASTER RESUME (contact details removed): {json.dumps(master_resume)}
CANDIDATE FACTS: {json.dumps(resume_facts)}
OFFICIAL COMPANY RESEARCH: {json.dumps(safe_research)}
RECIPIENTS: {json.dumps([{'person_id': r['person_id'], 'first_name': r.get('first_name'), 'name': r.get('name'), 'title': r.get('title'), 'kind': r.get('candidate_kind'), 'reason': r.get('relevance_reason')} for r in recipients])}
WRITING SAMPLES: {json.dumps(samples)}
SIGNATURE: {signature}
{feedback_instruction}
"""
    client = get_client()
    result = _parse_message_output(client.ask(prompt, temperature=0.3, max_tokens=3500))
    errors = _message_errors(
        job, recipients, result, signature, evidence=number_evidence
    )
    if errors:
        invalid_ids = set(errors)
        invalid_recipients = [item for item in recipients if item["person_id"] in invalid_ids]
        invalid_drafts = [item for item in result if str(item.get("person_id")) in invalid_ids]
        repair_prompt = f"""{prompt}

Repair ONLY the recipients listed below. Return a JSON array containing exactly those recipients and no others.
VALIDATION FAILURES: {json.dumps(errors)}
INVALID RECIPIENTS: {json.dumps(invalid_recipients)}
INVALID DRAFTS: {json.dumps(invalid_drafts)}
"""
        repaired = _parse_message_output(
            client.ask(repair_prompt, temperature=0.2, max_tokens=2500)
        )
        repaired_by_id = {str(item.get("person_id")): item for item in repaired}
        result = [
            repaired_by_id.get(str(item.get("person_id")), item)
            if str(item.get("person_id")) in invalid_ids else item
            for item in result
        ]
        existing_ids = {str(item.get("person_id")) for item in result}
        result.extend(
            item for person_id, item in repaired_by_id.items() if person_id not in existing_ids
        )
        errors = _message_errors(
            job, recipients, result, signature, evidence=number_evidence
        )
    by_id = {str(item.get("person_id")): item for item in result if isinstance(item, dict)}
    output = []
    for recipient in recipients:
        item = by_id.get(recipient["person_id"], {})
        subject = str(item.get("subject") or "").strip()
        body = str(item.get("body_text") or "").strip()
        validation_errors = errors.get(recipient["person_id"], [])
        if not validation_errors and (
            not subject or not body or len(subject) > 200 or len(body) > 4000
        ):
            continue
        output.append({
            **recipient,
            "subject": subject[:200],
            "body_text": body[:4000],
            "used_facts": item.get("used_facts") or [],
            "validation_errors": validation_errors,
        })
    return output
