"""Outreach ranking, composition, validation, and provider-contract tests."""

import json

import httpx
import pytest

from rolesail.outreach.apollo import ApolloClient, ApolloError
from rolesail.outreach.composition import (
    _closing_question_errors,
    _flowing_email_body,
    _generate_messages,
    _message_errors,
    _outreach_job_link,
    _project_framing_errors,
    _require_safe_reviewed_messages,
    _resolve_organization,
    _subject_references_company,
    _voice_phrases,
    rank_people,
)


def test_message_validation_rejects_generic_spammy_draft():
    errors = _message_errors(
        {"title": "Backend Engineer", "location": "Toronto, Ontario"},
        [{"person_id": "person-1", "first_name": "Morgan"}],
        [{
            "person_id": "person-1",
            "subject": "RE: URGENT OPPORTUNITY!!!",
            "body_text": "Hi there, I hope this email finds you well. I wanted to reach out about a perfect fit.",
            "used_facts": [],
        }],
        "Test User",
    )

    failures = " ".join(errors["person-1"])
    assert "reply or forward" in failures
    assert "prohibited phrase" in failures
    assert "identify the role" in failures


def test_message_validation_requires_company_in_subject():
    job = {"title": "Backend Engineer", "company": "Example, Inc."}
    recipient = [{"person_id": "person-1", "first_name": "Morgan"}]
    message = {
        "person_id": "person-1",
        "subject": "Backend Engineer application",
        "body_text": "Hi Morgan,\n\nA short draft.",
        "used_facts": ["Example builds reliable systems"],
    }

    failures = _message_errors(job, recipient, [message], "Test User")["person-1"]
    assert "subject does not reference the company: Example, Inc." in failures
    assert _subject_references_company("Example backend opportunity", "The Example, Inc.")
    assert not _subject_references_company("Backend opportunity", "The Example, Inc.")


@pytest.mark.parametrize(
    "question",
    [
        "Is my distributed-systems experience relevant to this role?",
        "Does the hiring process weight backend depth more heavily?",
        "Does team matching happen before interviews?",
    ],
)
def test_closing_question_does_not_evaluate_candidacy_or_hiring_logistics(question):
    assert (
        "closing question must explore the work rather than evaluate candidacy or hiring logistics"
        in _closing_question_errors(question)
    )


@pytest.mark.parametrize("question", [
    "Does the team focus more on platform reliability or feature delivery?",
    "What is the team spending most of its time on right now?",
])
def test_closing_question_can_explore_the_work_open_or_closed(question):
    assert _closing_question_errors(question) == []


def test_closing_question_stays_short():
    question = " ".join(["word"] * 25) + " right now?"
    assert "closing question must be no more than 25 words" in _closing_question_errors(question)


def test_message_validation_accepts_concise_note_without_biography_or_metric():
    message = {
        "person_id": "person-1",
        "subject": "Example backend systems",
        "body_text": (
            "Hi Morgan,\n\n"
            "I applied for Example's Backend Engineer role. The focus on reliable Python services caught my "
            "eye. I've built production Python systems where clear failure handling mattered, and the overlap "
            "felt worth asking about.\n\n"
            "Does the team spend more time building new services or improving existing ones?\n\n"
            "Best,\nIshav Sohal"
        ),
        "used_facts": ["The role focuses on reliable systems"],
    }
    job = {"title": "Backend Engineer", "company": "Example", "location": "Toronto, Ontario"}
    recipient = [{"person_id": "person-1", "first_name": "Morgan"}]
    assert _message_errors(job, recipient, [message], "Ishav Sohal") == {}

    open_ended = {
        **message,
        "body_text": message["body_text"].replace(
            "Does the team spend more time building new services or improving existing ones?",
            "No rush on this, but what is the team's biggest engineering challenge right now?",
        ),
    }
    assert _message_errors(job, recipient, [open_ended], "Ishav Sohal") == {}
    unnatural = {
        **message,
        "body_text": message["body_text"].replace(
            "applied for Example's Backend Engineer role",
            "applied for the exact Backend Engineer role at Example",
        ),
    }
    assert "message unnaturally describes the opening as an exact role" in _message_errors(
        job, recipient, [unnatural], "Ishav Sohal"
    )["person-1"]
    weak_transition = {
        **message,
        "body_text": message["body_text"].replace(
            "I applied for Example's Backend Engineer role.",
            "Example builds mobile and web applications, so I applied for the Backend Engineer role.",
        ),
    }
    assert "message uses prohibited phrase: so i applied" in _message_errors(
        job, recipient, [weak_transition], "Ishav Sohal"
    )["person-1"]
    em_dash = {
        **message,
        "body_text": message["body_text"].replace(
            "The focus on reliable Python services caught my eye.",
            "The focus on reliable Python services caught my eye—especially the reliability work.",
        ),
    }
    assert "message uses an em dash" in _message_errors(
        job, recipient, [em_dash], "Ishav Sohal"
    )["person-1"]
    meeting_ask = {
        **message,
        "body_text": message["body_text"].replace(
            "Does the team spend more time building new services or improving existing ones?",
            "Would you be open to a 15-minute chat?",
        ),
    }
    assert "first-touch message asks for a chat, call, or meeting" in _message_errors(
        job, recipient, [meeting_ask], "Ishav Sohal"
    )["person-1"]
    objectifying = {
        **message,
        "body_text": message["body_text"].replace(
            "I applied for Example's Backend Engineer role.",
            "I applied for Example's Backend Engineer role. As a "
            "Senior Technical Solutions Developer, your perspective makes you a "
            "useful person to ask about the advertised work.",
        ),
    }
    objectifying_failures = _message_errors(
        job, recipient, [objectifying], "Ishav Sohal"
    )["person-1"]
    assert "message uses prohibited phrase: useful person" in objectifying_failures
    assert "message uses prohibited phrase: your perspective makes you" in objectifying_failures
    shortened_role = message["body_text"].replace(
        "Example's Backend Engineer role", "Example's backend role"
    )
    assert _message_errors(job, recipient, [{**message, "body_text": shortened_role}], "Ishav Sohal") == {}


