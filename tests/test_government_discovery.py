from datetime import UTC, datetime, timedelta

from rolesail.database import init_db
from rolesail.discovery import government
from rolesail.discovery.filters import reconcile_unscored_jobs

GC_HTML = """
<ol>
  <li class="searchResult">
    <div><a href="/psrs-srfp/applicant/page1800?poster=2474747">Administrative Support Positions</a></div>
    <div class="tableCell">
      Closing date: 2026-11-04<br />
      Royal Canadian Mounted Police<br />
      Winnipeg (Manitoba)
    </div>
    <div class="tableCell">English or French<br />$57,217 to $61,761</div>
  </li>
</ol>
"""

HRSMART_HTML = """
<table id="jobSearchResultsGrid_table">
  <thead><tr>
    <th>Ministry/Organization</th><th>Req. #</th><th>Job Title</th><th>Union</th>
    <th>Work Options</th><th>Location</th><th>Date Opened</th><th>Close Date</th>
  </tr></thead>
  <tbody>
    <tr>
      <td>Children &amp; Family Development</td><td>126759</td>
      <td><a href="/hr/ats/Posting/view/126759"><span>CLK 09 - Team Assistant</span></a></td>
      <td>GEU</td><td>On-Site</td><td>Kamloops, BC, CA V2H 1B7</td>
      <td>11/3/2026</td><td>11/17/2026</td>
    </tr>
  </tbody>
</table>
<div>Displaying 1 - 1 of 1</div>
"""

YUKON_HTML = """
<table id="jobSearchResultsGrid_table">
  <thead><tr>
    <th>Recruitment Type</th><th>Req. #</th><th>Job Title</th><th>Department</th>
    <th>Location</th><th>Close Date</th>
  </tr></thead>
  <tbody>
    <tr>
      <td>Job Opportunity</td><td>70060</td>
      <td><a href="/hr/ats/Posting/view/70060">Transitional Support Worker</a></td>
      <td>Health &amp; Social Services</td>
      <td>Whitehorse, YT, CA Y1A 2C6</td><td>23 November 2026</td>
    </tr>
  </tbody>
</table>
"""

SF_ROWS = """
<tr class="data-row">
  <td class="colTitle"><a class="jobTitle-link" href="/job/Edmonton-Auditor/607727417/">Auditor</a></td>
  <td class="colLocation"><span class="jobLocation">Edmonton, AB</span></td>
  <td class="colDate"><span class="jobDate">Nov 2, 2026</span></td>
</tr>
Results <b>1 – 1</b> of <b>1</b>
"""

SF_TILE = """
<li class="job-tile">
  <div class="sub-section-desktop">
    <a class="jobTitle-link" href="/jobsatcity/job/TOR-PARAMEDIC-LEVEL-1/607082417/">PARAMEDIC LEVEL 1</a>
    <div id="job-607082417-desktop-section-department-value">Emergency, Fire and Paramedics Services</div>
    <div id="job-607082417-desktop-section-date-value">Oct 16, 2026</div>
  </div>
  <div class="sub-section-mobile">
    <a class="jobTitle-link" href="/jobsatcity/job/TOR-PARAMEDIC-LEVEL-1/607082417/">PARAMEDIC LEVEL 1</a>
  </div>
</li>
<script>jobRecordsFound: parseInt("1")</script>
"""

MANITOBA_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
<item>
  <title>Director, Corporate Services and Finance</title>
  <description>&lt;strong&gt;Department&lt;/strong&gt;: Elections Manitoba&lt;br /&gt;&lt;strong&gt;Location(s)&lt;/strong&gt;: Winnipeg MB&lt;br /&gt;&lt;strong&gt;Salary(s)&lt;/strong&gt;: $86,717.00 - $112,949.00 per year&lt;br /&gt;&lt;strong&gt;Posted Date&lt;/strong&gt;: 2026-10-23</description>
  <link>http://jobsearch.gov.mb.ca/jow/advancedResult.action?ID=130395</link>
</item>
</channel></rss>
"""

CIVIC_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
<item>
  <title>Aquatic Instructor II - District of Saanich (Saanich, BC)</title>
  <link>https://www.civicjobs.ca/jobs?id=110243</link>
  <pubDate>Fri, 16 Jan 2026 19:34:00 GMT</pubDate>
</item>
</channel></rss>
"""

