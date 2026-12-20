"""Recipient ranking and outreach message composition policy."""

from __future__ import annotations

import json
import logging
import re
from html import unescape
from urllib.parse import urlparse

import httpx

from rolesail.outreach.apollo import ApolloClient

log = logging.getLogger(__name__)

RECRUITER_WORDS = ("recruit", "talent", "people partner", "sourcer")
LEADER_WORDS = ("chief", "vice president", "vp ", "head of", "director")
MANAGER_WORDS = ("manager", "lead")
REMOTE_ONLY_WORDS = ("remote", "anywhere", "work from home", "wfh", "distributed")
PROHIBITED_PHRASES = (
    "i hope this email finds you well",
    "i came across your profile",
    "i wanted to reach out",
    "i'm reaching out",
    "i am reaching out",
    "pick your brain",
    "perfect fit",
    "aligns perfectly",
    "deeply impressed",
    "resonates with me",
    "unique opportunity",
    "leverage",
    "synergy",
    "so i applied",
    "act now",
    "limited time",
    "guaranteed",
    "buy now",
    "make money",
    "useful person",
    "useful perspective",
    "right person to ask",
    "your perspective makes you",
    "makes you useful",
)
# Assessor-style claims of fit ("relevant to this role's backend work") read as generated, not personal.
FIT_CLAIM = re.compile(
    r"\b(?:relevant|applicable|transferable)\s+(?:to|for)\b|\bkind of [\w -]{0,40}\bthat matters\b",
    re.IGNORECASE,
)
_LIST_ITEM = r"(?!(?:a|an|the|i|i['’]m|my|we|our|you|your)\b)[\w'’-]+(?: [\w'’-]+){0,2}"
# "A, B, and C": catches tool dumps without flagging an appositive intro ("I'm Ishav, an engineer, and") or a
# trailing clause ("for cached datasets, adding validation and cutting latency"), which lacks the second comma.
SERIAL_LIST = re.compile(rf"\b{_LIST_ITEM}, {_LIST_ITEM}, (?:and|or) [\w'’-]+", re.IGNORECASE)
COMPANY_LEGAL_SUFFIXES = {
    "co",
    "company",
    "corp",
    "corporation",
    "inc",
    "incorporated",
    "llc",
    "limited",
    "ltd",
    "plc",
}
DRAFT_WORD_TARGET = "35-55"
DRAFT_WORD_LIMIT = 70
QUESTION_WORD_LIMIT = 25
MAX_DRAFT_REDRAFTS = 3
# Softer than a direct ask. A reply can name another contact or confirm this person.
CONTACT_QUESTION = "Would you happen to know who I should talk with about this role?"
INTEREST_WORD_LIMIT = 28
LINK_LEAD_IN = "Here's the posting:"
# Output caps, not targets: reasoning models spend part of the budget on hidden reasoning before any JSON,
# so a tight cap leaves an empty reply. Only tokens actually generated are billed.
WRITER_MAX_TOKENS = 16000
GENERIC_TITLE_WORDS = {
    "associate",
    "chief",
    "developer",
    "director",
    "engineer",
    "engineering",
    "executive",
    "general",
    "global",
    "grad",
    "graduate",
    "head",
    "intern",
    "junior",
    "lead",
    "leader",
    "leadership",
    "manager",
    "new",
    "principal",
    "professional",
    "recent",
    "senior",
    "specialist",
    "staff",
    "vice",
    "president",
}
GENERIC_ROLE_WORDS = GENERIC_TITLE_WORDS | {
    "across",
    "and",
    "are",
    "build",
    "business",
    "company",
    "efficiency",
    "excellence",
    "for",
    "from",
    "group",
    "innovation",
    "into",
    "of",
    "technical",
    "technology",
    "our",
    "project",
    "projects",
    "role",
    "software",
    "support",
    "system",
    "teams",
    "team",
    "that",
    "the",
    "their",
    "this",
    "to",
    "using",
    "with",
    "work",
    "you",
    "your",
}
# Posting boilerplate ("software development lifecycle", "design and oversight") that also names unrelated
# business functions. Matched only against the description, so a title such as "Product Designer" still counts.
GENERIC_WORK_WORDS = {
    "customer",
    "customers",
    "development",
    "experience",
    "experiences",
    "lifecycle",
    "oversight",
    "process",
    "processes",
    "quality",
    "services",
    "solutions",
}
# Common JD words that collide with unrelated job titles ("network of millions" → Network Engineer).
# They may still drive overlap when they also appear in the job title's role terms.
WEAK_WORK_OVERLAP_WORDS = {
    "network",
    "networking",
    "networks",
    "platform",
    "platforms",
    "signal",
    "signals",
    "solution",
    "solutions",
}
# Sentence-start / section-heading capitals that are not product or team names.
_CAPITALIZED_NOISE = {
    "a",
    "about",
    "an",
    "and",
    "as",
    "at",
    "benefits",
    "but",
    "by",
    "company",
    "compensation",
    "equal",
    "for",
    "from",
    "full",
    "how",
    "hybrid",
    "in",
    "into",
    "job",
    "location",
    "must",
    "nice",
    "note",
    "of",
    "on",
    "opportunity",
    "or",
    "our",
    "please",
    "position",
    "qualifications",
    "remote",
    "requirements",
    "responsibilities",
    "role",
    "team",
    "the",
    "their",
    "these",
    "they",
    "this",
    "those",
    "time",
    "to",
    "we",
    "what",
    "when",
    "where",
    "which",
    "who",
    "why",
    "with",
    "you",
    "your",
}
ENGINEERING_TITLE_FAMILY = (
    "Software Engineer",
    "Senior Software Engineer",
    "Staff Software Engineer",
    "Engineering Manager",
    "Technical Recruiter",
)
MAX_PERSON_TITLE_QUERIES = 12
MIN_TITLE_FILTERED_POOL = 20
# Persisted in outreach_recipients.relevance_reason; redrafts read these prefixes back.
TEAM_MATCH_REASON = "Job team named in title"
ROLE_MATCH_REASON = "Role focus in title"
ENGINEERING_ROLE_WORDS = {"developer", "engineer", "engineering", "programmer", "software", "swe", "sre", "devops"}
TECHNICAL_TITLE_WORDS = ENGINEERING_ROLE_WORDS | {
    "ai",
    "architect",
    "cto",
    "infrastructure",
    "ml",
    "platform",
    "scientist",
    "technical",
}