def test_message_validation_keeps_a_few_paragraphs_ending_on_the_question():
    intro = "I'm Ishav, an AI Solutions Engineer, and I applied for CoreWeave's Software and AI Engineer position."
    proof = "In my current work, I cut redundant agent tool calls by 45%, and I'd like to keep doing that at scale."
    question = "Is the team mostly building new agent features or hardening existing ones?"
    job = {"title": "Software and AI Engineer", "company": "CoreWeave"}
    recipient = [{"person_id": "person-1", "first_name": "Prashant"}]

    def failures(*paragraphs: str) -> list[str]:
        body = "Hi Prashant,\n\n" + "\n\n".join(paragraphs) + "\n\nThanks,\nIshav Sohal"
        message = {"person_id": "person-1", "subject": "CoreWeave agent reliability", "body_text": body}
        return _message_errors(job, recipient, [message], "Ishav Sohal").get("person-1", [])

    assert failures(intro, proof, question) == []
    assert failures(f"{intro} {proof}", f"Thanks for reading. {question}") == []
    assert "the closing question must be in the final paragraph" in failures(intro, question, proof)
    assert (
        "message must use two or three short paragraphs between the greeting and the sign-off"
        in failures(intro, "A standalone setup line.", proof, question)
    )


@pytest.mark.parametrize(("proof", "failure"), [
    (
        "Handling repeat requests at FGF is relevant to this role's backend work on payment components.",
        "message argues that the experience is relevant; say plainly what you want to work on in this role",
    ),
    (
        "Preventing repeat calls is the kind of reliability work that matters in payment systems.",
        "message argues that the experience is relevant; say plainly what you want to work on in this role",
    ),
    (
        "At FGF I added request deduplication, Redis caching, circuit breakers, and loop detection.",
        "message lists three or more items in a row; name at most two tools or techniques",
    ),
])
def test_message_validation_rejects_evaluator_voice_and_tool_lists(proof, failure):
    job = {"title": "Backend Engineer", "company": "Example"}
    recipient = [{"person_id": "person-1", "first_name": "Morgan"}]
    body = (
        "Hi Morgan,\n\nI'm Ishav, a backend engineer, and I applied for Example's Backend Engineer role. "
        f"{proof}\n\nIs the team mostly building new services right now?\n\nThanks,\nIshav Sohal"
    )
    message = {"person_id": "person-1", "subject": "Example backend reliability", "body_text": body}

    assert failure in _message_errors(job, recipient, [message], "Ishav Sohal")["person-1"]

    for natural_proof in (
        "At FGF I added Redis caching and circuit breakers, and I'd like to keep doing that.",
        "I built REST endpoints for cached datasets, adding cache validation and cutting retrieval latency.",
    ):
        natural = body.replace(proof, natural_proof)
        assert _message_errors(job, recipient, [{**message, "body_text": natural}], "Ishav Sohal") == {}


def test_message_validation_rejects_proof_metrics_missing_from_sources():
    def message(proof: str) -> dict:
        return {
            "person_id": "person-1",
            "subject": "CoreWeave agent reliability",
            "body_text": (
                "Hi Prashant,\n\n"
                "CoreWeave's push to run AI agents across 3 business units drew me to apply for its "
                "Software and AI Engineer position.\n\n"
                "I'm Ishav, a recent Computer Science graduate from the University of Toronto with experience in "
                f"backend systems and AI agents. {proof}\n\n"
                "Does the team lean more toward building new agents or hardening existing ones?\n\n"
                "Thanks,\nIshav Sohal"
            ),
            "used_facts": ["Reduced recurring agent failures by 24%"],
        }

    job = {
        "title": "Software and AI Engineer",
        "company": "CoreWeave",
        "full_description": "Support agents across 3 business units.",
    }
    recipients = [{"person_id": "person-1", "first_name": "Prashant"}]
    evidence = (
        r"\resumeItem{reducing recurring agent failures by \textbf{24\%} across \textbf{300+ evaluation runs}}"
        "\nBuilt distributed URL shortener with \\textbf{1000 req/s}\n" + job["full_description"]
    )

    def failures(proof: str) -> list[str]:
        return _message_errors(
            job, recipients, [message(proof)], "Ishav Sohal", evidence=evidence
        ).get("person-1", [])

    supported = failures(
        "At FGF Brands, I built an agent learning harness that cut recurring failures by 24% across "
        "300+ evaluation runs, and a URL shortener serving 1,000 requests per second."
    )
    assert not any("numbers not stated" in failure for failure in supported)

    unsupported = failures(
        "At FGF Brands, I built an agent learning harness that cut recurring failures by 30% across "
        "300+ evaluation runs."
    )
    assert any("numbers not stated" in failure and failure.endswith(": 30") for failure in unsupported)

    unchecked = _message_errors(
        job, recipients, [message("I cut recurring agent failures by 30% at FGF Brands.")], "Ishav Sohal"
    ).get("person-1", [])
    assert not any("numbers not stated" in failure for failure in unchecked)


def test_review_gate_rejects_unsafe_wording_without_requiring_biography():
    body = (
        "Hi Morgan,\n\nKonrad's developers work across mobile and web applications, "
        "so, I recently applied for the Software Developer role. "
        "I'm Ishav, a recent Computer Science graduate from the University of Toronto "
        "with experience in backend systems.\n\nThanks,\nIshav Sohal"
    )

    with pytest.raises(ValueError, match="prohibited phrase: so i applied"):
        _require_safe_reviewed_messages([("recipient-1", "Software Developer", body)])

    body_without_prohibited_phrase = body.replace(
        "Konrad's developers work across mobile and web applications, so, I recently applied for",
        "Konrad's mission drew me to apply for",
    )
    _require_safe_reviewed_messages([
        ("recipient-1", "Software Developer", body_without_prohibited_phrase)
    ])

    with pytest.raises(ValueError, match="message uses an em dash"):
        _require_safe_reviewed_messages([
            ("recipient-1", "Software Developer — Konrad", body_without_prohibited_phrase)
        ])

    objectifying_body = body_without_prohibited_phrase.replace(
        "Konrad's mission drew me to apply for the Software Developer role.",
        "Konrad's mission drew me to apply for the Software Developer role. "
        "As a Senior Technical Solutions Developer, your perspective makes you a "
        "useful person to ask about the advertised work.",
    )
    with pytest.raises(ValueError, match="prohibited phrase: useful person"):
        _require_safe_reviewed_messages([
            ("recipient-1", "Software Developer", objectifying_body)
        ])