NB_HTML = """
<table id="dgCompetition">
  <tr class="Body_TxT_Black">
    <td><a href="javascript:void(0)">Access Management Analyst</a></td>
    <td>17812</td><td>SNB</td><td>New Brunswick</td><td>November 17, 2026</td>
  </tr>
</table>
"""

CALGARY_HTML = """
<tr>
  <td><a class="job-title" mms1="Accounting/Finance" href="https://recruiting.calgary.ca/job?JobOpeningId=315535">Enterprise Payments Solutions Specialist</a></td>
  <td class="job-closing-date">Closing date: 2026/11/16</td>
</tr>
"""


def test_registry_uses_implemented_providers():
    sources = government.load_government_sources()

    assert set(sources) >= {
        "government_of_canada",
        "british_columbia",
        "alberta",
        "saskatchewan",
        "manitoba",
        "quebec",
        "new_brunswick",
        "nova_scotia",
        "newfoundland_and_labrador",
        "yukon",
        "civicjobs",
        "toronto",
        "calgary",
        "vancouver",
    }
    for key, source in sources.items():
        assert source["provider"] in government.FETCHERS, key
        assert source["name"]
        assert source["location"]


def test_parse_gc_jobs_keeps_department_and_location():
    jobs = government.parse_gc_jobs_html(GC_HTML)

    assert jobs == [
        {
            "title": "Administrative Support Positions",
            "company": "Royal Canadian Mounted Police",
            "location": "Winnipeg (Manitoba)",
            "url": "https://emploisfp-psjobs.cfp-psc.gc.ca/psrs-srfp/applicant/page1800?poster=2474747",
            "salary": "$57,217 to $61,761",
            "description": "Royal Canadian Mounted Police\nClosing date: 2026-11-04\n$57,217 to $61,761",
            "posted_at": None,
            "application_url": "https://emploisfp-psjobs.cfp-psc.gc.ca/psrs-srfp/applicant/page1800?poster=2474747",
        }
    ]


def test_parse_hrsmart_and_successfactors_cards():
    hrsmart = government.parse_hrsmart_html(HRSMART_HTML, "https://bcpublicservice.hua.hrsmart.com")
    rows, total = government.parse_successfactors_rows(SF_ROWS, "https://jobpostings.alberta.ca")
    tiles, tile_total = government.parse_successfactors_tiles(SF_TILE, "https://jobs.toronto.ca")

    assert hrsmart[0]["company"] == "Children & Family Development"
    assert hrsmart[0]["title"] == "CLK 09 - Team Assistant"
    assert hrsmart[0]["posted_at"] == "2026-11-03"
    assert hrsmart[0]["url"].endswith("/hr/ats/Posting/view/126759")
    yukon = government.parse_hrsmart_html(YUKON_HTML, "https://yukongovernment.hua.hrsmart.com")
    assert yukon[0]["company"] == "Health & Social Services"
    assert yukon[0]["location"].startswith("Whitehorse")
    assert total == 1
    assert rows[0]["title"] == "Auditor"
    assert rows[0]["posted_at"] == "2026-11-02"
    assert tile_total == 1
    assert len(tiles) == 1
    assert tiles[0]["title"] == "PARAMEDIC LEVEL 1"
    assert tiles[0]["description"] == "Emergency, Fire and Paramedics Services"
    assert tiles[0]["posted_at"] == "2026-10-16"


