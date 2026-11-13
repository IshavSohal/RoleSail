import threading
from pathlib import Path

from rolesail.database import init_db
from rolesail.scoring import scorer


def _job(description: str = "Requires 5+ years of professional experience.") -> dict:
    return {
        "title": "Software Engineer",
        "site": "Example Co",
        "location": "Toronto",
        "full_description": description,
    }


class _ScoringClient:
    def __init__(self, response: str) -> None:
        self.response = response
        self.messages: list[dict] = []

    def chat(self, messages, max_tokens, temperature):
        self.messages = messages
        assert max_tokens == 1024
        assert temperature == 0.2
        return self.response


def _response(*, score: int = 8, years: str = "5", kind: str = "REQUIRED") -> str:
    return (
        f"SCORE: {score}\n"
        f"REQUIRED_YEARS: {years}\n"
        f"REQUIREMENT_TYPE: {kind}\n"
        "EXPERIENCE_EVIDENCE: 5+ years of professional experience\n"
        "KEYWORDS: Python, APIs\n"
        "REASONING: Strong technical alignment, with an experience gap."
    )


def test_parse_score_response_extracts_experience_requirement() -> None:
    result = scorer._parse_score_response(_response(years="5.5"))

    assert result["score"] == 8
    assert result["required_years"] == 5.5
    assert result["requirement_type"] == "REQUIRED"
    assert result["experience_evidence"] == "5+ years of professional experience"


def test_parse_score_response_extracts_eligibility_fields() -> None:
    result = scorer._parse_score_response(
        _response() + "\nELIGIBILITY: ineligible\nINELIGIBLE_REASONS: internship_after_grad, us_location"
    )

    assert result["eligibility"] == "ineligible"
    assert result["ineligible_reasons"] == ["internship_after_grad"]


def test_parse_score_response_allows_no_numeric_requirement() -> None:
    result = scorer._parse_score_response(
        _response(years="NONE", kind="NONE").replace(
            "EXPERIENCE_EVIDENCE: 5+ years of professional experience",
            "EXPERIENCE_EVIDENCE: NONE",
        )
    )

    assert result["required_years"] is None
    assert result["requirement_type"] == "NONE"
    assert result["experience_evidence"] == ""


def test_required_experience_caps_scale_with_shortfall() -> None:
    assert scorer._experience_score_cap(2, 2, "REQUIRED") is None
    assert scorer._experience_score_cap(2, 3, "REQUIRED") == 7
    assert scorer._experience_score_cap(2, 4, "REQUIRED") == 6
    assert scorer._experience_score_cap(2, 5, "REQUIRED") == 5
    assert scorer._experience_score_cap(2, 6, "REQUIRED") == 4


def test_preferred_experience_does_not_cap_score() -> None:
    assert scorer._experience_score_cap(2, 6, "PREFERRED") is None


def test_experience_evidence_must_appear_in_posting() -> None:
    assert scorer._evidence_is_grounded(
        "5+ years of professional experience",
        "Requirements:\n  5+ years of professional experience",
    )
    assert not scorer._evidence_is_grounded(
        "5+ years of professional experience",
        "Professional experience is preferred.",
    )


def test_posting_required_years_extracts_hard_minimum() -> None:
    description = """Minimum Qualifications
Bachelor's degree or equivalent experience.
5+ years of software development experience.
Preferred Qualifications
8+ years of software development experience.
"""

    assert scorer._posting_required_years(description) == 5


def test_posting_required_years_uses_least_demanding_alternative() -> None:
    description = (
        "Bachelor's degree and 1+ years of experience; OR 3+ years of "
        "professional experience in lieu of a degree."
    )

    assert scorer._posting_required_years(description) == 1


def test_posting_required_years_ignores_preferred_requirement() -> None:
    assert scorer._posting_required_years(
        "PREFERRED SKILLS AND EXPERIENCE:\n5+ years of web development experience"
    ) is None


def test_posting_required_years_ignores_junior_ceiling() -> None:
    assert scorer._posting_required_years(
        "Up to 4 years experience in a relevant role such as software or quant development."
    ) is None
    assert scorer._posting_required_years(
        "At most 3 years of professional software engineering experience."
    ) is None