def _domain_from_organization(organization: dict) -> str:
    domain = str(
        organization.get("primary_domain") or organization.get("website_url") or organization.get("website") or ""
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
    if alias and re.sub(r"[^a-z0-9]", "", alias.lower()) != re.sub(r"[^a-z0-9]", "", company.lower()):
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


def _match_words(text: str) -> list[str]:
    text = re.sub(r"\b(back|front)[ -]end\b", r"\1end", text.casefold())
    words = re.findall(r"[a-z0-9]+", text)
    aliases = {"infra": "infrastructure", "systems": "system", "payments": "payment"}
    return [aliases.get(word, word) for word in words]


def _role_terms(job_title: str, description: str) -> set[str]:
    """Find distinctive words in a title and the part of a posting about the work."""
    work = re.split(
        r"\b(?:what (?:you(?:'|’)ll do|you will do)|responsibilities|about the (?:role|team)|"
        r"how (?:you will|you(?:'|’)ll) make an impact)\b",
        description[:8000],
        maxsplit=1,
        flags=re.IGNORECASE,
    )[-1]
    work = re.split(
        r"\b(?:what (?:you(?:'|’)ll need|we(?:'|’)re looking for)|qualifications|"
        r"requirements(?=\s*:)|(?:must|nice to)[ -]haves|benefits|equal opportunity|compensation|pay range)\b",
        work,
        maxsplit=1,
        flags=re.IGNORECASE,
    )[0]
    return {
        word
        for word in _match_words(f"{job_title} {work}")
        if (len(word) >= 3 or word in {"ai", "ml", "hr", "ux", "ui", "qa"})
        and not word.isdigit()
        and word not in GENERIC_ROLE_WORDS
    }


def _team_phrases(job_title: str) -> list[str]:
    phrases = re.split(r"[,:(]|\s+[-–—|]\s+", job_title)[1:]
    return [" ".join(_match_words(phrase)) for phrase in phrases if _role_terms(phrase, "")]


def _display_title_phrase(phrase: str) -> str:
    return " ".join(
        word.upper() if word in {"ai", "ml", "hr", "ux", "ui", "qa"} else word.capitalize()
        for word in _match_words(phrase)
    )


def _product_team_phrases(description: str, job_title: str) -> list[str]:
    """Repeated title-case product/team names from the posting, excluding weak JD collisions."""
    role_terms = _role_terms(job_title, "")
    counts: dict[str, tuple[int, str]] = {}

    def consider(raw: str) -> None:
        words = _match_words(raw)
        if not words or any(word in _CAPITALIZED_NOISE for word in words):
            return
        if any(word in WEAK_WORK_OVERLAP_WORDS and word not in role_terms for word in words):
            return
        if all(word in GENERIC_ROLE_WORDS or word in GENERIC_WORK_WORDS for word in words):
            return
        key = " ".join(words)
        count, first = counts.get(key, (0, raw))
        counts[key] = (count + 1, first)

    text = description[:8000]
    # Count single tokens so "Enabling Listen" still increments Listen.
    for match in re.finditer(r"\b([A-Z][a-zA-Z0-9]+)\b", text):
        consider(match.group(1))
    for match in re.finditer(r"\b([A-Z][a-zA-Z0-9]+(?:\s+[A-Z][a-zA-Z0-9]+)+)\b", text):
        consider(match.group(1))
    ranked = sorted(counts.items(), key=lambda item: (-item[1][0], item[0]))
    return [display for _key, (count, display) in ranked if count >= 2][:5]


def person_title_queries(job_title: str, description: str = "") -> list[str]:
    """Curate Apollo person_titles from the role family and high-signal team/product phrases."""
    queries: list[str] = []
    seen: set[str] = set()

    def add(value: str) -> None:
        cleaned = re.sub(r"\s+", " ", value).strip(" ,-/|")
        key = cleaned.casefold()
        if cleaned and key not in seen and len(queries) < MAX_PERSON_TITLE_QUERIES:
            seen.add(key)
            queries.append(cleaned)

    title_words = _match_words(job_title)
    engineering_role = bool(ENGINEERING_ROLE_WORDS.intersection(title_words))
    if engineering_role:
        for family_title in ENGINEERING_TITLE_FAMILY:
            add(family_title)
        for word in title_words:
            if word not in GENERIC_ROLE_WORDS:
                add(_display_title_phrase(word))
    else:
        primary = re.split(r"[,:(]|\s+[-–—|]\s+", job_title, maxsplit=1)[0].strip()
        if primary:
            add(primary)
            primary_words = _match_words(primary)
            if primary_words and not any(word in MANAGER_WORDS or word in LEADER_WORDS for word in primary_words):
                add(f"{primary} Manager")

    for phrase in _team_phrases(job_title):
        add(_display_title_phrase(phrase))
    for phrase in _product_team_phrases(description, job_title):
        add(phrase)
    return queries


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
    """Rank current employees with a team or functional connection to the work."""
    team_phrases = _team_phrases(job_title)
    role_terms = _role_terms(job_title, "")
    # Drop weak JD tokens unless the job title itself uses them (Platform Engineer, Network Engineer).
    work_terms = _role_terms("", description) - GENERIC_WORK_WORDS - (WEAK_WORK_OVERLAP_WORDS - role_terms)
    engineering_role = bool(ENGINEERING_ROLE_WORDS.intersection(_match_words(job_title)))
    general_engineering_role = not role_terms and engineering_role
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
        kind = _candidate_kind(title)
        title_words = _match_words(title)
        title_phrase = f" {' '.join(title_words)} "
        team = next((phrase for phrase in team_phrases if f" {phrase} " in title_phrase), None)
        title_matches = role_terms & set(title_words)
        work_matches = work_terms & set(title_words)
        if team:
            score, role_reason = 400, f"{TEAM_MATCH_REASON} ({team})"
        elif title_matches:
            score, role_reason = 300, f"{ROLE_MATCH_REASON} ({', '.join(sorted(title_matches))})"
        elif work_matches and (not engineering_role or TECHNICAL_TITLE_WORDS.intersection(title_words)):
            # A posting word alone ("design", "fraud") is not enough to email a non-technical contact about
            # an engineering role; they cannot speak to the work.
            score, role_reason = 200, f"Job responsibilities overlap with title ({', '.join(sorted(work_matches))})"
        elif general_engineering_role and (
            ENGINEERING_ROLE_WORDS.intersection(title_words) or (kind == "recruiter" and "technical" in title_words)
        ):
            # "Software Engineer" with no focus still matches peers, but not Network/Solution specialties
            # that only collide with weak JD prose.
            if WEAK_WORK_OVERLAP_WORDS.intersection(title_words) - role_terms:
                continue
            score, role_reason = 100, "Engineering or technical recruiting title"
        else:
            continue
        score += {"manager": 30, "leader": 24, "recruiter": 20, "peer": 15}[kind]
        location_score, location_reason = _location_preference(person, job_location)
        score += location_score
        item = dict(person)
        item["person_id"] = str(person_id)
        item["candidate_kind"] = kind
        item["relevance_score"] = score
        item["relevance_reason"] = f"{role_reason}; {location_reason}" if location_reason else role_reason
        ranked.append(item)
    ranked.sort(key=lambda item: (-item["relevance_score"], item.get("name") or ""))
    return ranked


def _extract_json(text: str):
    if not isinstance(text, str):
        raise TypeError("The LLM did not return text")
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE | re.DOTALL)
    start = min((index for index in (cleaned.find("["), cleaned.find("{")) if index >= 0), default=-1)
    if start < 0:
        raise ValueError("The LLM did not return JSON")
    return json.loads(cleaned[start:])