def test_parse_rss_quebec_oracle_and_provincial_tables():
    manitoba = government.parse_rss_jobs(MANITOBA_RSS.encode(), "manitoba")
    civic = government.parse_rss_jobs(CIVIC_RSS.encode(), "civicjobs")
    quebec, total = government.parse_quebec_jobs(
        {
            "meta": {"filtered_hits": 1},
            "items": [
                {
                    "ide_affch": 25934,
                    "titre": "Agente ou agent de soutien en informatique",
                    "employeur": "Ministère de l'Emploi et de la Solidarité sociale",
                    "regn_admin": [{"name": "Montréal"}],
                    "type_offers": [{"startDate": "2026-10-29T04:00:00Z"}],
                    "division": "Ministère de l'Emploi et de la Solidarité sociale",
                }
            ],
        },
        "https://emplois.carrieres.gouv.qc.ca/plateforme-emploi/poste/{id}",
    )
    oracle, oracle_total = government.parse_oracle_jobs(
        {
            "items": [
                {
                    "TotalJobsCount": 1,
                    "requisitionList": [
                        {
                            "Id": "100117",
                            "Title": "Child Protection Worker",
                            "PostedDate": "2026-11-04",
                            "PrimaryLocation": "North Battleford, SK, Canada",
                            "BusinessUnit": "036 Social Services",
                            "ShortDescriptionStr": "Protective services.",
                        }
                    ],
                }
            ]
        },
        "https://careers.saskatchewan.ca",
        "CX_1",
    )
    newfoundland = government.parse_nl_jobs(
        [
            {
                "id": 32981,
                "jobTitle": "Clinical Program Supervisor",
                "parentEmployer": "Department of Social Supports and Well-Being",
                "employer": "Child and Youth Services Branch",
                "salary": "$82,016 - $106,621 per annum",
                "statusChangeDate": "2026-11-04T16:13:32",
                "locations": [{"locationName": "Sheshatshiu"}],
                "isCancelled": False,
                "isInternal": False,
            }
        ],
        "https://www.hiring.gov.nl.ca/Competitions/Details/{id}",
    )
    new_brunswick = government.parse_nb_competitions(NB_HTML)
    calgary = government.parse_anchor_rows(
        CALGARY_HTML,
        {
            "url": "https://www.calgary.ca/careers.html",
            "item_selector": "a.job-title",
            "date_selector": "td.job-closing-date",
            "category_attr": "mms1",
        },
    )

    assert manitoba[0]["company"] == "Elections Manitoba"
    assert manitoba[0]["location"] == "Winnipeg MB"
    assert manitoba[0]["salary"].startswith("$86,717")
    assert manitoba[0]["posted_at"] == "2026-10-23"
    assert civic[0]["title"] == "Aquatic Instructor II"
    assert civic[0]["company"] == "District of Saanich"
    assert civic[0]["location"] == "Saanich, BC"
    assert total == 1
    assert quebec[0]["location"] == "Montréal"
    assert quebec[0]["url"].endswith("/poste/25934")
    assert quebec[0]["posted_at"] == "2026-10-29"
    assert oracle_total == 1
    assert oracle[0]["url"] == "https://careers.saskatchewan.ca/en/sites/CX_1/job/100117"
    assert oracle[0]["company"] == "036 Social Services"
    assert newfoundland[0]["location"] == "Sheshatshiu"
    assert newfoundland[0]["company"] == "Department of Social Supports and Well-Being"
    assert "competition=17812" in new_brunswick[0]["url"]
    assert calgary[0]["title"] == "Enterprise Payments Solutions Specialist"
    assert calgary[0]["description"] == "Accounting/Finance"
    assert calgary[0]["posted_at"] == "2026-11-16"


def test_sitemap_title_and_location_qualification():
    title = government.sitemap_job_title(
        "https://jobs.kitchener.ca/job/Kitchener-Event-Lead-%28Market%29-ON/607419917/",
        "Kitchener",
    )

    assert title == "Event Lead (Market)"
    assert government.qualify_location("Montréal", "Quebec, Canada") == "Montréal, Quebec, Canada"
    assert government.qualify_location("Winnipeg (Manitoba)", "Canada") == "Winnipeg (Manitoba)"