def test_candidate_samples_exempt_their_own_phrases_from_the_generic_list():
    profile = {"outreach": {
        "email_samples": ["Hi Matt,\n\nI just wanted to reach out and say thanks."],
        "writing_samples": ["Distributed systems taught me a lot."],
    }}
    allowed = _voice_phrases(profile)
    body = "Hi Morgan,\n\nI wanted to reach out after applying. Let's leverage this.\n\nThanks,\nIshav"

    assert allowed == frozenset({"i wanted to reach out"})
    with pytest.raises(ValueError, match="prohibited phrase: leverage"):
        _require_safe_reviewed_messages([("recipient-1", "Example", body)], allowed)
    _require_safe_reviewed_messages([("recipient-1", "Example", body.replace(" Let's leverage this.", ""))], allowed)
    with pytest.raises(ValueError, match="prohibited phrase: i wanted to reach out"):
        _require_safe_reviewed_messages([("recipient-1", "Example", body)])


def test_email_body_removes_hard_wraps_but_keeps_paragraphs():
    body = (
        "Hi Morgan,\r\n"
        "\r\n"
        "I applied for the Backend Engineer role and have experience\r\n"
        "building reliable Python services. This should flow naturally.\r\n"
        "\r\n"
        "Best,\r\n"
        "Test User"
    )

    assert _flowing_email_body(body) == (
        "Hi Morgan,\n\n"
        "I applied for the Backend Engineer role and have experience building reliable "
        "Python services. This should flow naturally.\n\n"
        "Best,\nTest User"
    )

    assert _flowing_email_body("Thanks, Ishav Sohal") == "Thanks,\nIshav Sohal"
    assert _flowing_email_body(
        "Hi Morgan,\n\nIs the team hiring?\n\nHere's the posting: https://jobs.example.com/1\nThanks,\nIshav Sohal"
    ) == "Hi Morgan,\n\nIs the team hiring?\n\nHere's the posting: https://jobs.example.com/1\n\nThanks,\nIshav Sohal"




def test_message_validation_allows_only_the_saved_posting_link():
    job = {
        "url": "https://jobs.example.com/backend",
        "title": "Backend Engineer",
        "location": "Toronto, Ontario",
    }
    body = (
        "Hi Morgan,\n\nExample's focus on reliable systems drew me to apply for the Backend Engineer role. "
        "I'm Test, a recent Computer Science graduate from Example University with experience in backend systems. "
        "I've worked on production Python services and kept them maintainable as they grew, balancing careful "
        "changes with steady delivery.\n\n"
        "Does the role lean more toward building new services or improving existing ones?\n\n"
        "Here's the posting, in case it helps: https://jobs.example.com/backend\n\nBest,\nTest User"
    )
    message = {
        "person_id": "person-1",
        "subject": "Backend Engineer application",
        "body_text": body,
        "used_facts": ["The role focuses on reliable systems"],
    }
    recipients = [{"person_id": "person-1", "first_name": "Morgan"}]

    assert _message_errors(job, recipients, [message], "Test User") == {}
    message["body_text"] = body.replace("Here's the posting, in case it helps: ", "")
    assert _message_errors(job, recipients, [message], "Test User")["person-1"] == [
        "introduce the job-posting link on its line with a few words, such as \"Here's the posting:\""
    ]
    message["body_text"] = body.replace("\nHere's the posting, in case it helps: https://jobs.example.com/backend", "")
    assert "message does not include the exact job-posting link" in _message_errors(
        job, recipients, [message], "Test User"
    )["person-1"]
    message["body_text"] = body + "\nhttps://unrelated.example.com/track"
    assert "message contains a URL" in _message_errors(job, recipients, [message], "Test User")["person-1"]


@pytest.mark.parametrize("url", [
    "https://www.linkedin.com/jobs/view/123",
    "https://jobs.example.com/backend?utm_source=email",
    "https://jobs.example.com/backend/apply",
    "http://jobs.example.com/backend",
])
def test_outreach_job_link_omits_unsuitable_urls(url):
    assert _outreach_job_link({"url": url}) is None


EXPERIMENTAL_POSTING = "The team tests early prototypes with users. Engineers build payment APIs for experiments."
EXPERIMENTAL_JOB = {
    "title": "Experimental Projects Engineer",
    "company": "Example",
    "url": "https://jobs.example.com/experimental",
    "full_description": EXPERIMENTAL_POSTING,
}
EXPERIENCE = "Built a tool that turned user feedback into testable rules and cut recurring agent failures by 24%."
EXPERIMENTAL_RESUME = f"AI Engineer at Acme\n{EXPERIENCE}"
EXPERIMENTAL_PROFILE = {
    "personal": {"full_name": "Test User"},
    "outreach": {
        "signature": "Test User",
        "writing_samples": ["Sample one", "Sample two", "Sample three"],
    },
}
TEAM_CONTACT = {
    "person_id": "direct",
    "first_name": "Morgan",
    "title": "Engineering Manager, Experimental Projects",
    "email": "morgan@private.example",
}
ADJACENT_CONTACT = {
    "person_id": "adjacent",
    "first_name": "Sam",
    "title": "Product Manager, Payment APIs",
}
MOTIVATION = "I applied for the Experimental Projects Engineer role at Example because engineers test prototypes with users."
CONNECTED_PROOF = (
    "I want to build on my work at Acme, where I turned user feedback into rules we could test and cut recurring "
    "agent failures by 24%."
)
DIRECT_QUESTION = "Do engineers on your Experimental Projects team usually run the first user tests themselves?"
ADJACENT_QUESTION = "Do payment API developers usually surface integration problems through support tickets or direct interviews?"


def _experimental_draft(recipient, question, proof=CONNECTED_PROOF):
    opening = f"{MOTIVATION} {proof}" if proof else MOTIVATION
    return {
        "person_id": recipient["person_id"],
        "subject": "Experimental Projects at Example",
        "body_text": (
            f"Hi {recipient['first_name']},\n\n{opening}\n\n{question}"
            f"\n\nRole: {EXPERIMENTAL_JOB['url']}\n\nThanks,\nTest User"
        ),
        "role_excerpt": "The team tests early prototypes with users.",
        "candidate_excerpt": EXPERIENCE if proof else None,
        "recipient_excerpt": recipient["title"],
    }


class ScriptedDraftModel:
    def __init__(self, monkeypatch, *responses):
        self.prompts = []
        self.max_tokens = []
        self.responses = iter(responses)
        monkeypatch.setattr("rolesail.llm.get_client", lambda: self)

    def ask(self, prompt, **kwargs):
        self.prompts.append(prompt)
        self.max_tokens.append(kwargs.get("max_tokens"))
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return response if isinstance(response, str) else json.dumps(response)


def _generate_experimental(*recipients):
    return _generate_messages(
        EXPERIMENTAL_JOB,
        list(recipients),
        {},
        EXPERIMENTAL_PROFILE,
        "Make the openings more direct.",
        master_resume=EXPERIMENTAL_RESUME,
    )


