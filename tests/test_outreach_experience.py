"""Resume parsing with entry context and deterministic accomplishment ranking for outreach."""

from rolesail.outreach.experience import rank_accomplishments
from rolesail.scoring.tailor import resume_items_with_context

LATEX_RESUME = r"""
\newcommand{\resumeSubheading}[4]{\item #1 #2 #3 #4}
\begin{document}
\section{Experience}
  \resumeSubheading
    {AI Solutions Engineer}{May 2026 - Present}
    {Acme Foods}{Toronto, ON}
    \resumeItemListStart
      \resumeItem{Added \textbf{Redis} caching and circuit breakers to agent tool calls, cutting redundant calls by \textbf{45\%}}
      \resumeItem{Built a prompt library for marketing copy}
      % \resumeItem{Commented-out Python Flask bullet}
    \resumeItemListEnd
\section{Projects}
  \resumeProjectHeading
    {\textbf{\href{https://example.com}{Shortener}} $|$ \emph{Python, Flask, Redis}}{}
    \resumeItemListStart
      \resumeItem{Built a URL shortener serving \textbf{1000 req/s}}
    \resumeItemListEnd
\section{Technical Skills}
  \item{\textbf{Languages}{: Python, Java} \\ \textbf{Frameworks}{: Flask, React}}
\end{document}
"""

PLAIN_RESUME = """Jordan Doe
Experience
Backend Developer Jan 2024 - Present
Acme Foods Toronto, ON
• Added Redis caching and circuit breakers to agent tool calls, cutting redundant
calls by 45%
• Built a prompt library for marketing copy
Projects
Shortener | Python, Flask, Redis
• Built a URL shortener serving 1000 req/s
Technical Skills
Languages: Python, Java
"""


def test_latex_items_keep_section_and_heading_and_skip_comments():
    assert resume_items_with_context(LATEX_RESUME) == [
        {
            "text": "Added Redis caching and circuit breakers to agent tool calls, cutting redundant calls by 45%",
            "section": "work",
            "heading": "Acme Foods (AI Solutions Engineer)",
        },
        {"text": "Built a prompt library for marketing copy", "section": "work",
         "heading": "Acme Foods (AI Solutions Engineer)"},
        {"text": "Built a URL shortener serving 1000 req/s", "section": "project",
         "heading": "Shortener | Python, Flask, Redis"},
    ]


def test_plain_text_items_join_wrapped_lines_and_keep_headings():
    items = resume_items_with_context(PLAIN_RESUME)

    assert [(item["section"], item["heading"]) for item in items] == [
        ("work", "Backend Developer Jan 2024 - Present Acme Foods Toronto, ON"),
        ("work", "Backend Developer Jan 2024 - Present Acme Foods Toronto, ON"),
        ("project", "Shortener | Python, Flask, Redis"),
    ]
    assert items[0]["text"].endswith("cutting redundant calls by 45%")


def test_ranking_credits_project_stack_and_title_terms():
    shortlist = rank_accomplishments(
        LATEX_RESUME,
        "Software Engineer, Backend Python",
        "Job Summary: Build backend services in Python with Flask or Django.",
    )

    assert shortlist[0]["text"] == "Built a URL shortener serving 1000 req/s"
    assert shortlist[0]["kind"] == "project"
    assert {"python", "flask"} <= set(shortlist[0]["matched_terms"])
    assert all("marketing" not in item["text"] for item in shortlist)


def test_ranking_prefers_paid_work_for_equal_overlap_and_ignores_company_intro():
    description = (
        "About us: we are a Python and Flask shop. "
        "Responsibilities: add caching and circuit breakers to keep our backend services reliable under load, "
        "and work with product partners on what to build next."
    )

    shortlist = rank_accomplishments(LATEX_RESUME, "Backend Engineer", description)

    assert shortlist[0]["kind"] == "work"
    assert shortlist[0]["where"] == "Acme Foods (AI Solutions Engineer)"
    assert {"cache", "circuit"} <= set(shortlist[0]["matched_terms"])
    assert all(item["kind"] != "project" for item in shortlist)


def test_ranking_returns_nothing_without_overlap_or_resume():
    assert rank_accomplishments("", "Backend Engineer", "Python") == []
    assert rank_accomplishments(LATEX_RESUME, "Pastry Chef", "Laminate dough and proof croissants.") == []