def test_discovery_keeps_non_technical_government_jobs(monkeypatch, tmp_path):
    conn = init_db(tmp_path / "jobs.db")
    monkeypatch.setattr(government, "get_connection", lambda: conn)
    monkeypatch.setattr(government, "init_db", lambda: conn)
    monkeypatch.setattr(government, "reconcile_unscored_jobs", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(
        government.config,
        "load_search_config",
        lambda: {
            "include_titles": ["software engineer"],
            "allowed_countries": ["Canada"],
            "accept_unknown_locations": False,
            "accept_remote_anywhere": False,
            "location_accept": [],
            "location_reject_non_remote": ["excluded-city"],
            "government": {"enabled": True, "title_filter": False, "location_filter": True},
        },
    )
    old = (datetime.now(UTC) - timedelta(days=30)).date().isoformat()
    recent = datetime.now(UTC).date().isoformat()
    monkeypatch.setattr(
        government,
        "FETCHERS",
        {
            "fake": lambda _source: [
                {
                    "title": "Auditor",
                    "company": "Canada Revenue Agency",
                    "location": "Ottawa",
                    "url": "https://example.com/auditor",
                    "description": "Tax compliance",
                    "posted_at": old,
                    "application_url": "https://example.com/auditor",
                },
                {
                    "title": "Policy Analyst",
                    "company": "Environment and Climate Change Canada",
                    "location": "excluded-city",
                    "url": "https://example.com/rejected",
                    "description": "",
                    "posted_at": recent,
                    "application_url": "https://example.com/rejected",
                },
                {
                    "title": "Biologist",
                    "company": "Environment and Climate Change Canada",
                    "location": "Gatineau, QC",
                    "url": "https://example.com/recent",
                    "description": "",
                    "salary": None,
                    "posted_at": recent,
                    "application_url": "https://example.com/recent",
                },
            ],
        },
    )

    result = government.run_government_discovery(
        {"federal": {"name": "Government of Canada", "provider": "fake", "location": "Canada"}},
        workers=1,
    )

    assert result["found"] == 3
    assert result["new"] == 2
    assert result["location_rejected"] == 1
    assert result["title_rejected"] == 0
    auditor = conn.execute(
        "SELECT company, location, strategy, posted_at, discovery_status FROM jobs WHERE url = ?",
        ("https://example.com/auditor",),
    ).fetchone()
    recent_row = conn.execute(
        "SELECT posted_at FROM jobs WHERE url = ?",
        ("https://example.com/recent",),
    ).fetchone()
    assert auditor[0] == "Canada Revenue Agency"
    assert auditor[1] == "Ottawa, Canada"
    assert auditor[2] == "government_fake"
    assert auditor[3] is None
    assert auditor[4] == "accepted"
    assert recent_row[0] == recent


def test_title_filter_can_be_enabled(monkeypatch, tmp_path):
    conn = init_db(tmp_path / "jobs.db")
    monkeypatch.setattr(government, "get_connection", lambda: conn)
    monkeypatch.setattr(government, "init_db", lambda: conn)
    monkeypatch.setattr(government, "reconcile_unscored_jobs", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(
        government.config,
        "load_search_config",
        lambda: {
            "include_titles": ["software developer"],
            "allowed_countries": ["Canada"],
            "accept_unknown_locations": False,
            "location_accept": [],
            "location_reject_non_remote": [],
            "government": {"title_filter": True},
        },
    )
    monkeypatch.setattr(
        government,
        "FETCHERS",
        {
            "fake": lambda _source: [
                {
                    "title": "Software Developer",
                    "company": "Shared Services Canada",
                    "location": "Ottawa, Ontario",
                    "url": "https://example.com/developer",
                    "description": "",
                    "posted_at": None,
                    "application_url": "https://example.com/developer",
                },
                {
                    "title": "Nurse",
                    "location": "Halifax, Nova Scotia",
                    "url": "https://example.com/nurse",
                    "description": "",
                    "posted_at": None,
                    "application_url": "https://example.com/nurse",
                },
            ],
        },
    )

    result = government.run_government_discovery(
        {"federal": {"name": "Government of Canada", "provider": "fake", "location": "Canada"}},
        workers=1,
    )

    assert result["new"] == 1
    assert result["title_rejected"] == 1


def test_government_jobs_survive_title_reconciliation(tmp_path):
    conn = init_db(tmp_path / "jobs.db")
    conn.execute(
        "INSERT INTO jobs (url, title, strategy, discovery_status) VALUES (?, ?, ?, ?)",
        ("https://example.com/auditor", "Auditor", "government_gc_jobs", "accepted"),
    )
    conn.commit()

    result = reconcile_unscored_jobs(conn, {"include_titles": ["software engineer"], "government": {}})

    status = conn.execute(
        "SELECT discovery_status FROM jobs WHERE url = ?",
        ("https://example.com/auditor",),
    ).fetchone()[0]
    assert result["accepted"] == 1
    assert result["rejected"] == 0
    assert status == "accepted"


def test_government_discovery_can_be_disabled(monkeypatch):
    monkeypatch.setattr(government.config, "load_search_config", lambda: {"government": {"enabled": False}})

    result = government.run_government_discovery(workers=1)

    assert result["skipped"] == "disabled"
    assert result["found"] == 0