def test_generation_reviews_grounded_drafts_with_shared_motivation_and_subject(monkeypatch):
    direct = _experimental_draft(TEAM_CONTACT, DIRECT_QUESTION)
    adjacent = _experimental_draft(ADJACENT_CONTACT, ADJACENT_QUESTION)
    model = ScriptedDraftModel(
        monkeypatch,
        [direct, adjacent],
        [{"person_id": item["person_id"], "issues": [], "experience_connection": CONNECTED_PROOF}
         for item in (direct, adjacent)],
    )

    messages = _generate_experimental(TEAM_CONTACT, ADJACENT_CONTACT)

    assert [draft["body_text"] for draft in messages] == [direct["body_text"], adjacent["body_text"]]
    assert [draft["validation_errors"] for draft in messages] == [[], []]
    assert messages[0]["used_facts"] == [direct[key] for key in ("role_excerpt", "candidate_excerpt", "recipient_excerpt")]
    writer, reviewer = model.prompts
    # Reasoning models spend hidden tokens first; a tight cap returned an empty reply.
    assert model.max_tokens == [16000, 12000]
    assert "80-100 substantive words with a maximum of 110" in writer
    assert "rather than pasting an identical paragraph" in writer
    assert "REQUIRED: Connect one relevant thing the candidate has built" in writer
    assert "does not count as the connection" in writer
    assert "prefer paid work experience over class or personal projects" in writer
    assert "Never paste the URL without that lead-in" in writer
    assert "tie it to the specific responsibility, requirement, or problem in the draft's role_excerpt" in reviewer
    assert "Never give the company's mission or the posting's marketing copy" in writer
    assert "EMAIL SAMPLES:" not in writer
    assert 'ADDITIONAL REDRAFT FEEDBACK: "Make the openings more direct."' in writer
    assert "Sample one" in writer
    assert "Sample one" not in reviewer
    assert TEAM_CONTACT["email"] not in writer + reviewer
    assert json.dumps(direct["body_text"]) in reviewer
    assert json.dumps(adjacent["body_text"]) in reviewer
    assert ADJACENT_CONTACT["title"] in reviewer


def test_batch_reviewer_rewrites_and_rechecks_disconnected_proof_and_a_generic_question(monkeypatch):
    direct = _experimental_draft(TEAM_CONTACT, DIRECT_QUESTION)
    adjacent = _experimental_draft(ADJACENT_CONTACT, ADJACENT_QUESTION)
    adjacent["subject"] = "Example payment API experiments"
    loose_proof = _experimental_draft(TEAM_CONTACT, DIRECT_QUESTION, "At Acme, I cut recurring agent failures by 24%.")
    generic_question = _experimental_draft(ADJACENT_CONTACT, "Does the team focus more on performance or reliability?")
    model = ScriptedDraftModel(
        monkeypatch,
        [loose_proof, generic_question],
        [
            {
                "person_id": "direct",
                "issues": ["Connect the Acme work to using feedback to test changes."],
                "revised_draft": direct,
            },
            {
                "person_id": "adjacent",
                "issues": ["Ask about an issue the payment API product manager would know."],
                "experience_connection": CONNECTED_PROOF,
                "revised_draft": adjacent,
            },
        ],
        [{"person_id": item["person_id"], "issues": [], "experience_connection": CONNECTED_PROOF}
         for item in (direct, adjacent)],
    )

    messages = _generate_experimental(TEAM_CONTACT, ADJACENT_CONTACT)

    assert [(draft["subject"], draft["body_text"], draft["validation_errors"]) for draft in messages] == [
        (direct["subject"], direct["body_text"], []),
        (adjacent["subject"], adjacent["body_text"], []),
    ]
    _, review, recheck = model.prompts
    assert "the full corrected" in review
    assert json.dumps(loose_proof["body_text"]) in review
    assert json.dumps(generic_question["body_text"]) in review
    assert json.dumps(direct["body_text"]) in recheck
    assert json.dumps(adjacent["body_text"]) in recheck


def test_a_reviewer_rewrite_that_fails_local_checks_uses_the_writer_fallback(monkeypatch):
    original = _experimental_draft(TEAM_CONTACT, "Does the team focus more on performance or reliability?")
    corrected = _experimental_draft(TEAM_CONTACT, DIRECT_QUESTION)
    invalid_revision = {**corrected, "body_text": corrected["body_text"].replace(EXPERIMENTAL_JOB["url"], "")}
    model = ScriptedDraftModel(
        monkeypatch,
        [original],
        [{
            "person_id": "direct",
            "issues": ["Ask an unanswered question about testing early prototypes."],
            "experience_connection": CONNECTED_PROOF,
            "revised_draft": invalid_revision,
        }],
        [corrected],
        [{"person_id": "direct", "issues": [], "experience_connection": CONNECTED_PROOF}],
    )

    draft, = _generate_experimental(TEAM_CONTACT)

    assert "Rewrite the whole email to fix the listed problems" in model.prompts[2]
    assert "Aim for 80-100 substantive words within the 110-word cap" in model.prompts[2]
    assert json.dumps(corrected["body_text"]) in model.prompts[3]
    assert draft["body_text"] == corrected["body_text"]
    assert draft["validation_errors"] == []


def test_reviewer_and_fallback_rewrites_share_the_three_attempt_limit(monkeypatch):
    original = _experimental_draft(TEAM_CONTACT, "Does the team focus more on performance or reliability?")
    first = {**original, "body_text": original["body_text"].replace(f"\n\nRole: {EXPERIMENTAL_JOB['url']}", "")}
    second = _experimental_draft(TEAM_CONTACT, "Do engineers usually make tools for internal teams?")
    third = {**first, "subject": "Example prototype testing"}
    model = ScriptedDraftModel(
        monkeypatch,
        [original],
        [{
            "person_id": "direct",
            "issues": ["Make the question specific to the team."],
            "experience_connection": CONNECTED_PROOF,
            "revised_draft": first,
        }],
        [second],
        [{
            "person_id": "direct",
            "issues": ["Tie the question to the team's prototyping process."],
            "experience_connection": CONNECTED_PROOF,
            "revised_draft": third,
        }],
    )

    draft, = _generate_experimental(TEAM_CONTACT)

    assert "message does not include the exact job-posting link" in model.prompts[2]
    assert len(model.prompts) == 4
    assert draft["subject"] == third["subject"]
    assert draft["validation_errors"] == ["message does not include the exact job-posting link"]