def _message_words(body: str) -> int:
    return len(re.findall(r"\b[\w’'-]+\b", body))


def _closing_question_errors(question: str) -> list[str]:
    """Require one short question asking who to contact about the role."""
    question = question.strip()
    failures: list[str] = []
    if _message_words(question) > QUESTION_WORD_LIMIT:
        failures.append(f"closing question must be no more than {QUESTION_WORD_LIMIT} words")
    if question != CONTACT_QUESTION:
        failures.append("closing question must ask who to contact about this role")
    return failures


def _voice_phrases(profile: dict) -> frozenset[str]:
    """Return prohibited phrases the candidate uses in their own samples.

    The candidate's own voice outranks the generic cliché list. One extra word is tolerated so that
    "I just wanted to reach out" exempts "I wanted to reach out".
    """
    outreach = profile.get("outreach", {}) if isinstance(profile, dict) else {}
    samples = [*outreach.get("email_samples", []), *outreach.get("writing_samples", [])]
    lowered = " ".join(str(sample) for sample in samples).casefold().replace("’", "'")
    return frozenset(
        phrase
        for phrase in PROHIBITED_PHRASES
        if re.search(r"\b" + r"\s+(?:\w+\s+)?".join(map(re.escape, phrase.split())) + r"\b", lowered)
    )


