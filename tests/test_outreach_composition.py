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
    _require_safe_reviewed_messages,
    _resolve_organization,
    _subject_references_company,
    _voice_phrases,
    person_title_queries,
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
    assert "closing question must ask who to contact about this role" in _closing_question_errors(question)


def test_closing_question_asks_who_to_contact():
    assert _closing_question_errors("Would you happen to know who I should talk with about this role?") == []
    assert (
        "closing question must ask who to contact about this role"
        in _closing_question_errors("Does the team focus more on platform reliability or feature delivery?")
    )


def test_closing_question_stays_short():
    question = " ".join(["word"] * 25) + " right now?"
    assert "closing question must be no more than 25 words" in _closing_question_errors(question)


def test_message_validation_accepts_concise_note_without_biography_or_metric():
    message = {
        "person_id": "person-1",
        "subject": "Example backend systems",
        "body_text": (
            "Hi Morgan,\n\n"
            "I'm Ishav, an AI Solutions Engineer, and I applied for Example's Backend Engineer role.\n\n"
            "I've been looking into Example and how the team builds reliable Python services, and I'm genuinely interested in this role and the company.\n\n"
            "Would you happen to know who I should talk with about this role?\n\n"
            "Best,\nIshav Sohal"
        ),
        "used_facts": ["The role focuses on reliable systems"],
    }
    job = {"title": "Backend Engineer", "company": "Example", "location": "Toronto, Ontario"}
    recipient = [{"person_id": "person-1", "first_name": "Morgan"}]
    assert _message_errors(job, recipient, [message], "Ishav Sohal") == {}

    other_question = {
        **message,
        "body_text": message["body_text"].replace(
            "Would you happen to know who I should talk with about this role?",
            "No rush on this, but what is the team's biggest engineering challenge right now?",
        ),
    }
    assert "who to contact" in " ".join(
        _message_errors(job, recipient, [other_question], "Ishav Sohal")["person-1"]
    )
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
            "and I applied for Example's Backend Engineer role.",
            "and Example builds mobile and web applications, so I applied for the Backend Engineer role.",
        ),
    }
    assert "message uses prohibited phrase: so i applied" in _message_errors(
        job, recipient, [weak_transition], "Ishav Sohal"
    )["person-1"]
    em_dash = {
        **message,
        "body_text": message["body_text"].replace(
            "I've been looking into Example and how the team builds reliable Python services, and I'm genuinely interested in this role and the company.",
            "I'm interested because the team builds reliable Python services—especially failure handling.",
        ),
    }
    assert "message uses an em dash" in _message_errors(
        job, recipient, [em_dash], "Ishav Sohal"
    )["person-1"]
    meeting_ask = {
        **message,
        "body_text": message["body_text"].replace(
            "Would you happen to know who I should talk with about this role?",
            "Would you be open to a 15-minute chat?",
        ),
    }
    assert "first-touch message asks for a chat, call, or meeting" in _message_errors(
        job, recipient, [meeting_ask], "Ishav Sohal"
    )["person-1"]
    objectifying = {
        **message,
        "body_text": message["body_text"].replace(
            "and I applied for Example's Backend Engineer role.",
            "and I applied for Example's Backend Engineer role. As a "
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


def test_message_validation_keeps_intro_interest_and_contact_question_separate():
    intro = "I'm Ishav, an AI Solutions Engineer, and I applied for CoreWeave's Software and AI Engineer position."
    interest = (
        "I've been looking into CoreWeave and how the team runs AI agents across the platform, "
        "and I'm genuinely interested in this role and the company."
    )
    question = "Would you happen to know who I should talk with about this role?"
    job = {"title": "Software and AI Engineer", "company": "CoreWeave"}
    recipient = [{"person_id": "person-1", "first_name": "Prashant"}]

    def failures(*paragraphs: str) -> list[str]:
        body = "Hi Prashant,\n\n" + "\n\n".join(paragraphs) + "\n\nThanks,\nIshav Sohal"
        message = {"person_id": "person-1", "subject": "CoreWeave agent reliability", "body_text": body}
        return _message_errors(job, recipient, [message], "Ishav Sohal").get("person-1", [])

    assert failures(intro, interest, question) == []
    merged = failures(f"{intro} {interest}", "Thanks for reading.")
    assert "message must use three short paragraphs: introduction, why you are interested, then who to contact" in merged
    leaked = failures(
        f"{intro} I built a harness that cut agent failures.",
        interest,
        question,
    )
    assert any("keep the introduction to who you are and that you applied" in item for item in leaked)
    experienced = failures(
        intro,
        "I'm interested because I built a harness that cut agent failures.",
        question,
    )
    assert "the interest sentence must not describe your experience" in experienced
    assert "the second paragraph must be one sentence about why you are interested in the role" in failures(
        intro, "I'm curious about the platform. The team runs AI agents.", question
    )
    assert "looked into the company" in " ".join(
        failures(intro, "I'm interested because the team runs AI agents across the platform.", question)
    )
    assert "must not ask for more information" in " ".join(
        failures(
            intro,
            "I'm curious how the team runs AI agents across the platform, and I'd love to learn how that work happens.",
            question,
        )
    )
    assert "the closing question must be in the final paragraph" in failures(intro, question, interest)
    assert (
        "message must use three short paragraphs: introduction, why you are interested, then who to contact"
        in failures(intro, "A standalone setup line.", interest, question)
    )


@pytest.mark.parametrize(("interest", "failure"), [
    (
        "I'm interested because handling repeat requests is relevant to this role's backend work.",
        "message argues that the experience is relevant; say plainly what you want to work on in this role",
    ),
    (
        "I'm interested because preventing repeat calls is the kind of reliability work that matters.",
        "message argues that the experience is relevant; say plainly what you want to work on in this role",
    ),
    (
        "I'm interested because the stack uses request deduplication, Redis caching, circuit breakers, and loops.",
        "message lists three or more items in a row; name at most two tools or techniques",
    ),
])
def test_message_validation_rejects_evaluator_voice_and_tool_lists(interest, failure):
    job = {"title": "Backend Engineer", "company": "Example"}
    recipient = [{"person_id": "person-1", "first_name": "Morgan"}]
    body = (
        "Hi Morgan,\n\n"
        "I'm Ishav, a backend engineer, and I applied for Example's Backend Engineer role.\n\n"
        f"{interest}\n\n"
        "Would you happen to know who I should talk with about this role?\n\n"
        "Thanks,\nIshav Sohal"
    )
    message = {"person_id": "person-1", "subject": "Example backend reliability", "body_text": body}

    assert failure in _message_errors(job, recipient, [message], "Ishav Sohal")["person-1"]

    plain = body.replace(interest, "I've been looking into Example and how the team builds reliable Python services, and I'm genuinely interested in this role and the company.")
    assert _message_errors(job, recipient, [{**message, "body_text": plain}], "Ishav Sohal") == {}


def test_message_validation_rejects_interest_numbers_missing_from_the_posting():
    job = {
        "title": "Software and AI Engineer",
        "company": "CoreWeave",
        "full_description": "Support agents across 3 business units.",
    }
    recipients = [{"person_id": "person-1", "first_name": "Prashant"}]

    def message(interest: str) -> dict:
        return {
            "person_id": "person-1",
            "subject": "CoreWeave agent reliability",
            "body_text": (
                "Hi Prashant,\n\n"
                "I'm Ishav, a recent Computer Science graduate, and I applied for the "
                "Software and AI Engineer position.\n\n"
                f"{interest}\n\n"
                "Would you happen to know who I should talk with about this role?\n\n"
                "Thanks,\nIshav Sohal"
            ),
        }

    def failures(interest: str) -> list[str]:
        return _message_errors(
            job, recipients, [message(interest)], "Ishav Sohal", evidence=job["full_description"]
        ).get("person-1", [])

    supported = failures(
        "I've been looking into CoreWeave and how the team supports agents across 3 business units, "
        "and I'm genuinely interested in this role and the company."
    )
    assert not any("numbers not stated" in failure for failure in supported)

    unsupported = failures(
        "I've been looking into CoreWeave and how the team supports agents across 30 business units, "
        "and I'm genuinely interested in this role and the company."
    )
    assert any("numbers not stated" in failure and failure.endswith(": 30") for failure in unsupported)

    unchecked = _message_errors(
        job,
        recipients,
        [message(
            "I've been looking into CoreWeave and how the team supports agents across 30 business units, "
            "and I'm genuinely interested in this role and the company."
        )],
        "Ishav Sohal",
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
        "Hi Morgan,\n\n"
        "I'm Test, a recent Computer Science graduate from Example University, and I applied for the "
        "Backend Engineer role.\n\n"
        "I've been looking into how the team builds reliable systems, and I'm genuinely interested in this role and the company.\n\n"
        "Would you happen to know who I should talk with about this role?\n\n"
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
SHARED = {
    "subject": "Experimental Projects at Example",
    "intro": "I'm Test, and I applied for the Experimental Projects Engineer role at Example.",
    "interest": (
        "I've been looking into Example's design process, and I'm excited about testing "
        "early prototypes with the people who'll use them."
    ),
    "role_excerpt": "The team tests early prototypes with users.",
}


def _expected_body(first_name: str) -> str:
    return (
        f"Hi {first_name},\n\n"
        f"{SHARED['intro']}\n\n"
        f"{SHARED['interest']}\n\n"
        "Would you happen to know who I should talk with about this role?\n\n"
        f"Here's the posting: {EXPERIMENTAL_JOB['url']}\n\n"
        "Thanks,\nTest User"
    )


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


def test_generation_copies_one_short_note_to_every_recipient(monkeypatch):
    model = ScriptedDraftModel(monkeypatch, SHARED)
    messages = _generate_messages(
        EXPERIMENTAL_JOB,
        [TEAM_CONTACT, ADJACENT_CONTACT],
        {"secret_research": "do not leak this research"},
        EXPERIMENTAL_PROFILE,
        "Make the openings more direct.",
        master_resume="Built a tool that cut failures by 24% at Acme.",
    )

    assert [item["body_text"] for item in messages] == [
        _expected_body("Morgan"),
        _expected_body("Sam"),
    ]
    assert {item["subject"] for item in messages} == {SHARED["subject"]}
    assert [item["validation_errors"] for item in messages] == [[], []]
    assert messages[0]["used_facts"] == [SHARED["role_excerpt"]]
    morgan, sam = (item["body_text"] for item in messages)
    assert morgan.replace("Hi Morgan,", "Hi Sam,") == sam
    prompt = model.prompts[0]
    assert model.max_tokens == [16000]
    assert "35-55" in prompt
    assert "never exceeds 70" in prompt
    assert "Would you happen to know who I should talk with about this role?" in prompt
    assert "Do not mention the candidate's experience" in prompt
    assert "I've been looking into Example" in prompt
    assert "not a request for an explanation" in prompt
    assert "I'd love to learn how that work happens" in prompt
    assert 'ADDITIONAL REDRAFT FEEDBACK: "Make the openings more direct."' in prompt
    assert "Sample one" in prompt
    assert "EMAIL SAMPLES:" not in prompt
    assert "MASTER RESUME" not in prompt
    assert "Acme" not in prompt
    assert "do not leak this research" not in prompt
    assert TEAM_CONTACT["email"] not in prompt
    assert TEAM_CONTACT["title"] not in prompt
    assert ADJACENT_CONTACT["title"] not in prompt


def test_redraft_replaces_generic_interest_with_specific_impact(monkeypatch):
    job = {
        "company": "Affirm",
        "title": "Software Engineer II, Fullstack (Ads Platform)",
        "full_description": "The Ads Platform helps merchants reach targeted shoppers.",
    }
    draft = {
        "subject": "Affirm Software Engineer II",
        "intro": "I'm Test, and I applied for the Software Engineer II, Fullstack (Ads Platform) role at Affirm.",
        "interest": (
            "I've been looking into Affirm's Ads Platform, and I find its ability to help "
            "merchants reach the right shoppers really exciting and impactful."
        ),
        "role_excerpt": job["full_description"],
    }
    generic = (
        "I've been looking into Affirm's Ads Platform and how it helps merchants reach shoppers, "
        "and I'm genuinely interested in the role and the company."
    )
    model = ScriptedDraftModel(monkeypatch, {**draft, "interest": generic}, draft)

    message, = _generate_messages(job, [TEAM_CONTACT], {}, EXPERIMENTAL_PROFILE, "Keep the question.")

    assert "Replace 'genuinely interested'" in model.prompts[1]
    assert message["validation_errors"] == []
    assert draft["interest"] in message["body_text"]
    assert "Would you happen to know who I should talk with about this role?" in message["body_text"]


def test_generation_repairs_experience_and_an_ungrounded_interest(monkeypatch):
    bad = {
        **SHARED,
        "interest": "I'm interested because at Acme I built payment APIs and cut failures by 24%.",
        "role_excerpt": "Invented company initiative",
    }
    model = ScriptedDraftModel(monkeypatch, bad, SHARED)

    draft, = _generate_messages(EXPERIMENTAL_JOB, [TEAM_CONTACT], {}, EXPERIMENTAL_PROFILE)

    assert draft["body_text"] == _expected_body("Morgan")
    assert draft["validation_errors"] == []
    repair = model.prompts[1]
    assert "Rewrite the JSON object" in repair
    assert "must not describe your experience" in repair
    assert "Supply a role excerpt copied from the job posting." in repair
    assert "numbers not stated in the job posting: 24" in repair


def test_generation_repairs_an_interest_sentence_that_ignores_the_posting(monkeypatch):
    vague = {**SHARED, "interest": "I'm interested in this role."}
    model = ScriptedDraftModel(monkeypatch, vague, SHARED)

    draft, = _generate_messages(EXPERIMENTAL_JOB, [TEAM_CONTACT], {}, EXPERIMENTAL_PROFILE)

    assert "concrete detail from the job posting" in model.prompts[1]
    assert draft["body_text"] == _expected_body("Morgan")
    assert draft["validation_errors"] == []


def test_failed_repairs_keep_the_latest_note(monkeypatch):
    bad = {**SHARED, "role_excerpt": "Invented company initiative"}
    model = ScriptedDraftModel(monkeypatch, bad, bad, bad, bad)

    draft, = _generate_messages(EXPERIMENTAL_JOB, [TEAM_CONTACT], {}, EXPERIMENTAL_PROFILE)

    assert len(model.prompts) == 4
    assert draft["body_text"] == _expected_body("Morgan")
    assert draft["used_facts"] == []
    assert draft["validation_errors"] == ["Supply a role excerpt copied from the job posting."]


def test_invalid_repair_keeps_the_previous_note(monkeypatch):
    bad = {**SHARED, "role_excerpt": "Invented company initiative"}
    model = ScriptedDraftModel(monkeypatch, bad, "invalid JSON", "invalid JSON", "invalid JSON")

    draft, = _generate_messages(EXPERIMENTAL_JOB, [TEAM_CONTACT], {}, EXPERIMENTAL_PROFILE)

    assert len(model.prompts) == 4
    assert draft["body_text"] == _expected_body("Morgan")
    assert draft["validation_errors"] == [
        "Supply a role excerpt copied from the job posting.",
        "Automatic repair returned no usable draft.",
    ]


def test_generation_requires_writing_samples():
    with pytest.raises(ValueError, match="three outreach writing samples"):
        _generate_messages(
            EXPERIMENTAL_JOB,
            [TEAM_CONTACT],
            {},
            {"outreach": {"writing_samples": ["only one"]}},
        )


def test_email_samples_guide_the_introduction_and_can_exempt_a_phrase(monkeypatch):
    model = ScriptedDraftModel(monkeypatch, SHARED)
    profile = {
        **EXPERIMENTAL_PROFILE,
        "outreach": {**EXPERIMENTAL_PROFILE["outreach"], "email_samples": ["Hey Sam, quick note from me.", " "]},
    }

    _generate_messages(EXPERIMENTAL_JOB, [TEAM_CONTACT], {}, profile)
    voiced = {
        **profile,
        "outreach": {**profile["outreach"], "email_samples": ["I just wanted to reach out."]},
    }
    voiced_model = ScriptedDraftModel(monkeypatch, SHARED)
    _generate_messages(EXPERIMENTAL_JOB, [TEAM_CONTACT], {}, voiced)

    assert 'EMAIL SAMPLES: ["Hey Sam, quick note from me."]' in model.prompts[0]
    assert '"i wanted to reach out"' not in voiced_model.prompts[0].split("Never use these phrases:", 1)[1]
    assert "quick note from me" in model.prompts[0]


def test_message_validation_caps_the_short_note():
    interest = "I'm interested because the team tests " + " ".join(["early"] * 70) + " prototypes."
    body = (
        "Hi Morgan,\n\n"
        f"{SHARED['intro']}\n\n"
        f"{interest}\n\n"
        "Would you happen to know who I should talk with about this role?\n\n"
        "Thanks,\nTest User"
    )
    errors = _message_errors(
        EXPERIMENTAL_JOB,
        [TEAM_CONTACT],
        [{"person_id": "direct", "subject": SHARED["subject"], "body_text": body}],
        "Test User",
    )["direct"]

    assert any("maximum is 70" in issue for issue in errors)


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


def test_person_title_queries_adds_role_family_and_title_focus():
    queries = person_title_queries("Software Engineer, Backend", "")

    assert "Software Engineer" in queries
    assert "Senior Software Engineer" in queries
    assert "Engineering Manager" in queries
    assert "Technical Recruiter" in queries
    assert "Backend" in queries


def test_person_title_queries_extracts_repeated_product_names_not_weak_tokens():
    description = (
        "Listen builds understanding through interviews. Enabling Listen is a top priority. "
        "We find people in a network of millions. Listen Twins simulates behavior. "
        "Moderator Evals measure signal from answers. Listen maintains a database of people."
    )
    queries = person_title_queries("Software Engineer", description)
    lowered = [item.casefold() for item in queries]

    assert any(item == "listen" for item in lowered)
    assert "network" not in lowered
    assert "solution" not in lowered
    assert not any("network" in item for item in lowered)


def test_person_title_queries_non_engineering_uses_job_title_not_eng_family():
    queries = person_title_queries("Product Designer", "Lead design reviews for payments.")

    assert "Product Designer" in queries
    assert "Software Engineer" not in queries
    assert "Engineering Manager" not in queries


def test_rank_people_ignores_network_of_millions_for_network_engineer():
    people = [
        {"id": "network", "title": "Lead Network Engineer"},
        {"id": "listen", "title": "Software Engineer, Listen"},
        {"id": "swe", "title": "Senior Software Engineer"},
    ]
    description = (
        "Listen runs AI-moderated interviews. We find the right people in a network of millions. "
        "Moderator Evals care about how much signal interview questions produce."
    )

    ranked = rank_people(people, "Software Engineer", description)

    assert [person["person_id"] for person in ranked] == ["listen", "swe"]
    assert all(person["person_id"] != "network" for person in ranked)


def test_rank_people_ignores_solution_prose_for_solution_architect():
    people = [
        {"id": "architect", "title": "Lead Qualified Solution Architect"},
        {"id": "swe", "title": "Senior Software Engineer"},
    ]
    description = (
        "Responsibilities: Ship evaluation tools and customer-facing solution workflows for interview signal."
    )

    ranked = rank_people(people, "Software Engineer", description)

    assert [person["person_id"] for person in ranked] == ["swe"]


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