def test_excerpt_mismatch_and_missing_connection_are_repaired_together(monkeypatch):
    job = {
        **EXPERIMENTAL_JOB,
        "title": "Software Engineering - New Grad",
        "full_description": "Build AI tools for developers. Evaluate and test agents in the engineering pipeline.",
    }
    resume = (
        r"\resumeItem{Built a \textbf{human-approved agent learning harness}, converting execution failures "
        r"into validated rules and reducing recurring failures by \textbf{24\%}}"
    )
    initial_opening = (
        "I applied for the Software Engineering - New Grad role at Example because the team builds AI tools "
        "for developers. I built a human-approved agent learning harness that cut recurring failures by 24%."
    )
    connected = (
        "I got to do that at Acme, where I built a tool that turned agent failures into rules we could test and "
        "cut recurring failures by 24%."
    )
    initial = _experimental_draft(TEAM_CONTACT, "Do engineers run agent evaluations before updating their tools?")
    initial["body_text"] = initial["body_text"].replace(f"{MOTIVATION} {CONNECTED_PROOF}", initial_opening)
    initial["role_excerpt"] = "Build AI tools for developers."
    initial["candidate_excerpt"] = "Built an agent harness that cut failures by 24%."
    repaired = {
        **initial,
        "body_text": initial["body_text"].replace(
            initial_opening,
            "I applied for the Software Engineering - New Grad role at Example because I want to keep testing "
            f"and improving AI agents. {connected}",
        ),
        "role_excerpt": "Evaluate and test agents in the engineering pipeline.",
        "candidate_excerpt": (
            "Built a human-approved agent learning harness, converting execution failures into validated rules "
            "and reducing recurring failures by 24%"
        ),
    }
    model = ScriptedDraftModel(
        monkeypatch,
        [initial],
        [{"person_id": "direct", "issues": [], "experience_connection": None}],
        [repaired],
        [{"person_id": "direct", "issues": [], "experience_connection": connected}],
    )

    draft, = _generate_messages(job, [TEAM_CONTACT], {}, EXPERIMENTAL_PROFILE, master_resume=resume)

    assert json.dumps(initial["body_text"]) in model.prompts[1]
    assert "Supply a candidate excerpt" in model.prompts[2]
    assert "Explain how the accomplishment connects" in model.prompts[2]
    assert draft["body_text"] == repaired["body_text"]
    assert repaired["candidate_excerpt"] in draft["used_facts"]
    assert draft["validation_errors"] == []


def test_review_cannot_clear_an_accomplishment_without_a_connection_in_the_opening(monkeypatch):
    loose_proof = _experimental_draft(TEAM_CONTACT, DIRECT_QUESTION, "At Acme, I cut recurring agent failures by 24%.")
    verdict = [{"person_id": "direct", "issues": [], "experience_connection": DIRECT_QUESTION}]
    ScriptedDraftModel(monkeypatch, [loose_proof], *([verdict, [loose_proof]] * 3), verdict)

    draft, = _generate_experimental(TEAM_CONTACT)

    assert draft["body_text"] == loose_proof["body_text"]
    assert draft["validation_errors"] == [
        "Explain how the accomplishment connects to the specific work that made you apply."
    ]


def test_generation_repairs_a_note_that_omits_available_experience(monkeypatch):
    short = _experimental_draft(TEAM_CONTACT, DIRECT_QUESTION, proof="")
    with_proof = _experimental_draft(TEAM_CONTACT, DIRECT_QUESTION)
    model = ScriptedDraftModel(
        monkeypatch,
        [short],
        [{"person_id": "direct", "issues": []}],
        [with_proof],
        [{"person_id": "direct", "issues": [], "experience_connection": CONNECTED_PROOF}],
    )

    draft, = _generate_experimental(TEAM_CONTACT)

    assert "Include one relevant accomplishment from the master resume" in model.prompts[2]
    assert draft["body_text"] == with_proof["body_text"]
    assert EXPERIENCE in draft["used_facts"]
    assert draft["validation_errors"] == []


def test_generation_requires_the_accomplishment_result_when_the_excerpt_has_one(monkeypatch):
    no_result = _experimental_draft(
        TEAM_CONTACT, DIRECT_QUESTION, "I want to build on my work at Acme, where I turned user feedback into rules."
    )
    with_result = _experimental_draft(TEAM_CONTACT, DIRECT_QUESTION)
    model = ScriptedDraftModel(
        monkeypatch,
        [no_result],
        [{"person_id": "direct", "issues": [], "experience_connection": "where I turned user feedback into rules"}],
        [with_result],
        [{"person_id": "direct", "issues": [], "experience_connection": CONNECTED_PROOF}],
    )

    draft, = _generate_experimental(TEAM_CONTACT)

    assert "Include the accomplishment's result" in model.prompts[2]
    assert draft["body_text"] == with_result["body_text"]
    assert draft["validation_errors"] == []


def test_writer_may_explain_the_contact_only_when_the_title_names_the_work(monkeypatch):
    direct = _experimental_draft(TEAM_CONTACT, DIRECT_QUESTION)
    adjacent = _experimental_draft(ADJACENT_CONTACT, ADJACENT_QUESTION)
    model = ScriptedDraftModel(
        monkeypatch,
        [direct, adjacent],
        [{"person_id": item["person_id"], "issues": [], "experience_connection": CONNECTED_PROOF}
         for item in (direct, adjacent)],
    )
    team_contact = {**TEAM_CONTACT, "relevance_reason": "Job team named in title (experimental projects)"}
    adjacent_contact = {**ADJACENT_CONTACT, "relevance_reason": "Job responsibilities overlap with title (payment)"}

    _generate_experimental(team_contact, adjacent_contact)

    writer, reviewer = model.prompts
    recipients = json.loads(writer.split("RECIPIENTS: ", 1)[1].split("\n", 1)[0])
    assert [item["title_names_the_work"] for item in recipients] == [True, False]
    assert "When it is false, never explain why you contacted them" in writer
    assert '"title_names_the_work": false' in reviewer


@pytest.mark.parametrize(("body", "fails"), [
    ("At CarbonTrack, I built REST APIs that kept client data consistent.", True),
    ("With CarbonTrack I built REST APIs that kept client data consistent.", True),
    ("On my CarbonTrack project, I built REST APIs that kept client data consistent.", False),
    ("On CarbonTrack, I built REST APIs that kept client data consistent.", False),
    ("I used CarbonTrack's data models to keep client APIs consistent.", False),
])
def test_project_framing_rejects_employer_wording(body, fails):
    from rolesail.outreach.composition import _project_framing_errors

    errors = _project_framing_errors(
        f"Hi Morgan,\n\n{body}\n\nDoes the team ship weekly?\n\nThanks,\nIshav",
        "CarbonTrack | Python, Flask",
        None,
    )
    assert bool(errors) is fails
    if fails:
        assert "not as an employer" in errors[0]