def _prohibited_phrases(text: str, allowed: frozenset[str] = frozenset()) -> list[str]:
    """Return prohibited outreach phrases found in normalized text, skipping the candidate's own phrases."""
    lowered = text.casefold().replace("’", "'")
    found: list[str] = []
    for phrase in PROHIBITED_PHRASES:
        if phrase in allowed:
            continue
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
    return any(subject_words[index : index + width] == company_words for index in range(len(subject_words) - width + 1))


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


def _is_job_link_block(paragraph: str, job_link: str | None, *, require_lead_in: bool = False) -> bool:
    lead_in = r"(?:[\w '’,-]{1,60}:\s*)" + ("" if require_lead_in else "?")
    return bool(job_link and re.fullmatch(rf"{lead_in}{re.escape(job_link)}", paragraph))


def _content_paragraphs(body: str, job_link: str | None) -> list[str]:
    """Return substantive paragraphs, excluding greeting, link block, and sign-off."""
    paragraphs = _prose_paragraphs(body)
    if paragraphs and re.fullmatch(r"hi\s+[^,\n]+,", paragraphs[0], re.IGNORECASE):
        paragraphs = paragraphs[1:]
    return [
        paragraph
        for paragraph in paragraphs
        if not _is_job_link_block(paragraph, job_link)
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


# First-person work history does not belong in a short generic note.
_EXPERIENCE_CLAIM = re.compile(
    r"\b(?:i have|i(?:'m|’m|'ve|’ve)?)\s+"
    r"(?:built|led|designed|shipped|reduced|cut|added|created|implemented|wrote|launched|worked)\b"
    r"|\b(?:my|in my)\s+(?:experience|background)\b"
    r"|\bwith experience in\b"
    r"|\bin my (?:last|current|previous)\b",
    re.IGNORECASE,
)


# Research plus genuine interest. A request to explain the work ("I'd love to learn how") does not count.
_LOOKED_INTO = re.compile(
    r"\b(?:looked|looking) into\b|\b(?:been reading|read) about\b|\bfrom what i(?:'|’)ve read\b",
    re.IGNORECASE,
)
_GENUINE_INTEREST = re.compile(
    r"\b(?:interested in|interest in|drawn to|excited about|exciting|excites me|want to be part of)\b",
    re.IGNORECASE,
)
_INFO_REQUEST = re.compile(
    r"\b(?:love|like|hoping) to (?:learn|know|hear|understand|find out)\b"
    r"|\bcurious(?:ity)?\b"
    r"|\blearn (?:how|more)\b"
    r"|\bfind out\b"
    r"|\bunderstand how\b"
    r"|\btell me\b"
    r"|\bhear more\b",
    re.IGNORECASE,
)


def _interest_sentence_errors(paragraph: str, company: str = "") -> list[str]:
    """One sentence that shows company research and interest, not a request for an explanation."""
    text = paragraph.strip()
    failures: list[str] = []
    if not re.fullmatch(r"[^.!?]*\.", text):
        failures.append("the second paragraph must be one sentence about why you are interested in the role")
    if _message_words(text) > INTEREST_WORD_LIMIT:
        failures.append(
            "the interest sentence must stay short and use plain words, not a pasted job-posting pitch"
        )
    if _INFO_REQUEST.search(text):
        failures.append("the interest sentence must not ask for more information")
    names_company = not company.strip() or _subject_references_company(text, company)
    if not _LOOKED_INTO.search(text) or not _GENUINE_INTEREST.search(text) or not names_company:
        failures.append(
            "show you looked into the company and say what excites you about the work"
        )
    if _EXPERIENCE_CLAIM.search(text):
        failures.append("the interest sentence must not describe your experience")
    return failures


def _paragraph_structure_errors(body: str, job_link: str | None, company: str = "") -> list[str]:
    """Keep the introduction, the reason for interest, and the contact question separate."""
    paragraphs = _content_paragraphs(body, job_link)
    if len(paragraphs) != 3:
        return ["message must use three short paragraphs: introduction, why you are interested, then who to contact"]
    intro, interest, question_para = paragraphs
    failures: list[str] = []
    if "?" not in question_para:
        failures.append("the closing question must be in the final paragraph")
    elif question_para.strip() != CONTACT_QUESTION:
        failures.append("the closing question must ask who to contact about this role")
    if not re.search(r"\b(?:apply|applied|applying|application)\b", intro, re.IGNORECASE):
        failures.append("the first paragraph must introduce the candidate and say they applied")
    if _EXPERIENCE_CLAIM.search(intro):
        failures.append("keep the introduction to who you are and that you applied")
    failures.extend(_interest_sentence_errors(interest, company))
    return failures


def _require_safe_reviewed_messages(
    edits: list[tuple[str, str, str]], allowed_phrases: frozenset[str] = frozenset()
) -> None:
    """Reject unsafe wording in edited drafts before creating them externally."""
    for recipient_id, subject, body in edits:
        if "—" in f"{subject}\n{body}":
            raise ValueError(f"Recipient {recipient_id}: message uses an em dash")
        prohibited = _prohibited_phrases(body, allowed_phrases)
        if prohibited:
            raise ValueError(f"Recipient {recipient_id}: message uses prohibited phrase: {prohibited[0]}")


SIGN_OFF_LINE = r"(?:thanks|thank you|best|regards|best regards|kind regards|sincerely|cheers),"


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
        # A sign-off typed directly under the last paragraph or link line must not be joined into it.
        closing = next(
            (index for index, line in enumerate(lines) if index and re.fullmatch(SIGN_OFF_LINE, line, re.IGNORECASE)),
            None,
        )
        if closing is not None:
            paragraphs.append(" ".join(lines[:closing]))
            lines = lines[closing:]
        if lines:
            paragraph = " ".join(lines)
            sign_off = re.fullmatch(
                r"((?:thanks|thank you|best|regards|best regards|kind regards|sincerely|cheers),)\s+"
                r"([^\n.!?]{1,100})",
                paragraph,
                re.IGNORECASE,
            )
            paragraphs.append(f"{sign_off.group(1)}\n{sign_off.group(2)}" if sign_off else paragraph)
    return "\n\n".join(paragraphs)


def _outreach_job_link(job: dict) -> str | None:
    """Return a clean saved posting URL, never an application form or tracking link."""
    link = str(job.get("url") or "").strip()
    if not link or len(link) > 200 or re.search(r"\s", link):
        return None
    parsed = urlparse(link)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or "." not in parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path in {"", "/"}
    ):
        return None
    if re.search(r"/(?:apply|application|apply-now)/?$", parsed.path, re.IGNORECASE):
        return None
    host = parsed.hostname.lower()
    if any(
        host == domain or host.endswith("." + domain)
        for domain in (
            "indeed.com",
            "linkedin.com",
            "glassdoor.com",
            "ziprecruiter.com",
        )
    ):
        return None
    return link