def test_posting_required_years_still_reads_true_minimums() -> None:
    assert scorer._posting_required_years(
        "4+ years of professional software engineering experience."
    ) == 4
    assert scorer._posting_required_years(
        "4-6 years of experience in software development."
    ) == 4


def test_posting_required_years_ignores_experience_substrings() -> None:
    assert scorer._posting_required_years(
        "Join our 10 year old company of inexperienced engineers building products."
    ) is None


def test_score_job_passes_candidate_years_and_applies_cap(monkeypatch) -> None:
    client = _ScoringClient(_response(score=8, years="5", kind="REQUIRED"))
    monkeypatch.setattr(scorer, "get_client", lambda: client)

    result = scorer.score_job("Python backend developer", _job(), candidate_years=2)

    assert result["score"] == 5
    assert "raw score 8 was capped at 5" in result["reasoning"]
    assert "CANDIDATE PROFESSIONAL EXPERIENCE: 2 years" in client.messages[1]["content"]
    assert "COMPANY: Example Co" in client.messages[1]["content"]
    assert "Do not describe this candidate as a current student" in client.messages[1]["content"]


def test_score_job_does_not_cap_preferred_experience(monkeypatch) -> None:
    client = _ScoringClient(_response(score=8, years="5", kind="PREFERRED"))
    monkeypatch.setattr(scorer, "get_client", lambda: client)

    result = scorer.score_job(
        "Python backend developer",
        _job("Preferred Qualifications:\n5+ years of professional experience"),
        candidate_years=2,
    )

    assert result["score"] == 8
    assert "guardrail" not in result["reasoning"]


def test_score_job_does_not_cap_preferred_section_mislabeled_as_required(monkeypatch) -> None:
    client = _ScoringClient(_response(score=8, years="5", kind="REQUIRED"))
    monkeypatch.setattr(scorer, "get_client", lambda: client)

    result = scorer.score_job(
        "Python backend developer",
        _job("Preferred Qualifications:\n5+ years of professional experience"),
        candidate_years=2,
    )

    assert result["score"] == 8
    assert "guardrail" not in result["reasoning"]


def test_score_job_does_not_cap_up_to_years_ceiling(monkeypatch) -> None:
    client = _ScoringClient(_response(score=9, years="4", kind="REQUIRED"))
    monkeypatch.setattr(scorer, "get_client", lambda: client)

    result = scorer.score_job(
        "Python backend developer",
        _job("Up to 4 years experience in a relevant role such as software development."),
        candidate_years=2,
    )

    assert result["score"] == 9
    assert "guardrail" not in result["reasoning"]


def test_score_job_ignores_ungrounded_required_experience(monkeypatch) -> None:
    client = _ScoringClient(_response(score=8, years="5", kind="REQUIRED"))
    monkeypatch.setattr(scorer, "get_client", lambda: client)

    result = scorer.score_job(
        "Python backend developer",
        _job("Professional experience is preferred."),
        candidate_years=2,
    )

    assert result["score"] == 8
    assert "guardrail" not in result["reasoning"]


def test_score_job_caps_when_model_omits_required_experience(monkeypatch) -> None:
    response = _response(score=8, years="NONE", kind="NONE").replace(
        "EXPERIENCE_EVIDENCE: 5+ years of professional experience",
        "EXPERIENCE_EVIDENCE: NONE",
    )
    client = _ScoringClient(response)
    monkeypatch.setattr(scorer, "get_client", lambda: client)

    result = scorer.score_job("Python backend developer", _job(), candidate_years=2)

    assert result["score"] == 5
    assert "raw score 8 was capped at 5" in result["reasoning"]