def test_generation_repairs_employer_framing_of_a_project(monkeypatch):
    project = "Built payment APIs for early prototypes with Flask"
    resume = f"Projects\nCarbonTrack | Python, Flask\n• {project}\n"
    shortlist = [{
        "text": project, "where": "CarbonTrack | Python, Flask", "kind": "project",
        "matched_terms": ["payment", "flask", "python"],
    }]
    monkeypatch.setattr("rolesail.outreach.composition.rank_accomplishments", lambda *_args, **_kwargs: shortlist)
    bad = {
        **_experimental_draft(TEAM_CONTACT, DIRECT_QUESTION, "At CarbonTrack, I built payment APIs for early prototypes."),
        "candidate_excerpt": project,
    }
    good = {
        **_experimental_draft(
            TEAM_CONTACT, DIRECT_QUESTION,
            "On my CarbonTrack project, I built payment APIs for early prototypes with Flask.",
        ),
        "candidate_excerpt": project,
    }
    model = ScriptedDraftModel(
        monkeypatch,
        [bad],
        [{"person_id": "direct", "issues": [], "experience_connection": "At CarbonTrack, I built payment APIs"}],
        [good],
        [{"person_id": "direct", "issues": [], "experience_connection": "On my CarbonTrack project"}],
    )

    draft, = _generate_messages(EXPERIMENTAL_JOB, [TEAM_CONTACT], {}, EXPERIMENTAL_PROFILE, master_resume=resume)

    assert "not as an employer" in model.prompts[2]
    assert draft["body_text"] == good["body_text"]
    assert draft["validation_errors"] == []


def test_generation_features_a_shortlisted_accomplishment(monkeypatch):
    offsite = "Organized a team offsite for 30 people"
    resume = f"Experience\nAI Engineer\nAcme\n• {EXPERIENCE}\n• {offsite}\n"
    off_list = {**_experimental_draft(TEAM_CONTACT, DIRECT_QUESTION), "candidate_excerpt": offsite}
    shortlisted = _experimental_draft(TEAM_CONTACT, DIRECT_QUESTION)
    model = ScriptedDraftModel(
        monkeypatch,
        [off_list],
        [{"person_id": "direct", "issues": [], "experience_connection": CONNECTED_PROOF}],
        [shortlisted],
        [{"person_id": "direct", "issues": [], "experience_connection": CONNECTED_PROOF}],
    )

    draft, = _generate_messages(EXPERIMENTAL_JOB, [TEAM_CONTACT], {}, EXPERIMENTAL_PROFILE, master_resume=resume)

    writer = model.prompts[0]
    shortlist = json.loads(writer.split("SHORTLISTED ACCOMPLISHMENTS: ", 1)[1].split("\n", 1)[0])
    assert [item["text"] for item in shortlist] == [EXPERIENCE]
    assert shortlist[0]["kind"] == "work"
    assert "Feature one of SHORTLISTED ACCOMPLISHMENTS" in writer
    assert "Feature one of the shortlisted accomplishments" in model.prompts[2]
    assert draft["body_text"] == shortlisted["body_text"]
    assert draft["validation_errors"] == []


@pytest.mark.parametrize(("sentence", "flagged"), [
    ("At CarbonTrack, I built REST endpoints in Flask.", True),
    ("While working at the CarbonTrack team, I built REST endpoints.", True),
    ("On my CarbonTrack project, I built REST endpoints in Flask.", False),
    ("For CarbonTrack, a hackathon project, I built REST endpoints.", False),
])
def test_project_lines_are_not_framed_as_an_employer(sentence, flagged):
    body = f"Hi Morgan,\n\nI applied for the Backend role. {sentence}\n\nIs the team hiring?\n\nThanks,\nTest User"

    errors = _project_framing_errors(body, "CarbonTrack (Hackathon) | Python, Flask", None)

    assert errors == ([
        'Describe CarbonTrack as a project ("On my CarbonTrack project, ..."), not as an employer ("At CarbonTrack").'
    ] if flagged else [])


def test_generation_repairs_a_project_described_as_an_employer(monkeypatch):
    project = "Built a tool that tests early prototypes with users"
    resume = f"Projects\nPrototyper | Python, Flask\n• {project}\n"
    employer_framing = {
        **_experimental_draft(TEAM_CONTACT, DIRECT_QUESTION, f"At Prototyper, I {project[0].lower()}{project[1:]}."),
        "candidate_excerpt": project,
    }
    project_framing = {
        **_experimental_draft(
            TEAM_CONTACT, DIRECT_QUESTION, f"On my Prototyper project, I {project[0].lower()}{project[1:]}."
        ),
        "candidate_excerpt": project,
    }
    verdict = [{"person_id": "direct", "issues": [], "experience_connection": "I built a tool that tests"}]
    model = ScriptedDraftModel(monkeypatch, [employer_framing], verdict, [project_framing], verdict)

    draft, = _generate_messages(EXPERIMENTAL_JOB, [TEAM_CONTACT], {}, EXPERIMENTAL_PROFILE, master_resume=resume)

    assert 'never "At [project]"' in model.prompts[0]
    assert "Describe Prototyper as a project" in model.prompts[2]
    assert draft["body_text"] == project_framing["body_text"]
    assert draft["validation_errors"] == []


def test_generation_accepts_a_note_without_experience_when_no_resume_is_available(monkeypatch):
    short = _experimental_draft(TEAM_CONTACT, DIRECT_QUESTION, proof="")
    model = ScriptedDraftModel(monkeypatch, [short], [{"person_id": "direct", "issues": []}])

    draft, = _generate_messages(EXPERIMENTAL_JOB, [TEAM_CONTACT], {}, EXPERIMENTAL_PROFILE)

    assert "No candidate experience was supplied" in model.prompts[0]
    assert draft["body_text"] == short["body_text"]
    assert draft["validation_errors"] == []
    assert draft["used_facts"] == [short["role_excerpt"], short["recipient_excerpt"]]


