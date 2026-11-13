"""GC Jobs leave-site interstitial enrichment follows the external posting."""

from __future__ import annotations

import sqlite3

from rolesail.enrichment.detail import scrape_detail_page
from rolesail.enrichment.extractors import (
    extract_description_deterministic,
    gc_jobs_external_posting_url,
    reset_incomplete_gc_jobs_descriptions,
)


class _Element:
    def __init__(self, text: str = "", href: str | None = None, tag: str = "a"):
        self._text = text
        self._href = href
        self._tag = tag

    def inner_text(self):
        return self._text

    def get_attribute(self, name):
        return self._href if name == "href" else None

    def evaluate(self, expression):
        if "tagName" in expression:
            return self._tag
        return None


class _LeaveSitePage:
    url = "https://emploisfp-psjobs.cfp-psc.gc.ca/psrs-srfp/applicant/page1800?poster=2477725"

    def title(self):
        return "You will leave the GC Jobs Web site"

    def query_selector(self, selector):
        if selector == "main":
            return _Element(
                "The job opportunity you have selected requires the Public Service "
                "Commission (PSC) to transfer you to the hiring organization's Web site "
                "or a service provider Web site they have selected."
            )
        return None

    def query_selector_all(self, selector):
        if selector == "main a[href]":
            return [
                _Element(
                    "Full-Stack Developer (Digital Product Developer)",
                    "https://smrtr.io/CBR_T",
                )
            ]
        return []


class _SmartRecruitersPage:
    url = (
        "https://jobs.smartrecruiters.com/HouseOfCommonsCanadaChambreDesCommunesCanada/"
        "744000158726659-full-stack-developer"
    )

    def title(self):
        return "House of Commons Full-Stack Developer | SmartRecruiters"

    def query_selector(self, selector):
        if selector == "#st-jobDescription":
            return _Element(
                "Job Description\n"
                "Build and maintain digital products for Members of Parliament. " * 4
            )
        if selector in ('[itemprop="description"]', ".job-sections"):
            return _Element(
                "Company Description\n"
                "The House of Commons Administration delivers outstanding services.\n"
                "Job Description\n"
                "Build and maintain digital products for Members of Parliament. " * 4
            )
        return None

    def query_selector_all(self, _selector):
        return []


class _FollowPage:
    """Starts on the GC Jobs leave-site page, then loads SmartRecruiters."""

    def __init__(self):
        self._current: object = _LeaveSitePage()
        self.goto_urls: list[str] = []

    @property
    def url(self):
        return self._current.url

    def title(self):
        return self._current.title()

    def goto(self, url, timeout=45000):
        self.goto_urls.append(url)
        if "smrtr.io" in url or "smartrecruiters" in url:
            self._current = _SmartRecruitersPage()
        else:
            self._current = _LeaveSitePage()

        class _Resp:
            status = 200

        return _Resp()

    def wait_for_load_state(self, *_args, **_kwargs):
        return None

    def query_selector(self, selector):
        return self._current.query_selector(selector)

    def query_selector_all(self, selector):
        return self._current.query_selector_all(selector)

    def content(self):
        return "<html></html>"


def test_gc_jobs_leave_site_exposes_external_posting_url():
    assert (
        gc_jobs_external_posting_url(_LeaveSitePage())
        == "https://smrtr.io/CBR_T"
    )


def test_smartrecruiters_description_selector():
    description = extract_description_deterministic(_SmartRecruitersPage())
    assert description is not None
    assert "House of Commons Administration" in description
    assert "digital products for Members of Parliament" in description


def test_scrape_detail_page_follows_gc_jobs_external_posting(monkeypatch):
    monkeypatch.setattr(
        "rolesail.enrichment.detail.collect_detail_intelligence",
        lambda _page: {
            "json_ld": [],
            "apple_hydration": None,
            "meta_sections": None,
            "microsoft_details": None,
            "page_title": "House of Commons Full-Stack Developer | SmartRecruiters",
            "page_icon": None,
            "final_url": _SmartRecruitersPage.url,
        },
    )
    monkeypatch.setattr(
        "rolesail.enrichment.detail.extract_job_metadata",
        lambda _intel: {},
    )
    monkeypatch.setattr(
        "rolesail.enrichment.detail.extract_with_llm",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("LLM fallback should not run for SmartRecruiters markup")
        ),
    )

    page = _FollowPage()
    result = scrape_detail_page(
        page,
        "https://emploisfp-psjobs.cfp-psc.gc.ca/psrs-srfp/applicant/page1800?poster=2477725",
    )

    assert page.goto_urls[0].endswith("poster=2477725")
    assert page.goto_urls[1] == "https://smrtr.io/CBR_T"
    assert result["status"] in {"ok", "partial"}
    assert result["tier_used"] == 2
    assert result["full_description"]
    assert "House of Commons Administration" in result["full_description"]
    assert result["application_url"] == "https://smrtr.io/CBR_T"


def test_incomplete_gc_jobs_descriptions_are_requeued():
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE jobs ("
        "strategy TEXT, full_description TEXT, detail_scraped_at TEXT, "
        "detail_error TEXT, fit_score INTEGER, score_reasoning TEXT, scored_at TEXT)"
    )
    conn.executemany(
        "INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (
                "government_gc_jobs",
                "",
                "2026-11-04",
                None,
                8,
                "thin",
                "2026-11-04",
            ),
            (
                "government_gc_jobs",
                "You will leave the GC Jobs Web site\ntransfer you to the hiring organization",
                "2026-11-04",
                None,
                7,
                "interstitial",
                "2026-11-04",
            ),
            (
                "government_gc_jobs",
                "Real NRC responsibilities and requirements " * 5,
                "2026-11-04",
                None,
                9,
                "ok",
                "2026-11-04",
            ),
            (
                "greenhouse",
                "",
                "2026-11-04",
                None,
                8,
                "other",
                "2026-11-04",
            ),
        ],
    )

    assert reset_incomplete_gc_jobs_descriptions(conn) == 2
    rows = conn.execute(
        "SELECT full_description, detail_scraped_at, fit_score FROM jobs ORDER BY rowid"
    ).fetchall()
    assert rows[0] == (None, None, None)
    assert rows[1] == (None, None, None)
    assert rows[2][0].startswith("Real NRC")
    assert rows[2][2] == 9
    assert rows[3] == ("", "2026-11-04", 8)