def test_internship_after_graduation_caps_score_without_removing_us_roles(monkeypatch) -> None:
    client = _ScoringClient(_response(score=9, years="NONE", kind="NONE"))
    monkeypatch.setattr(scorer, "get_client", lambda: client)
    profile = {
        "personal": {"country": "Canada"},
        "experience": {
            "years_of_experience_total": 2,
            "education_level": "Bachelor's",
            "graduation_date": "April 2026",
            "seeking_internships": False,
        },
        "work_authorization": {"require_sponsorship": False, "work_permit_type": "Citizen"},
    }
    resume = "Honors BSc. in Computer Science | GPA: 3.65/4.0 Sept. 2020 – April 2026"

    intern = scorer.score_job(
        resume,
        {
            "title": "Software Engineer Intern (Summer 2027)",
            "company": "Figma",
            "site": "Greenhouse",
            "location": "San Francisco, CA",
            "full_description": "Build product features.",
        },
        candidate_years=2,
        profile=profile,
    )
    us_full_time = scorer.score_job(
        resume,
        {
            "title": "Software Engineer",
            "company": "Figma",
            "site": "Greenhouse",
            "location": "San Francisco, CA",
            "full_description": "Build product features.",
        },
        candidate_years=2,
        profile=profile,
    )

    assert intern["score"] == 6
    assert intern["eligibility"] == "ineligible"
    assert intern["ineligible_reasons"] == ["internship_after_grad"]
    assert "COMPANY: Figma" in client.messages[1]["content"]
    assert us_full_time["score"] == 9
    assert us_full_time["ineligible_reasons"] == []


def test_named_tn_ban_and_enrollment_are_hard_gates() -> None:
    facts = {
        "graduation_date": scorer.date(2026, 4, 1),
        "seeking_internships": False,
        "education_level": "Bachelor's",
    }
    tn_job = {
        "title": "2027 Entry-Level Software Developer",
        "full_description": (
            "IBM will not be providing Visa sponsorship. Individuals with temporary "
            "visas such as E, F-1, H-1, or TN are not eligible for hire."
        ),
    }
    enrolled_job = {
        "title": "Software Engineer Intern",
        "full_description": "Applicants must be enrolled in a degree program.",
    }
    masters_job = {
        "title": "Software Developer Intern, MS, Summer 2027",
        "full_description": "Current Master's students only.",
    }

    assert scorer._deterministic_ineligibility(tn_job, facts) == ["named_visa_ban"]
    assert "currently_enrolled" in scorer._deterministic_ineligibility(enrolled_job, facts)
    assert "degree_mismatch" in scorer._deterministic_ineligibility(masters_job, facts)


def test_us_location_is_not_an_eligibility_gate() -> None:
    facts = {
        "graduation_date": scorer.date(2026, 4, 1),
        "seeking_internships": False,
        "education_level": "Bachelor's",
        "country": "Canada",
    }
    job = {
        "title": "Software Engineer, New Grad",
        "location": "San Francisco, CA",
        "full_description": "Must be authorized to work in the United States.",
    }

    assert scorer._deterministic_ineligibility(job, facts) == []


def test_apprenticeship_is_a_hard_gate_after_graduation() -> None:
    facts = {
        "graduation_date": scorer.date(2026, 4, 1),
        "seeking_internships": False,
        "education_level": "Bachelor's",
        "country": "Canada",
    }
    job = {
        "title": "Software Engineer Apprentice",
        "location": "Armonk, US",
        "full_description": "IBM Apprenticeship Program is a registered apprenticeship.",
    }

    assert scorer._deterministic_ineligibility(job, facts) == ["apprenticeship_program"]


def test_us_person_and_clearance_are_hard_gates_for_canadians() -> None:
    facts = {
        "graduation_date": scorer.date(2026, 4, 1),
        "seeking_internships": False,
        "education_level": "Bachelor's",
        "country": "Canada",
        "work_permit_type": "Citizen",
        "security_clearance": "",
    }
    spacex = {
        "title": "Software Engineer (Starlink Enterprise)",
        "location": "Palo Alto, California, U.S.",
        "full_description": (
            "To conform to U.S. Government export regulations, applicant must be a "
            "(i) U.S. citizen or national, (ii) U.S. lawful permanent resident."
        ),
    }
    coreweave = {
        "title": "Software and AI Engineer",
        "location": "San Francisco, California, U.S.",
        "full_description": (
            "Applicant must either be (A) a U.S. person, defined as a (i) U.S. "
            "citizen or national, (ii) U.S. lawful permanent resident."
        ),
    }
    cleared = {
        "title": "Ground Software Engineer, Top Secret Clearance",
        "location": "Los Angeles, California, U.S.",
        "full_description": "Build satellite ground software. Top Secret Clearance required.",
    }
    poly = {
        "title": "Software Engineer II - CTJ - Poly",
        "location": "Reston, Virginia, U.S.",
        "full_description": "Candidates must possess an active TS/SCI security clearance.",
    }

    assert scorer._deterministic_ineligibility(spacex, facts) == ["us_person_required"]
    assert scorer._deterministic_ineligibility(coreweave, facts) == ["us_person_required"]
    assert "security_clearance" in scorer._deterministic_ineligibility(cleared, facts)
    assert "security_clearance" in scorer._deterministic_ineligibility(poly, facts)