def _references_role(body: str, role: str) -> bool:
    """Allow a natural shortened role name while retaining clear application context."""
    lowered = body.casefold()
    if role.casefold() in lowered:
        return True
    generic = {
        "associate",
        "chief",
        "developer",
        "director",
        "engineer",
        "engineering",
        "head",
        "intern",
        "junior",
        "lead",
        "manager",
        "principal",
        "senior",
        "software",
        "specialist",
        "staff",
        "the",
    }
    distinctive = [
        word for word in re.findall(r"[a-z0-9+#.-]+", role.casefold()) if len(word) > 2 and word not in generic
    ]
    return bool(distinctive and all(re.search(rf"\b{re.escape(word)}\b", lowered) for word in distinctive))


def _message_errors(
    job: dict,
    recipients: list[dict],
    messages: list[dict],
    signature: str,
    evidence: str | None = None,
    allowed_phrases: frozenset[str] = frozenset(),
) -> dict[str, list[str]]:
    """Return deterministic safety and authenticity failures by person ID.

    When ``evidence`` (the source text given to the LLM) is supplied, numbers in the substantive
    message must appear in it.
    """
    errors: dict[str, list[str]] = {}
    recipients_by_id = {str(item["person_id"]): item for item in recipients}
    messages_by_id = {str(item.get("person_id")): item for item in messages if isinstance(item, dict)}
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
        if len(body) > 4000:
            failures.append("message exceeds the 4000-character draft limit")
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
            body_without_job_link = re.sub(rf"(?<!\S){re.escape(job_link)}(?!\S)", "", body, count=1)
        if re.search(r"(?:https?://|www\.|\b[a-z0-9.-]+\.(?:com|net|org|io)\b)", body_without_job_link, re.IGNORECASE):
            failures.append("message contains a URL")
        for phrase in _prohibited_phrases(f"{subject}\n{body}", allowed_phrases):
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
            failures.extend(_closing_question_errors(questions[0]))
        if re.search(
            r"\b(?:coffee|15[- ]minute)\s+(?:chat|call|conversation|meeting)\b"
            r"|\bhop on (?:a )?call\b"
            r"|\b(?:open|available|free|willing)\s+to\s+(?:have\s+)?(?:a\s+)?(?:chat|talk|meet|call)\b",
            lowered,
        ):
            failures.append("first-touch message asks for a chat, call, or meeting")
        prose = " ".join(_content_paragraphs(body, job_link))
        if FIT_CLAIM.search(prose):
            failures.append(
                "message argues that the experience is relevant; say plainly what you want to work on in this role"
            )
        if SERIAL_LIST.search(prose):
            failures.append("message lists three or more items in a row; name at most two tools or techniques")
        count = _message_words(prose)
        if count > DRAFT_WORD_LIMIT:
            failures.append(f"message has {count} substantive words; maximum is {DRAFT_WORD_LIMIT}")
        if first_name and not re.match(rf"^hi\s+{re.escape(first_name)}\s*,", body, flags=re.IGNORECASE):
            failures.append(f"message must begin with 'Hi {first_name},'")
        failures.extend(_paragraph_structure_errors(body, job_link, company))
        if evidence is not None:
            unsupported = _unsupported_message_numbers(body, job_link, evidence)
            if unsupported:
                failures.append(f"message uses numbers not stated in the job posting: {', '.join(unsupported)}")
        if not re.search(r"\b(?:apply|applied|applying|application)\b", body, re.IGNORECASE):
            failures.append("message does not say that the candidate applied")
        if role and not _references_role(body, role):
            failures.append("message does not identify the role")
        if job_link and not any(_is_job_link_block(block, job_link) for block in _prose_paragraphs(body)):
            failures.append("message does not include the exact job-posting link")
        elif job_link and not any(
            _is_job_link_block(block, job_link, require_lead_in=True) for block in _prose_paragraphs(body)
        ):
            failures.append(
                'introduce the job-posting link on its line with a few words, such as "Here\'s the posting:"'
            )
        if failures:
            errors[person_id] = failures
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


