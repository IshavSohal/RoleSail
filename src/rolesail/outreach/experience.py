"""Deterministic shortlist of resume accomplishments for an outreach email.

The writer model otherwise picks a different accomplishment on every run. Ranking resume bullets by
overlap with the posting keeps the choice stable and explainable before any LLM call.
"""

from __future__ import annotations

import re

from rolesail.scoring.tailor import resume_items_with_context

SHORTLIST_SIZE = 3
TITLE_TERM_WEIGHT = 3.0
SKILL_TERM_WEIGHT = 2.0
WORK_MULTIPLIER = 1.3
RESULT_BONUS = 0.5
# A term found in many of the candidate's own bullets (for example "agent" on an AI resume) says little about
# which bullet fits this job best.
COMMON_TERM_SHARE = 0.25

_STOPWORDS = {
    # English and posting filler.
    "a", "about", "across", "after", "all", "also", "an", "and", "any", "are", "as", "at", "be", "been", "both",
    "but", "by", "can", "day", "each", "end", "ensure", "every", "for", "from", "has", "have", "help", "how", "in",
    "into", "is", "it", "its", "may", "more", "most", "new", "not", "of", "on", "one", "or", "other", "our", "over",
    "own", "per", "such", "than", "that", "the", "their", "them", "these", "they", "this", "through", "to", "up",
    "us", "use", "using", "via", "we", "well", "what", "when", "where", "which", "while", "who", "will", "with",
    "within", "you", "your",
    # Job-posting boilerplate.
    "ability", "able", "bachelor", "based", "candidate", "career", "company", "degree", "equivalent", "experience",
    "familiarity", "job", "opportunity", "preferred", "qualification", "relevant", "responsibility", "role",
    "skill", "specific", "strong", "success", "understanding", "year",
    # Resume verbs, units, and generic outcomes that say nothing about the kind of work.
    "achieving", "added", "applied", "build", "built", "created", "cutting", "daily", "deliver", "designed",
    "developed", "enabling", "engineered", "following", "hour", "implemented", "improving", "improved",
    "increasing", "integrated", "leading", "made", "maintain", "million", "month", "ms", "rate", "reducing",
    "resulting", "run", "runs", "saving", "sec",
    "supporting", "usage", "week", "work", "working",
    # Titles and seniority.
    "engineer", "engineering", "developer", "intern", "junior", "senior", "software", "staff", "team",
}
# Words from a skills section that are too broad to mark a bullet as the right fit on their own.
_BROAD_SKILL_WORDS = {
    "algorithm", "automated", "calling", "data", "deep", "design", "driven", "event", "generative", "language",
    "large", "learning", "machine", "model", "object", "oriented", "semantic", "storage", "structure", "system",
    "vector",
}
_ALIASES = {
    "apis": "api", "caching": "cache", "cached": "cache", "databases": "database", "scalability": "scalable",
    "reliability": "reliable", "postgresql": "postgres", "services": "service", "systems": "system",
    "microservices": "microservice", "tests": "test", "testing": "test",
}
_POSTING_START = re.compile(
    r"\b(?:job summary|about the (?:role|job|position)|the role|responsibilities|what you(?:'|’)ll do|"
    r"what you will do|job description)\b",
    re.IGNORECASE,
)
_POSTING_END = re.compile(
    r"\b(?:benefits|perks|equal (?:employment )?opportunity|compensation|pay range|salary range)\b",
    re.IGNORECASE,
)


def _terms(text: str) -> list[str]:
    """Lowercase, lightly normalized content words, keeping tech tokens such as c#, .net, and node.js."""
    terms = []
    for raw in re.findall(r"\.?[a-z0-9][a-z0-9+#.]*", text.casefold()):
        token = raw.rstrip(".")
        if token in _ALIASES:
            token = _ALIASES[token]
        elif len(token) > 4 and token.endswith("s") and not token.endswith("ss"):
            token = _ALIASES.get(token[:-1], token[:-1])
        if token and not token.isdigit() and token not in _STOPWORDS and (len(token) > 1 or token in {"c", "r"}):
            terms.append(token)
    return terms


def _posting_body(description: str) -> str:
    """Drop the company introduction and the benefits/legal tail that most postings share."""
    start = _POSTING_START.search(description)
    body = description[start.start():] if start and start.start() < len(description) * 0.6 else description
    end = _POSTING_END.search(body)
    return body[:end.start()] if end and end.start() > 200 else body


def _resume_skills_text(resume_text: str) -> str:
    """Return the skills section of a LaTeX or plain-text resume as loose text."""
    latex = re.search(r"\\section\{[^}]*skills[^}]*\}(.*?)(?:\\section\{|\\end\{document\})", resume_text,
                      re.IGNORECASE | re.DOTALL)
    if latex:
        return re.sub(r"\\[A-Za-z]+|[{}\\]", " ", latex.group(1))
    plain = re.search(r"^\s*(?:technical )?skills\s*$(.*)", resume_text, re.IGNORECASE | re.MULTILINE | re.DOTALL)
    return plain.group(1) if plain else ""


def rank_accomplishments(master_resume: str, job_title: str, description: str) -> list[dict]:
    """Return up to three resume bullets ranked by overlap with the posting.

    Job-title words count most, then technologies from the resume's skills section that the posting names.
    A project heading's tech stack counts toward its bullets, paid work is preferred over projects, and a
    measurable result breaks near-ties. Bullets without any overlap are dropped.
    """
    if not master_resume.strip():
        return []
    items = [item for item in resume_items_with_context(master_resume) if item["section"] != "other"]
    if not items:
        return []

    posting_counts: dict[str, int] = {}
    for term in _terms(_posting_body(description)):
        posting_counts[term] = posting_counts.get(term, 0) + 1
    weights = {term: 1 + 0.5 * min(count - 1, 2) for term, count in posting_counts.items()}
    skill_terms = set(_terms(_resume_skills_text(master_resume))) - _BROAD_SKILL_WORDS
    for term in skill_terms & weights.keys():
        weights[term] += SKILL_TERM_WEIGHT
    for term in _terms(job_title):
        weights[term] = weights.get(term, 0) + TITLE_TERM_WEIGHT

    item_terms = []
    for item in items:
        # Only a project's tech stack ("Bitly | Python, Flask") describes the work; employer names and job
        # titles would match unrelated posting words.
        stack = item["heading"].split("|", 1)[1] if "|" in item["heading"] else ""
        item_terms.append(set(_terms(f"{item['text']} {stack}")))
    for term in list(weights):
        if sum(term in terms for terms in item_terms) > len(items) * COMMON_TERM_SHARE:
            weights[term] *= 0.5

    ranked = []
    for order, (item, terms) in enumerate(zip(items, item_terms, strict=True)):
        matched = sorted(terms & weights.keys())
        if not matched:
            continue
        score = sum(weights[term] for term in matched)
        if item["section"] == "work":
            score *= WORK_MULTIPLIER
        if re.search(r"\d", item["text"]):
            score += RESULT_BONUS
        ranked.append((-score, order, {
            "text": item["text"],
            "where": item["heading"],
            "kind": item["section"],
            "matched_terms": matched,
        }))
    ranked.sort(key=lambda entry: entry[:2])
    return [entry[2] for entry in ranked[:SHORTLIST_SIZE]]