def test_us_person_gate_does_not_fire_for_unknown_or_us_candidates() -> None:
    job = {
        "title": "Software Engineer",
        "location": "Palo Alto, California, U.S.",
        "full_description": "Applicant must be a U.S. person for export-control reasons.",
    }

    assert scorer._deterministic_ineligibility(job, {"country": ""}) == []
    assert scorer._deterministic_ineligibility(
        job,
        {"country": "United States", "work_permit_type": "Citizen"},
    ) == []


def test_out_of_scope_location_is_a_hard_gate(monkeypatch) -> None:
    monkeypatch.setattr(scorer, "location_is_allowed", lambda location, search_cfg=None: False)
    facts = {
        "graduation_date": scorer.date(2026, 4, 1),
        "seeking_internships": False,
        "education_level": "Bachelor's",
        "country": "Canada",
    }
    job = {
        "title": "IBM Z Firmware Delivery Software Engineer (f/m/x)",
        "location": "Ehningen, DE",
        "full_description": "Support the IBM Z firmware delivery process.",
    }

    assert scorer._deterministic_ineligibility(job, facts) == ["location_out_of_scope"]


def test_format_score_reasoning_includes_eligibility() -> None:
    text = scorer.format_score_reasoning({
        "eligibility": "ineligible",
        "ineligible_reasons": ["internship_after_grad"],
        "keywords": "Python",
        "reasoning": "Strong skills, student-only posting.",
    })

    assert text.startswith("ELIGIBILITY: ineligible (internship_after_grad)")
    assert "Python" in text


def test_invalid_candidate_years_disable_cap() -> None:
    assert scorer._as_years("") is None
    assert scorer._as_years("unknown") is None
    assert scorer._as_years(-1) is None
    assert scorer._as_years("2.5") == 2.5


def test_run_scoring_scores_in_parallel_but_writes_on_coordinator(monkeypatch, tmp_path) -> None:
    jobs = [
        {
            "url": f"https://example.com/{index}",
            "title": f"Engineer {index}",
            "site": "Example Co",
            "location": "Toronto",
            "full_description": "Python APIs",
        }
        for index in range(3)
    ]
    barrier = threading.Barrier(3)
    scoring_threads: set[int] = set()
    write_threads: list[int] = []

    class _Connection:
        def __init__(self):
            self.rows = []

        def execute(self, query, params=None):
            if query.lstrip().startswith("UPDATE"):
                write_threads.append(threading.get_ident())
                self.rows = []
            else:
                self.rows = [(7, len(jobs))]
            return self

        def fetchall(self):
            return self.rows

        def commit(self):
            return None

    resume = tmp_path / "resume.txt"
    resume.write_text("Python developer", encoding="utf-8")

    def fake_score(resume_text, job, candidate_years=None, profile=None):
        scoring_threads.add(threading.get_ident())
        barrier.wait(timeout=2)
        return {"score": 7, "keywords": "Python", "reasoning": "Good fit"}

    monkeypatch.setattr(scorer, "RESUME_PATH", Path(resume))
    monkeypatch.setattr(scorer, "RESUME_TEX_PATH", tmp_path / "missing.tex")
    monkeypatch.setattr(scorer, "load_profile", lambda: {"experience": {"years_of_experience_total": 2}})
    monkeypatch.setattr(scorer, "get_connection", _Connection)
    monkeypatch.setattr(scorer, "get_jobs_by_stage", lambda **kwargs: jobs)
    monkeypatch.setattr(scorer, "get_client", lambda: object())
    monkeypatch.setattr(scorer, "score_job", fake_score)

    coordinator_thread = threading.get_ident()
    result = scorer.run_scoring(workers=3)

    assert result["scored"] == 3
    assert len(scoring_threads) == 3
    assert write_threads == [coordinator_thread] * 3