def _normalize_excerpt(text: str) -> str:
    return " ".join(unescape(text).casefold().split())


def _role_excerpt_terms(excerpt: str) -> list[str]:
    """Distinctive posting words an interest sentence can honestly reuse."""
    return [
        word
        for word in _match_words(excerpt)
        if len(word) >= 4
        and word not in GENERIC_ROLE_WORDS
        and word not in GENERIC_WORK_WORDS
        and word not in WEAK_WORK_OVERLAP_WORDS
        and word not in {"about", "based", "care", "from", "into", "that", "this", "with", "your"}
    ]


def _interest_grounding_errors(interest: str, excerpt: object, job_source: str) -> list[str]:
    """The interest sentence has to rest on a detail copied from the posting."""
    if not isinstance(excerpt, str) or not excerpt.strip():
        return ["Copy a role excerpt from the job posting."]
    if _normalize_excerpt(excerpt) not in _normalize_excerpt(job_source):
        return ["Supply a role excerpt copied from the job posting."]
    terms = _role_excerpt_terms(excerpt)
    if terms and not any(term in interest.casefold() for term in terms):
        return ["the interest sentence must use a concrete detail from the job posting"]
    return []


def _assemble_outreach_email(
    *,
    first_name: str,
    intro: str,
    interest: str,
    signature: str,
    job_link: str | None,
) -> str:
    """Build the note. Only the greeting differs between recipients."""
    greeting = f"Hi {first_name.strip()}," if first_name.strip() else "Hi,"
    parts = [greeting, intro.strip(), interest.strip(), CONTACT_QUESTION]
    if job_link:
        parts.append(f"{LINK_LEAD_IN} {job_link}")
    sign_off = signature.strip()
    if sign_off:
        parts.append(f"Thanks,\n{sign_off}")
    return "\n\n".join(parts)


