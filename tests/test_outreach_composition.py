"""Outreach ranking, composition, validation, and provider-contract tests."""

import json

import httpx
import pytest

from rolesail.outreach.apollo import ApolloClient, ApolloError
from rolesail.outreach.composition import (
    _flowing_email_body,
    _generate_messages,
    _introduction_employer,
    _message_errors,
    _outreach_job_link,
    _require_valid_reviewed_introductions,
    _resolve_organization,
    _subject_references_company,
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
    assert "70-120" in failures
    assert "job title" in failures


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


def test_message_validation_allows_a_hook_before_the_short_biography():
    base = {
        "person_id": "person-1",
        "subject": "Backend Engineer application",
        "used_facts": ["The role focuses on reliable systems"],
    }
    job = {"title": "Backend Engineer", "location": "Toronto, Ontario"}
    recipient = [{"person_id": "person-1", "first_name": "Morgan"}]
    hook = (
        "Hi Morgan,\n\nThe team's focus on reliable services stood out after I applied for "
        "the Backend Engineer role.\n\n"
    )
    remainder = (
        " My production Python work maps closely to that need.\n\nDoes the team prioritize "
        "delivery speed or service reliability more often?"
        "\n\nThanks,\nIshav Sohal"
    )
    bad = {
        **base,
        "body_text": (
            hook + "I'm Ishav, and I've worked on backend and distributed-systems projects "
            "where I had to think carefully about scalability, caching, fault tolerance, and latency."
            + remainder
        ),
    }
    good = {
        **base,
        "body_text": (
            hook + "I'm Ishav, a recent Computer Science graduate from the University of Toronto "
            "with experience in backend systems and AI infrastructure."
            + remainder
        ),
    }
    missing_experience = {
        **good,
        "body_text": good["body_text"].replace(
            "with experience in backend systems and AI infrastructure",
            "with AI infrastructure and backend systems",
        ),
    }

    bad_failures = _message_errors(
        job, recipient, [bad], "Ishav Sohal", "FGF Brands"
    )["person-1"]
    good_failures = _message_errors(
        job, recipient, [good], "Ishav Sohal", "FGF Brands"
    ).get("person-1", [])
    missing_experience_failures = _message_errors(
        job, recipient, [missing_experience], "Ishav Sohal", "FGF Brands"
    )["person-1"]

    assert "biographical sentence does not establish the candidate's education" in bad_failures
    assert any("biographical sentence must begin exactly" in failure for failure in bad_failures)
    assert not any("biographical sentence" in failure for failure in good_failures)
    open_ended = {
        **good,
        "body_text": good["body_text"].replace(
            "Does the team prioritize delivery speed or service reliability more often?",
            "What is the team's biggest engineering challenge right now?",
        ),
    }
    assert (
        "closing question must be closed-ended and begin with a direct yes/no auxiliary"
        in _message_errors(job, recipient, [open_ended], "Ishav Sohal", "FGF Brands")["person-1"]
    )
    unnatural = {
        **good,
        "body_text": good["body_text"].replace(
            "applied for the Backend Engineer role",
            "applied for the exact Backend Engineer role",
        ),
    }
    assert "message unnaturally describes the opening as an exact role" in _message_errors(
        job, recipient, [unnatural], "Ishav Sohal", "FGF Brands"
    )["person-1"]
    weak_transition = {
        **good,
        "body_text": good["body_text"].replace(
            "The team's focus on reliable services stood out after I applied for the Backend Engineer role.",
            "The team's developers work across mobile and web applications, so I applied for the Backend Engineer role.",
        ),
    }
    assert "message uses prohibited phrase: so i applied" in _message_errors(
        job, recipient, [weak_transition], "Ishav Sohal", "FGF Brands"
    )["person-1"]
    em_dash = {
        **good,
        "body_text": good["body_text"].replace(
            "My production Python work maps closely to that need.",
            "My production Python work maps closely to that need—especially its reliability focus.",
        ),
    }
    assert "message uses an em dash" in _message_errors(
        job, recipient, [em_dash], "Ishav Sohal", "FGF Brands"
    )["person-1"]
    meeting_ask = {
        **good,
        "body_text": good["body_text"].replace(
            "Does the team prioritize delivery speed or service reliability more often?",
            "Would you be open to a 15-minute chat?",
        ),
    }
    assert "first-touch message asks for a chat, call, or meeting" in _message_errors(
        job, recipient, [meeting_ask], "Ishav Sohal", "FGF Brands"
    )["person-1"]
    objectifying = {
        **good,
        "body_text": good["body_text"].replace(
            "The team's focus on reliable services stood out after I applied for "
            "the Backend Engineer role.",
            "Example's scale drew me to apply for the Backend Engineer role. As a "
            "Senior Technical Solutions Developer, your perspective makes you a "
            "useful person to ask about the advertised work.",
        ),
    }
    objectifying_failures = _message_errors(
        job, recipient, [objectifying], "Ishav Sohal", "FGF Brands"
    )["person-1"]
    assert "message uses prohibited phrase: useful person" in objectifying_failures
    assert "message uses prohibited phrase: your perspective makes you" in objectifying_failures
    collegial = {
        **good,
        "body_text": good["body_text"].replace(
            "The team's focus on reliable services stood out after I applied for "
            "the Backend Engineer role.",
            "Example's scale drew me to apply for the Backend Engineer role. Your "
            "work as a Senior Technical Solutions Developer is close to the systems "
            "work in this opening.",
        ),
    }
    collegial_failures = _message_errors(
        job, recipient, [collegial], "Ishav Sohal", "FGF Brands"
    ).get("person-1", [])
    assert not any("prohibited phrase" in failure for failure in collegial_failures)
    assert any(
        "biographical sentence must begin exactly" in failure
        for failure in missing_experience_failures
    )


def test_message_validation_rejects_proof_moved_to_question_paragraph():
    message = {
        "person_id": "person-1",
        "subject": "CoreWeave Software and AI",
        "body_text": (
            "Hi Prashant,\n\n"
            "CoreWeave's AI infrastructure drew me to apply for its Software and AI Engineer position.\n\n"
            "I'm Ishav, a recent Computer Science graduate from the University of Toronto with experience in "
            "backend systems and AI agents.\n\n"
            "In my current AI engineering work, I cut redundant agent tool calls by 45%. How is AI-powered "
            "workflow adoption shaping the product decisions your team makes first?\n\n"
            "Thanks,\nIshav Sohal"
        ),
        "used_facts": ["Cut redundant agent tool calls by 45%"],
    }

    failures = _message_errors(
        {"title": "Software and AI Engineer", "company": "CoreWeave"},
        [{"person_id": "person-1", "first_name": "Prashant"}],
        [message],
        "Ishav Sohal",
    )["person-1"]

    assert "second prose paragraph must include one relevant project or experience after the introduction" in failures
    assert "third prose paragraph must contain only the closing question" in failures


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


def test_current_employer_is_inferred_from_explicit_writing_sample():
    profile = {"experience": {"current_title": "AI Solutions Engineer"}}
    samples = [(
        "I'm a recent CS graduate from UofT, and I'm currently working as an "
        "AI Solutions Engineer at FGF Brands."
    )]

    assert _introduction_employer(profile, samples) == "FGF Brands"


def test_review_gate_rejects_so_i_applied_in_saved_draft(monkeypatch):
    monkeypatch.setattr(
        "rolesail.outreach.composition.config.load_profile",
        lambda: {
            "personal": {"full_name": "Ishav Sohal"},
            "outreach": {"signature": "Ishav Sohal"},
        },
    )
    body = (
        "Hi Morgan,\n\nKonrad's developers work across mobile and web applications, "
        "so, I recently applied for the Software Developer role. "
        "I'm Ishav, a recent Computer Science graduate from the University of Toronto "
        "with experience in backend systems.\n\nThanks,\nIshav Sohal"
    )

    with pytest.raises(ValueError, match="prohibited phrase: so i applied"):
        _require_valid_reviewed_introductions([("recipient-1", "Software Developer", body)])

    body_without_prohibited_phrase = body.replace(
        "Konrad's developers work across mobile and web applications, so, I recently applied for",
        "Konrad's mission drew me to apply for",
    )
    with pytest.raises(ValueError, match="message uses an em dash"):
        _require_valid_reviewed_introductions([
            ("recipient-1", "Software Developer — Konrad", body_without_prohibited_phrase)
        ])

    objectifying_body = body_without_prohibited_phrase.replace(
        "Konrad's mission drew me to apply for the Software Developer role.",
        "Konrad's mission drew me to apply for the Software Developer role. "
        "As a Senior Technical Solutions Developer, your perspective makes you a "
        "useful person to ask about the advertised work.",
    )
    with pytest.raises(ValueError, match="prohibited phrase: useful person"):
        _require_valid_reviewed_introductions([
            ("recipient-1", "Software Developer", objectifying_body)
        ])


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




def test_message_validation_allows_only_the_saved_posting_link():
    job = {
        "url": "https://jobs.example.com/backend",
        "title": "Backend Engineer",
        "location": "Toronto, Ontario",
    }
    body = (
        "Hi Morgan,\n\nExample's focus on reliable systems drew me to apply for the Backend Engineer role.\n\n"
        "I'm Test, a recent Computer Science graduate from Example University with experience in backend systems. "
        "I've worked on production Python services and kept them maintainable as they grew, balancing careful "
        "changes with steady delivery.\n\n"
        "Does the role lean more toward building new services or improving existing ones?\n\n"
        "https://jobs.example.com/backend\n\nBest,\nTest User"
    )
    message = {
        "person_id": "person-1",
        "subject": "Backend Engineer application",
        "body_text": body,
        "used_facts": ["The role focuses on reliable systems"],
    }
    recipients = [{"person_id": "person-1", "first_name": "Morgan"}]

    assert _message_errors(job, recipients, [message], "Test User") == {}
    message["body_text"] = body.replace("\nhttps://jobs.example.com/backend", "")
    assert "message does not include the exact job-posting link" in _message_errors(
        job, recipients, [message], "Test User"
    )["person-1"]
    message["body_text"] = body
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


def test_generation_prompt_enforces_voice_and_human_wording(monkeypatch):
    captured = {}

    class CapturingLLM:
        def ask(self, prompt, **_kwargs):
            captured["prompt"] = prompt
            return json.dumps([{
                "person_id": "person-1",
                "subject": "Backend Engineer team question",
                "body_text": (
                    "Hi Morgan,\n\nI recently applied for the Backend Engineer role in Toronto, Ontario. "
                    "The focus on reliable Python services caught my attention because I have built and maintained "
                    "production Python systems where clear failure handling mattered. Your work as an engineering "
                    "manager seems close enough to the team for a practical view without assuming you are involved "
                    "in hiring. If you have a moment, I would appreciate hearing which habits help new engineers "
                    "contribute well on this kind of platform team. No worries if you are not the right person to "
                    "ask.\n\nThanks,\nTest User"
                ),
                "used_facts": ["The role focuses on reliable Python services"],
            }])

    monkeypatch.setattr("rolesail.llm.get_client", lambda: CapturingLLM())
    messages = _generate_messages(
        {
            "url": "https://jobs.example.com/backend",
            "title": "Backend Engineer",
            "company": "Example",
            "location": "Toronto, Ontario",
            "full_description": "Build reliable Python services.",
        },
        [{
            "person_id": "person-1",
            "first_name": "Morgan",
            "name": "Morgan Manager",
            "title": "Engineering Manager",
            "candidate_kind": "manager",
            "relevance_reason": "Likely manager for the role's function",
        }],
        {"apollo": {"name": "Example"}, "official_pages": []},
        {
            "personal": {"full_name": "Test User"},
            "resume_facts": {"real_metrics": ["Built production Python systems"]},
            "outreach": {
                "signature": "Test User",
                "writing_samples": ["Sample one", "Sample two", "Sample three"],
            },
        },
        "Make the openings more direct and emphasize backend experience.",
        master_resume=(
            "EXPERIENCE\nExample Corp — Backend Engineer\n"
            "Reduced deployment time by 40% by building a Python release platform."
        ),
    )

    assert len(messages) == 1
    assert "Silently infer the candidate's recurring formality" in captured["prompt"]
    assert "never hard-wrap prose or insert a newline within a paragraph" in captured["prompt"]
    assert "Format the sign-off on exactly two lines" in captured["prompt"]
    assert 'CANDIDATE NAME: "Test User"' in captured["prompt"]
    assert "goal is to earn a thoughtful reply" in captured["prompt"]
    assert "The first prose sentence after the greeting is the hook" in captured["prompt"]
    assert "Do not open with the candidate's biography" in captured["prompt"]
    assert "exactly three prose paragraphs after the greeting" in captured["prompt"]
    assert "Do not split the introduction and proof into separate paragraphs" in captured["prompt"]
    assert "In that same second paragraph" in captured["prompt"]
    assert "Paragraph 3 must be exactly one concise, closed-ended question and nothing else" in captured["prompt"]
    assert "Do not paste a mini-resume" in captured["prompt"]
    assert "exactly one concise, closed-ended question" in captured["prompt"]
    assert "Do not ask for a coffee chat, call, meeting, referral" in captured["prompt"]
    assert "Prefer an either/or question contrasting two plausible, source-backed options" in captured["prompt"]
    assert 'Avoid open-ended or generic questions such as "What qualities do you value?"' in captured["prompt"]
    assert "2-8 word subject" in captured["prompt"]
    assert "includes the supplied company name" in captured["prompt"]
    assert "REQUIRED INTRODUCTION TEMPLATE" in captured["prompt"]
    assert "MASTER RESUME (contact details removed)" in captured["prompt"]
    assert "Reduced deployment time by 40%" in captured["prompt"]
    assert "primary source of candidate experience" in captured["prompt"]
    assert "include its single most job-relevant metric" in captured["prompt"]
    assert "Copy every number exactly as the source states it" in captured["prompt"]
    assert "Do not swap in a less relevant accomplishment just because it has a number" in captured["prompt"]
    assert r'never LaTeX such as "15\%"' in captured["prompt"]
    assert "WRITING SAMPLES control voice only" in captured["prompt"]
    assert "Never use an em dash" in captured["prompt"]
    assert "scalability, caching, fault tolerance, throughput, or latency" in captured["prompt"]
    assert "State naturally that the candidate applied" in captured["prompt"]
    assert "distinctive, source-backed reason" in captured["prompt"]
    assert "consequential characteristic that would inspire a strong candidate" in captured["prompt"]
    assert 'Prefer language such as "which drew me to apply for,"' in captured["prompt"]
    assert 'Never use the phrase "so I applied,"' in captured["prompt"]
    assert "developers work across mobile and web applications" in captured["prompt"]
    assert "These are directions, not templates" in captured["prompt"]
    assert 'Never write "the exact role,"' in captured["prompt"]
    assert 'ADDITIONAL REDRAFT FEEDBACK: "Make the openings more direct' in captured["prompt"]
    assert "writing direction only, not as a source" in captured["prompt"]
    assert 'JOB POSTING LINK: "https://jobs.example.com/backend"' in captured["prompt"]
    assert "the email is incomplete unless it includes that exact URL once" in captured["prompt"]
    assert "This is mandatory, not optional" in captured["prompt"]
    assert "URLs other than the required exact JOB POSTING LINK" in captured["prompt"]
    assert "I hope this email finds you well" in captured["prompt"]
    assert "materially different wording" in captured["prompt"]
    assert "Address the recipient as a colleague whose work overlaps the role" in captured["prompt"]
    assert "Never evaluate them as useful, convenient, well-placed, or the right person to ask" in captured["prompt"]
    assert "do not add a sentence that justifies contacting them by rating their usefulness" in captured["prompt"]
    assert "useful person to ask" in captured["prompt"]
    assert "make the recipient's function relevant through the topic and wording" in captured["prompt"]


def test_rank_people_prefers_same_job_location_within_candidate_kind():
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
            "title": "Engineering Manager",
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