def test_run_scoring_rejects_invalid_worker_count(monkeypatch, tmp_path) -> None:
    resume = tmp_path / "resume.txt"
    resume.write_text("Python developer", encoding="utf-8")
    monkeypatch.setattr(scorer, "RESUME_PATH", resume)
    monkeypatch.setattr(scorer, "RESUME_TEX_PATH", tmp_path / "missing.tex")
    monkeypatch.setattr(scorer, "load_profile", dict)
    monkeypatch.setattr(scorer, "get_connection", lambda: object())
    monkeypatch.setattr(scorer, "get_jobs_by_stage", lambda **kwargs: [_job() | {"url": "https://example.com"}])

    try:
        scorer.run_scoring(workers=0)
    except ValueError as exc:
        assert str(exc) == "workers must be at least 1"
    else:
        raise AssertionError("expected run_scoring to reject workers=0")


def test_run_scoring_removes_valid_low_scores_but_preserves_errors(monkeypatch, tmp_path) -> None:
    conn = init_db(tmp_path / "scoring.db")
    for title, score in (("Low", None), ("High", None), ("Error", None), ("Stored low", 4)):
        conn.execute(
            "INSERT INTO jobs (url, title, site, full_description, fit_score) VALUES (?, ?, ?, ?, ?)",
            (f"https://example.com/{title}", title, "Example Co", "Python APIs", score),
        )
    conn.commit()

    resume = tmp_path / "resume.txt"
    resume.write_text("Python developer", encoding="utf-8")
    scores = {"Low": 5, "High": 7, "Error": 0}

    def fake_score(resume_text, job, candidate_years=None, profile=None):
        return {"score": scores[job["title"]], "keywords": "Python", "reasoning": "Result"}

    monkeypatch.setattr(scorer, "RESUME_PATH", resume)
    monkeypatch.setattr(scorer, "RESUME_TEX_PATH", tmp_path / "missing.tex")
    monkeypatch.setattr(scorer, "load_profile", lambda: {"experience": {"years_of_experience_total": 2}})
    monkeypatch.setattr(scorer, "get_connection", lambda: conn)
    monkeypatch.setattr(scorer, "get_client", lambda: object())
    monkeypatch.setattr(scorer, "score_job", fake_score)

    result = scorer.run_scoring(workers=1)

    remaining = {
        row[0]: row[1]
        for row in conn.execute("SELECT title, fit_score FROM jobs ORDER BY title").fetchall()
    }
    assert result["scored"] == 3
    assert result["removed"] == 2
    assert result["errors"] == 1
    assert remaining == {"Error": 0, "High": 7}


def test_run_scoring_target_url_only_scores_requested_job(monkeypatch, tmp_path) -> None:
    conn = init_db(tmp_path / "targeted-scoring.db")
    urls = ["https://example.com/imported", "https://example.com/unrelated"]
    for url in urls:
        conn.execute(
            "INSERT INTO jobs (url, title, site, full_description) VALUES (?, ?, ?, ?)",
            (url, url.rsplit("/", 1)[-1], "Example Co", "Python APIs"),
        )
    conn.commit()

    resume = tmp_path / "resume.txt"
    resume.write_text("Python developer", encoding="utf-8")
    monkeypatch.setattr(scorer, "RESUME_PATH", resume)
    monkeypatch.setattr(scorer, "RESUME_TEX_PATH", tmp_path / "missing.tex")
    monkeypatch.setattr(scorer, "load_profile", lambda: {"experience": {}})
    monkeypatch.setattr(scorer, "get_connection", lambda: conn)
    monkeypatch.setattr(scorer, "get_client", lambda: object())
    monkeypatch.setattr(
        scorer,
        "score_job",
        lambda *_args, **_kwargs: {
            "score": 8,
            "keywords": "Python",
            "reasoning": "Strong fit",
        },
    )

    result = scorer.run_scoring(target_url=urls[0], workers=1)

    rows = conn.execute("SELECT url, fit_score FROM jobs ORDER BY url").fetchall()
    assert result["scored"] == 1
    assert [(row["url"], row["fit_score"]) for row in rows] == [
        (urls[0], 8),
        (urls[1], None),
    ]