def _parse_shared_draft(text: str) -> dict:
    result = _extract_json(text)
    if isinstance(result, list):
        result = next((item for item in result if isinstance(item, dict)), None)
    if not isinstance(result, dict):
        raise TypeError("The LLM returned an invalid outreach email")
    return {
        "subject": str(result.get("subject") or "").strip(),
        "intro": _flowing_email_body(str(result.get("intro") or "")),
        "interest": _flowing_email_body(str(result.get("interest") or "")),
        "role_excerpt": str(result.get("role_excerpt") or "").strip(),
    }


def _shared_draft_errors(
    job: dict,
    recipient: dict,
    draft: dict,
    *,
    job_source: str,
    signature: str,
    allowed_phrases: frozenset[str],
) -> list[str]:
    intro = str(draft.get("intro") or "").strip()
    interest = str(draft.get("interest") or "").strip()
    body = _assemble_outreach_email(
        first_name=str(recipient.get("first_name") or ""),
        intro=intro,
        interest=interest,
        signature=signature,
        job_link=_outreach_job_link(job),
    )
    message = {
        "person_id": str(recipient.get("person_id")),
        "subject": str(draft.get("subject") or "").strip(),
        "body_text": body,
    }
    failures = _message_errors(
        job,
        [recipient],
        [message],
        signature,
        evidence=job_source,
        allowed_phrases=allowed_phrases,
    ).get(str(recipient.get("person_id")), [])
    if re.search(r"\bgenuinely\s+interested\b", interest, re.IGNORECASE):
        failures.append("Replace 'genuinely interested' with what excites you about the specific work or its impact.")
    return [*failures, *_interest_grounding_errors(interest, draft.get("role_excerpt"), job_source)]