def test_email_samples_guide_the_writer_when_supplied(monkeypatch):
    direct = _experimental_draft(TEAM_CONTACT, DIRECT_QUESTION)
    model = ScriptedDraftModel(
        monkeypatch,
        [direct],
        [{"person_id": "direct", "issues": [], "experience_connection": CONNECTED_PROOF}],
    )
    profile = {
        **EXPERIMENTAL_PROFILE,
        "outreach": {**EXPERIMENTAL_PROFILE["outreach"], "email_samples": ["Hey Sam, quick note from me.", " "]},
    }

    _generate_messages(EXPERIMENTAL_JOB, [TEAM_CONTACT], {}, profile, master_resume=EXPERIMENTAL_RESUME)
    voiced = {**profile, "outreach": {**profile["outreach"], "email_samples": ["I just wanted to reach out."]}}
    voiced_model = ScriptedDraftModel(
        monkeypatch,
        [direct],
        [{"person_id": "direct", "issues": [], "experience_connection": CONNECTED_PROOF}],
    )
    _generate_messages(EXPERIMENTAL_JOB, [TEAM_CONTACT], {}, voiced, master_resume=EXPERIMENTAL_RESUME)
    assert '"i wanted to reach out"' not in voiced_model.prompts[0].split("Never use these phrases:", 1)[1]

    writer, reviewer = model.prompts
    assert 'EMAIL SAMPLES: ["Hey Sam, quick note from me."]' in writer
    assert '"i wanted to reach out"' in writer
    assert "quick note from me" not in reviewer


def test_generation_requires_supported_excerpts_and_caps_substantive_words(monkeypatch):
    direct = _experimental_draft(TEAM_CONTACT, DIRECT_QUESTION)
    unsupported = {
        **direct,
        "role_excerpt": "Invented company initiative",
        "candidate_excerpt": "Single-handedly built the entire platform",
        "recipient_excerpt": "Director of Backend Engineering",
    }
    verdict = [{"person_id": "direct", "issues": [], "experience_connection": CONNECTED_PROOF}]
    model = ScriptedDraftModel(monkeypatch, [unsupported], *([verdict, [unsupported]] * 3), verdict)
    draft, = _generate_experimental(TEAM_CONTACT)

    assert len(model.prompts) == 8
    assert "Repair only the recipients" in model.prompts[2]
    assert len(draft["validation_errors"]) == 3
    assert draft["used_facts"] == []

    long_draft = {**direct, "body_text": direct["body_text"].replace(MOTIVATION, f"{MOTIVATION} " * 6)}
    assert any(
        "maximum is 110" in issue
        for issue in _message_errors(EXPERIMENTAL_JOB, [TEAM_CONTACT], [long_draft], "Test User")["direct"]
    )


@pytest.mark.parametrize("response", [[], "invalid JSON", RuntimeError("provider unavailable")])
def test_unavailable_review_keeps_the_draft_for_manual_check(monkeypatch, response):
    direct = _experimental_draft(TEAM_CONTACT, DIRECT_QUESTION)
    model = ScriptedDraftModel(monkeypatch, [direct], *([response] * 4))

    draft, = _generate_experimental(TEAM_CONTACT)

    assert len(model.prompts) == 5
    assert all("DRAFTS TO REVIEW:" in prompt for prompt in model.prompts[1:])
    assert draft["body_text"] == direct["body_text"]
    assert "Automatic draft review was unavailable" in draft["validation_errors"][0]


@pytest.mark.parametrize("passes_final_check", [True, False])
def test_three_redrafts_keep_the_latest_text_and_leave_passed_recipients_alone(monkeypatch, passes_final_check):
    direct = _experimental_draft(TEAM_CONTACT, DIRECT_QUESTION)
    adjacent = _experimental_draft(ADJACENT_CONTACT, "Does your Experimental Projects team test prototypes with users?")
    redrafts = [
        _experimental_draft(ADJACENT_CONTACT, question)
        for question in (
            "Do payment teams build prototypes with users?",
            "Do payment API teams hear from developers during experiments?",
            ADJACENT_QUESTION,
        )
    ]
    issue = "The question needs a clearer connection to the recipient's work."
    failed_reviews = [
        {
            "person_id": "adjacent",
            "issues": [issue],
            "experience_connection": CONNECTED_PROOF,
            "revised_draft": draft,
        }
        for draft in redrafts
    ]
    model = ScriptedDraftModel(
        monkeypatch,
        [direct, adjacent],
        [{"person_id": "direct", "issues": [], "experience_connection": CONNECTED_PROOF},
         failed_reviews[0]],
        [failed_reviews[1]],
        [failed_reviews[2]],
        [{
            "person_id": "adjacent",
            "issues": [] if passes_final_check else [issue],
            "experience_connection": CONNECTED_PROOF,
            "revised_draft": {**adjacent, "body_text": "A fourth rewrite must not be accepted."},
        }],
    )

    good, flagged = _generate_experimental(TEAM_CONTACT, ADJACENT_CONTACT)

    assert good["body_text"] == direct["body_text"]
    assert good["validation_errors"] == []
    assert flagged["body_text"] == redrafts[-1]["body_text"]
    assert flagged["validation_errors"] == ([] if passes_final_check else [issue])
    assert len(model.prompts) == 5
    assert "This is the final check" in model.prompts[-1]
    for prompt, draft in zip(model.prompts[2:], redrafts, strict=True):
        to_review, comparison = prompt.split("COMPARISON DRAFTS:", 1)
        assert json.dumps(draft["body_text"]) in to_review
        assert '"person_id": "direct"' not in to_review
        assert json.dumps(direct["body_text"]) in comparison


def test_invalid_repair_response_preserves_original_draft_and_issue(monkeypatch):
    original = _experimental_draft(TEAM_CONTACT, "Does the team focus more on performance or reliability?")
    issue = "Tie the question to prototype testing and the recipient's Experimental Projects team."
    model = ScriptedDraftModel(
        monkeypatch,
        [original],
        [{"person_id": "direct", "issues": [issue], "experience_connection": CONNECTED_PROOF}],
        "invalid JSON",
        "invalid JSON",
        "invalid JSON",
    )

    draft, = _generate_experimental(TEAM_CONTACT)

    assert draft["body_text"] == original["body_text"]
    assert draft["validation_errors"] == [issue, "Automatic repair returned no usable draft."]
    assert len(model.prompts) == 5