def test_run_scoring_preserves_low_score_for_requested_job(monkeypatch, tmp_path) -> None:
    conn = init_db(tmp_path / "targeted-low-score.db")
    url = "https://example.com/imported"
    conn.execute(
        "INSERT INTO jobs (url, title, site, strategy, full_description) "
        "VALUES (?, 'Imported', 'Example Co', 'external_upload', 'Python APIs')",
        (url,),
    )
    conn.commit()

    resume = tmp_path / "resume.txt"
    resume.write_text("Python developer", encoding="utf-8")
    monkeypatch.setattr(scorer, "RESUME_PATH", resume)
    monkeypatch.setattr(scorer, "RESUME_TEX_PATH", tmp_path / "missing.tex")
    monkeypatch.setattr(scorer, "load_profile", lambda: {"experience": {}})
    monkeypatch.setattr(scorer, "get_connection", lambda: conn)
    monkeypatch.setattr(scorer, "get_client", lambda: object())
    monkeypatch.setattr(
        scorer,
        "score_job",
        lambda *_args, **_kwargs: {
            "score": 4,
            "keywords": "Python",
            "reasoning": "Limited fit",
        },
    )

    result = scorer.run_scoring(target_url=url, workers=1)

    row = conn.execute("SELECT fit_score FROM jobs WHERE url = ?", (url,)).fetchone()
    assert result["scored"] == 1
    assert result["removed"] == 0
    assert row["fit_score"] == 4


def test_run_scoring_rescore_untailored_only_skips_tailored_and_applied(monkeypatch, tmp_path) -> None:
    conn = init_db(tmp_path / "rescore-untailored.db")
    rows = (
        ("https://example.com/pending", "Pending", 8, None, None),
        ("https://example.com/tailored", "Tailored", 8, "/tmp/resume.tex", None),
        ("https://example.com/applied", "Applied", 8, None, "2026-11-01T00:00:00+00:00"),
        ("https://example.com/unscored", "Unscored", None, None, None),
    )
    for url, title, score, tailored, applied in rows:
        conn.execute(
            "INSERT INTO jobs (url, title, site, full_description, fit_score, "
            "tailored_resume_path, applied_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (url, title, "Example Co", "Python APIs", score, tailored, applied),
        )
    conn.commit()

    resume = tmp_path / "resume.txt"
    resume.write_text("Python developer", encoding="utf-8")
    scored_titles: list[str] = []

    def fake_score(resume_text, job, candidate_years=None, profile=None):
        scored_titles.append(job["title"])
        return {"score": 6, "keywords": "Python", "reasoning": "Rechecked"}

    monkeypatch.setattr(scorer, "RESUME_PATH", resume)
    monkeypatch.setattr(scorer, "RESUME_TEX_PATH", tmp_path / "missing.tex")
    monkeypatch.setattr(scorer, "load_profile", lambda: {"experience": {}})
    monkeypatch.setattr(scorer, "get_connection", lambda: conn)
    monkeypatch.setattr(scorer, "get_client", lambda: object())
    monkeypatch.setattr(scorer, "score_job", fake_score)

    result = scorer.run_scoring(rescore=True, untailored_only=True, workers=1)

    remaining = {
        row["title"]: row["fit_score"]
        for row in conn.execute("SELECT title, fit_score FROM jobs ORDER BY title")
    }
    assert result["scored"] == 1
    assert scored_titles == ["Pending"]
    assert remaining == {"Applied": 8, "Pending": 6, "Tailored": 8, "Unscored": None}