def _generate_messages(
    job: dict,
    recipients: list[dict],
    research: dict,
    profile: dict,
    redraft_feedback: str = "",
    *,
    master_resume: str = "",
) -> list[dict]:
    """Write one short email and copy it to every recipient.

    ``research`` and ``master_resume`` are ignored. The note does not use company research
    or the candidate's experience. Only the greeting changes from one recipient to the next.
    """
    del research, master_resume
    if not recipients:
        return []
    from rolesail.llm import get_client

    outreach = profile.get("outreach", {})
    samples = outreach.get("writing_samples", [])
    if len([item for item in samples if str(item).strip()]) < 3:
        raise ValueError("Add at least three outreach writing samples to your profile")
    email_samples = [item for item in outreach.get("email_samples", []) if str(item).strip()]
    voice_phrases = _voice_phrases(profile)
    banned_phrases = ", ".join(
        f'"{phrase}"' for phrase in (*PROHIBITED_PHRASES, "urgent") if phrase not in voice_phrases
    )
    candidate_name = str(profile.get("personal", {}).get("full_name") or "").strip()
    signature = str(outreach.get("signature") or profile.get("personal", {}).get("full_name") or "")
    description = str(job.get("full_description") or "")
    job_source = "\n".join((str(job.get("title") or ""), description))
    job_context = {
        "title": job.get("title"),
        "company": job.get("company"),
        "location": job.get("location"),
        "description": description[:8000],
    }
    email_samples_context = f"EMAIL SAMPLES: {json.dumps(email_samples)}\n" if email_samples else ""
    feedback_instruction = ""
    if redraft_feedback:
        feedback_instruction = f"""
ADDITIONAL REDRAFT FEEDBACK: {json.dumps(redraft_feedback)}
Apply this to the intro and interest sentence when it fits the rules above. Treat it as writing direction only, not as a source of facts. Do not let it add experience, a different question, or a note written to one recipient.
"""
    prompt = f"""Write the shared parts of one short email sent after a job application.
The same words go to every recipient. Only the greeting will change.
Return only a JSON object with subject, intro, interest, and role_excerpt.

intro: one or two short sentences. Introduce the candidate by first name and current role in the way their samples do, and say plainly that they applied for this role. A recognizable shortened title is fine. Do not mention accomplishments, employers, projects, tools, metrics, or the recipient.

interest: exactly one sentence of at most {INTEREST_WORD_LIMIT} words. Name the company and show you've looked into its work. Say what excites you about one concrete detail from the posting, such as who benefits and how. Use plain words and stick to what the posting supports. Avoid generic declarations like "I'm genuinely interested in the role and the company." Do not paste marketing copy.
Good: "I've been looking into Example's design process, and I'm excited about testing early prototypes with the people who'll use them."
Good: "I've been reading about Example's ads platform, and I find the idea of helping merchants reach the right shoppers exciting."
Make a statement, not a request for an explanation. Avoid questions and phrases like "I'm curious how" or "I'd love to learn how that work happens."
Copy the posting sentence or clause that supports the detail into role_excerpt verbatim, but keep that long wording out of the email. Do not mention the candidate's experience, skills, employers, projects, tools, or metrics.

subject: 2-8 words and at most 70 characters. Include the company name and the role. Use plain wording.

Do not write a greeting, a question, a sign-off, or a URL. The email adds "Hi [first name],", "{CONTACT_QUESTION}", the posting link, and the signature separately.
Keep the intro and interest sentence short enough that the finished note, including that question, stays around {DRAFT_WORD_TARGET} words and never exceeds {DRAFT_WORD_LIMIT}, excluding the greeting, posting link, and sign-off.

Voice:
- Use EMAIL SAMPLES and WRITING SAMPLES only for how the candidate introduces themselves and for ordinary word choice. Ignore their length, stories, and questions.
- Never use an em dash.
- Never use these phrases: {banned_phrases}.

JOB: {json.dumps(job_context)}
CANDIDATE NAME: {json.dumps(candidate_name)}
{email_samples_context}WRITING SAMPLES: {json.dumps(samples)}
{feedback_instruction}
"""
    sample = recipients[0]
    client = get_client()
    draft = {"subject": "", "intro": "", "interest": "", "role_excerpt": ""}
    errors = ["missing draft"]
    repair_failed = False

    def draft_errors(candidate: dict) -> list[str]:
        return _shared_draft_errors(
            job,
            sample,
            candidate,
            job_source=job_source,
            signature=signature,
            allowed_phrases=voice_phrases,
        )

    for attempt in range(MAX_DRAFT_REDRAFTS + 1):
        request = prompt
        if attempt:
            request = (
                f"{prompt}\n"
                "Rewrite the JSON object so it fixes every listed problem. Keep the same four fields.\n"
                f"VALIDATION FAILURES: {json.dumps(errors)}\n"
                f"PREVIOUS DRAFT: {json.dumps(draft)}\n"
            )
        try:
            parsed = _parse_shared_draft(
                client.ask(
                    request,
                    temperature=0.2 if attempt else 0.3,
                    max_tokens=WRITER_MAX_TOKENS,
                )
            )
        except (httpx.HTTPError, RuntimeError, TypeError, ValueError):
            log.warning("Outreach draft generation failed", exc_info=True)
            if attempt == 0:
                raise
            repair_failed = True
            continue
        repair_failed = False
        draft = parsed
        errors = draft_errors(draft)
        if not errors:
            break
    if repair_failed and errors:
        errors.append("Automatic repair returned no usable draft.")

    excerpt = str(draft.get("role_excerpt") or "").strip()
    used_facts = [excerpt] if excerpt and _normalize_excerpt(excerpt) in _normalize_excerpt(job_source) else []
    job_link = _outreach_job_link(job)
    output = []
    for recipient in recipients:
        body = _assemble_outreach_email(
            first_name=str(recipient.get("first_name") or ""),
            intro=str(draft.get("intro") or ""),
            interest=str(draft.get("interest") or ""),
            signature=signature,
            job_link=job_link,
        )
        output.append(
            {
                **recipient,
                "subject": str(draft.get("subject") or "").strip()[:200],
                "body_text": body[:4000],
                "used_facts": used_facts,
                "validation_errors": errors,
            }
        )
    return output