def test_rank_people_prefers_same_job_location_for_equivalent_matches():
    people = [
        {
            "id": "remote-manager",
            "name": "Very Relevant Remote Manager",
            "title": "Backend Platform Engineering Manager",
            "city": "Vancouver",
            "state": "British Columbia",
            "country": "Canada",
        },
        {
            "id": "local-manager",
            "name": "Local Manager",
            "title": "Backend Platform Engineering Manager",
            "city": "Toronto",
            "state": "Ontario",
            "country": "Canada",
        },
    ]

    ranked = rank_people(
        people,
        "Backend Engineer",
        "Build a Python backend platform",
        "Toronto, Ontario, Canada",
    )

    assert ranked[0]["person_id"] == "local-manager"
    assert "Same city" in ranked[0]["relevance_reason"]


def test_rank_people_prioritizes_team_and_function_over_location_and_kind():
    people = [
        {"id": "local-leader", "title": "Global Sales Director", "city": "Toronto"},
        {"id": "local-platform", "title": "Backend Platform Engineering Manager", "city": "Toronto"},
        {"id": "direct", "title": "Software Engineer, Experimental Projects", "city": "Vancouver"},
        {"id": "remote-backend", "title": "Senior Backend Engineer", "city": "Vancouver"},
        {"id": "recruiting", "title": "Technical Recruiter", "city": "Toronto"},
    ]

    ranked = rank_people(
        people,
        "Software Engineer, Experimental Projects",
        "About the company: Sales increased last year. Responsibilities: Prototype backend services.",
        "Toronto, Ontario, Canada",
    )

    assert [person["person_id"] for person in ranked] == ["direct", "local-platform", "remote-backend"]
    assert "Job team named in title" in ranked[0]["relevance_reason"]


def test_plain_job_board_headings_and_generic_titles_do_not_count_as_overlap():
    people = [
        {"id": "talent", "title": "Global TA Operations Enablement Leader | Driving Innovation, Efficiency"},
        {"id": "procurement", "title": "Leader, Direct Procurement"},
        {"id": "marketing", "title": "Technology Marketing Leader"},
        {"id": "supply-chain", "title": "Senior NPI Supply Chain Leader"},
        {"id": "tools", "title": "Technical Manager, Software Engineering Tools"},
    ]
    description = (
        "We are a global technology leader guided by innovation and efficiency.\n"
        "How you will make an impact:\n"
        "Build AI-enabled engineering tools and evaluate agent performance.\n"
        "The must haves:\n"
        "Exposure to company processes including procurement."
    )

    ranked = rank_people(people, "Software Engineering - New Grad", description)

    assert [person["person_id"] for person in ranked] == ["tools"]
    assert "tools" in ranked[0]["relevance_reason"]


def test_engineering_role_skips_non_technical_titles_that_share_posting_words():
    people = [
        {"id": "marketing", "title": "Marketing Manager- Product Lifecycle", "city": "Austin"},
        {"id": "design", "title": "Experience Design Lead", "city": "Austin"},
        {"id": "program", "title": "Design Program Manager", "city": "Austin"},
        {"id": "fraud", "title": "Senior Director, Fraud Risk Oversight", "city": "Austin"},
        {"id": "bd", "title": "Head of US Business Development", "city": "Austin"},
        {"id": "backend", "title": "Senior Backend Engineer", "city": "San Jose"},
        {"id": "payments", "title": "Software Engineering Manager, Payments", "city": "San Jose"},
    ]
    description = (
        "Responsibilities: Design and build Python services across the software development lifecycle for "
        "payment experiences, with oversight of fraud checks and customer quality."
    )

    ranked = rank_people(people, "Software Engineer, Backend Python", description, "Austin, Texas")

    assert [person["person_id"] for person in ranked] == ["backend", "payments"]


def test_non_engineering_role_still_matches_function_titles_from_the_posting():
    people = [{"id": "design", "title": "Experience Design Lead"}]

    ranked = rank_people(people, "Product Designer", "Responsibilities: Lead design reviews for payments.")

    assert [person["person_id"] for person in ranked] == ["design"]


def test_rank_people_does_not_bias_location_for_remote_only_job():
    people = [
        {
            "id": "best-title",
            "name": "Best Title",
            "title": "Backend Platform Engineering Manager",
            "city": "Vancouver",
        },
        {
            "id": "other-title",
            "name": "Other Title",
            "title": "Engineering Manager",
            "city": "Toronto",
        },
    ]

    ranked = rank_people(people, "Backend Engineer", "Python backend platform", "Remote")

    assert ranked[0]["person_id"] == "best-title"


def test_apollo_people_search_accepts_location_filters():
    captured = {}

    def handler(request):
        captured.update(json.loads(request.content))
        return httpx.Response(200, json={"people": []})

    client = ApolloClient(
        "secret",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        max_retries=1,
    )
    client.search_people(
        organization_id="org-1",
        domain="example.com",
        locations=["Toronto, Ontario, Canada"],
    )

    assert captured["person_locations"] == ["Toronto, Ontario, Canada"]


def test_organization_resolution_uses_exact_workday_tenant_fallback():
    class OrganizationsApollo:
        def __init__(self):
            self.queries = []

        def search_organizations(self, name):
            self.queries.append(name)
            if name.lower() == "td":
                return [{"id": "td", "name": "TD", "primary_domain": "td.com"}]
            return [{"id": "wrong", "name": "TD Canada Trust Bank", "primary_domain": None}]

    apollo = OrganizationsApollo()
    organization, domain = _resolve_organization(
        {
            "company": "TD Bank",
            "url": "https://td.wd3.myworkdayjobs.com/TD_Bank_Careers/job/role",
        },
        apollo,
    )

    assert apollo.queries == ["TD Bank", "td"]
    assert organization["id"] == "td"
    assert domain == "td.com"


def test_apollo_client_redacts_key_and_labels_auth_error():
    def handler(request):
        assert request.headers["x-api-key"] == "secret"
        return httpx.Response(401, json={"error": "bad key"})

    client = ApolloClient(
        "secret",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        max_retries=1,
    )
    with pytest.raises(ApolloError, match="authentication failed") as exc:
        client.health()
    assert "secret" not in str(exc.value)


def test_apollo_email_draft_uses_current_flat_payload():
    captured = {}

    def handler(request):
        captured.update(json.loads(request.content))
        return httpx.Response(200, json={"emailer_message": {"id": "message-1"}})

    client = ApolloClient(
        "secret",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        max_retries=1,
    )
    draft = client.create_email_draft(
        contact_id="contact-1",
        subject="Hello",
        body_html="<p>Hello</p>",
        email_account_id="mailbox-1",
    )
    assert draft["id"] == "message-1"
    assert captured == {
        "contact_id": "contact-1",
        "subject": "Hello",
        "body_html": "<p>Hello</p>",
    }
