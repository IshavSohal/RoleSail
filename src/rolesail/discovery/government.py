"""Canadian government job discovery.

Federal, provincial, territorial, and municipal openings are read from the
official public listing for each government. A single portal already includes
every department or ministry that advertises there, so sources are governments
rather than individual organizations.

These boards use public-sector titles (auditor, paramedic, policy analyst,
IT classification, and so on). They are kept even when the user's technology
title allowlist would reject them, unless ``government.title_filter`` is set.
Location filtering still applies. Open competitions are often posted for
longer than the normal seven-day window, so a source date older than that
window is not stored as ``posted_at``; the listing is still saved because it
is currently advertised.
"""

from __future__ import annotations

import email.utils
import http.cookiejar
import json
import logging
import re
import sqlite3
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from html import unescape

import yaml
from bs4 import BeautifulSoup

from rolesail import config
from rolesail.config import CONFIG_DIR
from rolesail.database import get_connection, init_db, is_job_within_retention_window
from rolesail.discovery.bigtech import _fetch_successfactors_jobs
from rolesail.discovery.filters import classify_title, reconcile_unscored_jobs
from rolesail.discovery.shared import _http_request

log = logging.getLogger(__name__)

SITEMAP_NS = {"sm": "http://www.google.com/schemas/sitemap/0.9"}
_CANADA_PROBE = {
    "allowed_countries": ["Canada"],
    "accept_unknown_locations": False,
    "accept_remote_anywhere": False,
    "location_accept": [],
    "location_reject_non_remote": [],
}
_PROVINCE_CODES = ("AB", "BC", "MB", "NB", "NL", "NS", "NT", "NU", "ON", "PE", "QC", "SK", "YT")
_MONTHS = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}


def load_government_sources() -> dict:
    """Load the shipped Canadian government source registry."""
    path = CONFIG_DIR / "government_sources.yaml"
    if not path.exists():
        log.warning("government_sources.yaml not found at %s", path)
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return data.get("sources") or {}


def qualify_location(location: str | None, fallback: str | None) -> str:
    """Append the source jurisdiction when a location would not read as Canadian."""
    text = (location or "").strip(" ,")
    fallback = (fallback or "Canada").strip()
    if not text:
        return fallback
    if config.location_is_allowed(text, _CANADA_PROBE):
        return text
    if fallback.casefold() in text.casefold():
        return text
    return f"{text}, {fallback}"


def parse_posted_date(value: str | None) -> str | None:
    """Normalize a source date to YYYY-MM-DD."""
    text = (value or "").strip()
    if not text:
        return None
    iso = re.search(r"\b(\d{4})-(\d{2})-(\d{2})", text)
    if iso:
        return f"{iso.group(1)}-{iso.group(2)}-{iso.group(3)}"
    slash = re.search(r"\b(\d{4})/(\d{2})/(\d{2})", text)
    if slash:
        return f"{slash.group(1)}-{slash.group(2)}-{slash.group(3)}"
    month_first = re.search(r"\b(\d{1,2})/(\d{1,2})/(\d{4})", text)
    if month_first:
        month, day, year = (int(part) for part in month_first.groups())
        if 1 <= month <= 12 and 1 <= day <= 31:
            return f"{year:04d}-{month:02d}-{day:02d}"
        return None
    named = re.search(r"\b([A-Za-z]+)\s+(\d{1,2}),\s+(\d{4})", text)
    if named:
        month = _MONTHS.get(named.group(1).casefold()[:3])
        day, year = int(named.group(2)), int(named.group(3))
        if month and 1 <= day <= 31:
            return f"{year:04d}-{month:02d}-{day:02d}"
    try:
        parsed = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError):
        parsed = None
    if parsed is not None:
        return parsed.date().isoformat()
    return None


def _stored_posted_at(posted_at: str | None, now: str) -> str | None:
    """Keep a source date only when it still falls inside job retention."""
    if posted_at and is_job_within_retention_window(posted_at, reference_at=now):
        return posted_at
    return None


def _lines(value: str) -> list[str]:
    return [line.strip() for line in value.splitlines() if line.strip()]


def parse_gc_jobs_html(html: str) -> list[dict]:
    """Parse one GC Jobs public-search results fragment."""
    soup = BeautifulSoup(html, "html.parser")
    jobs = []
    for card in soup.select("li.searchResult"):
        link = card.select_one("a[href*='page1800']")
        if not link or not link.get("href"):
            continue
        title = link.get_text(" ", strip=True)
        url = urllib.parse.urljoin(
            "https://emploisfp-psjobs.cfp-psc.gc.ca",
            link["href"],
        )
        cells = [_lines(cell.get_text("\n", strip=True)) for cell in card.select(".tableCell")]
        meta = cells[0] if cells else []
        closing = next((line for line in meta if line.lower().startswith("closing date")), "")
        details = [line for line in meta if line != closing]
        location = details[-1] if details else ""
        department = details[0] if len(details) > 1 else ""
        if department == location:
            department = ""
        extra = cells[1] if len(cells) > 1 else []
        salary = next((line for line in extra if "$" in line), None)
        summary = "\n".join(part for part in (department, closing, salary) if part)
        jobs.append(
            {
                "title": title,
                "company": department or None,
                "location": location,
                "url": url,
                "salary": salary,
                "description": summary,
                "posted_at": None,
                "application_url": url,
            }
        )
    return jobs


def parse_hrsmart_html(html: str, base_url: str) -> list[dict]:
    """Parse an HR Smart public-service results table."""
    soup = BeautifulSoup(html, "html.parser")
    table = soup.select_one("#jobSearchResultsGrid_table") or soup.select_one("table.datatable")
    if table is None:
        return []
    headers = [header.get_text(" ", strip=True).casefold() for header in table.select("thead th")]

    def column(cells: list, *names: str, index: int) -> str:
        for name in names:
            if name in headers:
                position = headers.index(name)
                if position < len(cells):
                    return cells[position].get_text(" ", strip=True)
        if index < len(cells):
            return cells[index].get_text(" ", strip=True)
        return ""

    jobs = []
    for row in table.select("tbody tr"):
        cells = row.find_all("td")
        link = row.select_one("a[href*='/Posting/view/']")
        if not link or not link.get("href"):
            continue
        jobs.append(
            {
                "title": link.get_text(" ", strip=True),
                "company": column(cells, "ministry/organization", "department", "organization", index=0),
                "location": column(cells, "location", index=5),
                "url": urllib.parse.urljoin(base_url, link["href"]),
                "salary": None,
                "description": "",
                "posted_at": parse_posted_date(column(cells, "date opened", index=6)),
                "application_url": urllib.parse.urljoin(base_url, link["href"]),
            }
        )
    return jobs


def parse_successfactors_rows(html: str, base_url: str) -> tuple[list[dict], int | None]:
    """Parse a SuccessFactors results table. Returns jobs and the reported total."""
    soup = BeautifulSoup(html, "html.parser")
    jobs: dict[str, dict] = {}
    for row in soup.select("tr.data-row"):
        link = row.select_one("a.jobTitle-link")
        location = row.select_one(".jobLocation")
        posted = row.select_one(".jobDate")
        if not link or not link.get("href"):
            continue
        url = urllib.parse.urljoin(base_url, link["href"])
        jobs[url] = {
            "title": link.get_text(" ", strip=True),
            "company": None,
            "location": location.get_text(" ", strip=True) if location else "",
            "url": url,
            "salary": None,
            "description": "",
            "posted_at": parse_posted_date(posted.get_text(" ", strip=True) if posted else None),
            "application_url": url,
        }
    total_match = re.search(r"of <b>(\d+)", html)
    total = int(total_match.group(1)) if total_match else None
    return list(jobs.values()), total


def parse_successfactors_tiles(html: str, base_url: str) -> tuple[list[dict], int | None]:
    """Parse a SuccessFactors tile search, ignoring the duplicate mobile copies."""
    soup = BeautifulSoup(html, "html.parser")
    jobs: dict[str, dict] = {}
    for tile in soup.select("li.job-tile"):
        desktop = tile.select_one(".sub-section-desktop") or tile
        link = desktop.select_one("a.jobTitle-link")
        if not link or not link.get("href"):
            continue
        url = urllib.parse.urljoin(base_url, link["href"])
        department = desktop.select_one("[id$='section-department-value']")
        posted = desktop.select_one("[id$='section-date-value']")
        location = desktop.select_one(".jobLocation")
        stream = department.get_text(" ", strip=True) if department else ""
        jobs[url] = {
            "title": link.get_text(" ", strip=True),
            "company": None,
            "location": location.get_text(" ", strip=True) if location else "",
            "url": url,
            "salary": None,
            "description": stream,
            "posted_at": parse_posted_date(posted.get_text(" ", strip=True) if posted else None),
            "application_url": url,
        }
    total_match = re.search(r'jobRecordsFound:\s*parseInt\("(\d+)"\)', html)
    total = int(total_match.group(1)) if total_match else None
    return list(jobs.values()), total


def sitemap_job_title(url: str, city: str | None = None) -> str:
    """Turn a SuccessFactors job slug into a readable title."""
    path = urllib.parse.unquote(urllib.parse.urlparse(url).path)
    match = re.search(r"/job/([^/]+)/", path)
    slug = match.group(1) if match else path.rstrip("/").rsplit("/", 1)[-1]
    text = re.sub(r"\s+", " ", slug.replace("-", " ")).strip()
    if city and text.casefold().startswith(city.casefold() + " "):
        text = text[len(city) + 1 :]
    province = text.rsplit(" ", 1)[-1]
    if province in _PROVINCE_CODES and " " in text:
        text = text[: -(len(province) + 1)].strip()
    return text


def parse_successfactors_sitemap(xml_bytes: bytes, city: str | None = None) -> list[dict]:
    """Parse SuccessFactors sitemap job URLs."""
    root = ET.fromstring(xml_bytes)
    jobs = []
    for node in root.findall(".//sm:loc", SITEMAP_NS):
        url = (node.text or "").strip()
        if "/job/" not in url:
            continue
        jobs.append(
            {
                "title": sitemap_job_title(url, city),
                "company": None,
                "location": "",
                "url": url,
                "salary": None,
                "description": "",
                "posted_at": None,
                "application_url": url,
            }
        )
    return jobs


def parse_rss_jobs(xml_bytes: bytes, parser: str) -> list[dict]:
    """Parse CivicJobs or Manitoba RSS items."""
    root = ET.fromstring(xml_bytes)
    jobs = []
    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or item.findtext("guid") or "").strip()
        if not title or not link:
            continue
        description = unescape(item.findtext("description") or "")
        posted_at = parse_posted_date(item.findtext("pubDate"))
        if parser == "manitoba":
            jobs.append(_manitoba_job(title, link, description, posted_at))
        elif parser == "civicjobs":
            jobs.append(_civicjobs_job(title, link, description, posted_at))
        else:
            jobs.append(
                {
                    "title": title,
                    "company": None,
                    "location": "",
                    "url": link,
                    "salary": None,
                    "description": BeautifulSoup(description, "html.parser").get_text("\n", strip=True),
                    "posted_at": posted_at,
                    "application_url": link,
                }
            )
    return jobs


def _labeled_value(text: str, label: str) -> str:
    match = re.search(rf"{re.escape(label)}\s*:\s*(.+)", text, re.IGNORECASE)
    return match.group(1).strip() if match else ""


def _manitoba_job(title: str, link: str, description: str, posted_at: str | None) -> dict:
    text = BeautifulSoup(description, "html.parser").get_text("\n", strip=True)
    department = _labeled_value(text, "Department")
    location = _labeled_value(text, "Location(s)")
    salary = _labeled_value(text, "Salary(s)")
    posted = parse_posted_date(_labeled_value(text, "Posted Date")) or posted_at
    return {
        "title": title,
        "company": department or None,
        "location": location,
        "url": unescape(link),
        "salary": salary or None,
        "description": text,
        "posted_at": posted,
        "application_url": unescape(link),
    }


def _civicjobs_job(title: str, link: str, description: str, posted_at: str | None) -> dict:
    match = re.match(r"^(?P<title>.+?) - (?P<employer>.+?) \((?P<location>[^)]+)\)\s*$", title)
    if match:
        job_title = match.group("title").strip()
        employer = match.group("employer").strip()
        location = match.group("location").strip()
    else:
        job_title, employer, location = title, "", ""
    return {
        "title": job_title,
        "company": employer or None,
        "location": location,
        "url": link,
        "salary": None,
        "description": BeautifulSoup(description, "html.parser").get_text("\n", strip=True),
        "posted_at": posted_at,
        "application_url": link,
    }


def parse_oracle_jobs(payload: dict, public_base: str, site_number: str) -> tuple[list[dict], int]:
    """Parse one Oracle Candidate Experience requisition page."""
    item = (payload.get("items") or [{}])[0]
    total = int(item.get("TotalJobsCount") or 0)
    jobs = []
    for requisition in item.get("requisitionList") or []:
        job_id = requisition.get("Id")
        title = requisition.get("Title")
        if not job_id or not title:
            continue
        url = f"{public_base.rstrip('/')}/en/sites/{site_number}/job/{job_id}"
        jobs.append(
            {
                "title": str(title).strip(),
                "company": requisition.get("BusinessUnit") or requisition.get("Organization"),
                "location": requisition.get("PrimaryLocation") or "",
                "url": url,
                "salary": None,
                "description": requisition.get("ShortDescriptionStr") or "",
                "posted_at": parse_posted_date(requisition.get("PostedDate")),
                "application_url": url,
            }
        )
    return jobs, total


def parse_quebec_jobs(payload: dict, job_url: str) -> tuple[list[dict], int]:
    """Parse the Quebec public-service search response."""
    meta = payload.get("meta") or {}
    total = int(meta.get("filtered_hits") or 0)
    jobs = []
    for posting in payload.get("items") or []:
        posting_id = posting.get("ide_affch")
        title = posting.get("titre")
        if not posting_id or not title:
            continue
        regions = posting.get("regn_admin") or []
        location = ", ".join(
            region.get("name", "") for region in regions if isinstance(region, dict) and region.get("name")
        )
        offers = posting.get("type_offers") or []
        posted_at = None
        if offers and isinstance(offers[0], dict):
            posted_at = parse_posted_date(offers[0].get("startDate"))
        url = job_url.format(id=posting_id)
        jobs.append(
            {
                "title": str(title).strip(),
                "company": posting.get("employeur") or posting.get("division"),
                "location": location,
                "url": url,
                "salary": None,
                "description": posting.get("division") or "",
                "posted_at": posted_at,
                "application_url": url,
            }
        )
    return jobs, total


def parse_nl_jobs(payload: list, job_url: str) -> list[dict]:
    """Parse Newfoundland and Labrador public competitions."""
    jobs = []
    for competition in payload:
        if competition.get("isCancelled") or competition.get("isInternal"):
            continue
        competition_id = competition.get("id")
        title = competition.get("jobTitle")
        if not competition_id or not title:
            continue
        locations = [
            place.get("locationName", "")
            for place in competition.get("locations") or []
            if isinstance(place, dict) and place.get("locationName")
        ]
        url = job_url.format(id=competition_id)
        jobs.append(
            {
                "title": str(title).strip(),
                "company": (competition.get("parentEmployer") or competition.get("employer") or "").strip() or None,
                "location": ", ".join(locations),
                "url": url,
                "salary": competition.get("salary") or None,
                "description": (competition.get("employer") or "").strip(),
                "posted_at": parse_posted_date(competition.get("statusChangeDate")),
                "application_url": url,
            }
        )
    return jobs


def parse_nb_competitions(html: str) -> list[dict]:
    """Parse New Brunswick's open-competition table.

    The province opens a competition through an in-page postback, so the stored
    URL identifies the competition number on the public list.
    """
    soup = BeautifulSoup(html, "html.parser")
    jobs = []
    for row in soup.select("tr.Body_TxT_Black"):
        cells = row.find_all("td")
        if len(cells) < 5:
            continue
        title = cells[0].get_text(" ", strip=True)
        number = cells[1].get_text(" ", strip=True)
        department = cells[2].get_text(" ", strip=True)
        location = cells[3].get_text(" ", strip=True)
        closing = cells[4].get_text(" ", strip=True)
        if not title or not number:
            continue
        url = "https://ere.gnb.ca/competition.aspx?" + urllib.parse.urlencode(
            {
                "strType": "o",
                "competition": number,
            }
        )
        jobs.append(
            {
                "title": title,
                "company": department or None,
                "location": location,
                "url": url,
                "salary": None,
                "description": f"Competition {number}. Closing date: {closing}".strip(),
                "posted_at": None,
                "application_url": url,
            }
        )
    return jobs


def parse_anchor_rows(html: str, source: dict) -> list[dict]:
    """Parse job anchors whose details live on the same table row."""
    soup = BeautifulSoup(html, "html.parser")
    jobs = []
    seen: set[str] = set()
    for anchor in soup.select(source.get("item_selector") or "a.job-title"):
        href = anchor.get("href")
        title = anchor.get_text(" ", strip=True)
        if not href or not title or href in seen:
            continue
        seen.add(href)
        url = urllib.parse.urljoin(source.get("url") or "", href)
        row = anchor.find_parent("tr")
        posted_at = None
        if row is not None and source.get("date_selector"):
            date_node = row.select_one(source["date_selector"])
            posted_at = parse_posted_date(date_node.get_text(" ", strip=True) if date_node else None)
        category = ""
        if source.get("category_attr"):
            category = anchor.get(source["category_attr"]) or ""
        jobs.append(
            {
                "title": title,
                "company": None,
                "location": "",
                "url": url,
                "salary": None,
                "description": category,
                "posted_at": posted_at,
                "application_url": url,
            }
        )
    return jobs


def _get_text(url: str, headers: dict | None = None) -> str:
    request_headers = {"Accept": "text/html"}
    request_headers.update(headers or {})
    return _http_request(url, headers=request_headers).decode("utf-8", "replace")


def _search_pages(source: dict, parser) -> list[dict]:
    base_url = str(source["base_url"]).rstrip("/")
    path = source.get("search_path") or "/search/"
    page_size = max(1, int(source.get("page_size", 25)))
    max_pages = max(1, int(source.get("max_pages", 10)))
    found: dict[str, dict] = {}
    for page in range(max_pages):
        params = {
            "createNewAlert": "false",
            "q": "",
            "locationsearch": "",
            "startrow": str(page * page_size),
        }
        html = _get_text(f"{base_url}{path}?{urllib.parse.urlencode(params)}")
        rows, total = parser(html, base_url)
        before = len(found)
        for job in rows:
            found[job["url"]] = job
        if not rows or len(found) == before:
            break
        if total is not None and len(found) >= total:
            break
        if len(rows) < page_size:
            break
    return list(found.values())


def fetch_gc_jobs(source: dict) -> list[dict]:
    """Fetch every GC Jobs advertisement currently open to the public."""
    base = source["url"]
    cookies = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookies))
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "text/html,application/json,*/*",
    }

    def get(url: str) -> str:
        request = urllib.request.Request(url, headers=headers)
        with opener.open(request, timeout=40) as response:
            return response.read().decode("utf-8", "replace")

    get(base)
    get(base + "&ajaxSetInternalAccess=1")
    first = get(base + "&isSecondPartOfPage=1&isInitialNetworkCheck=1")
    if "Lost Connection" in first or "Radware Captcha" in first:
        raise RuntimeError("GC Jobs did not return the public search results")

    seen: set[str] = set()
    jobs: list[dict] = []

    def absorb(html: str) -> int:
        added = 0
        for job in parse_gc_jobs_html(html):
            if job["url"] in seen:
                continue
            seen.add(job["url"])
            jobs.append(job)
            added += 1
        return added

    absorb(first)
    for page in range(2, max(2, int(source.get("max_pages", 40))) + 1):
        html = get(base + f"&requestedPage={page}&fromPage=1&tab=1&log=false&isSecondPartOfPage=1")
        if absorb(html) == 0:
            break
    return jobs


def fetch_hrsmart(source: dict) -> list[dict]:
    """Fetch an HR Smart view-all table, following page-size pagination."""
    base_url = str(source["base_url"]).rstrip("/")
    html = _get_text(source["url"])
    found = {job["url"]: job for job in parse_hrsmart_html(html, base_url)}
    total_match = re.search(r"Displaying\s+\d+\s+-\s+\d+\s+of\s+(\d+)", html)
    total = int(total_match.group(1)) if total_match else len(found)
    page_size = 100
    max_pages = max(1, int(source.get("max_pages", 5)))
    page = 2
    while len(found) < total and page <= max_pages:
        url = (
            f"{base_url}/hr/ats/JobSearch/viewAll/"
            f"jobSearchPaginationExternal_pageSize:{page_size}/"
            f"jobSearchPaginationExternal_page:{page}"
        )
        html = _get_text(url)
        before = len(found)
        for job in parse_hrsmart_html(html, base_url):
            found[job["url"]] = job
        if len(found) == before:
            break
        page += 1
    return list(found.values())


def fetch_successfactors_search(source: dict) -> list[dict]:
    """Fetch an unfiltered SuccessFactors keyword search, which lists the board."""
    return _search_pages(source, parse_successfactors_rows)


def fetch_successfactors_tiles(source: dict) -> list[dict]:
    """Fetch a SuccessFactors tile search."""
    return _search_pages(source, parse_successfactors_tiles)


def fetch_successfactors_category(source: dict) -> list[dict]:
    """Fetch a SuccessFactors category that already contains every opening."""
    raw_jobs = _fetch_successfactors_jobs(source, [])
    jobs = []
    for job in raw_jobs:
        jobs.append(
            {
                "title": job.get("title"),
                "company": None,
                "location": job.get("location") or "",
                "url": job.get("url"),
                "salary": None,
                "description": job.get("content") or "",
                "posted_at": job.get("posted_at"),
                "application_url": job.get("application_url") or job.get("url"),
            }
        )
    return jobs


def fetch_successfactors_sitemap(source: dict) -> list[dict]:
    """Fetch the SuccessFactors sitemap of current job URLs."""
    body = _http_request(source["url"], headers={"Accept": "application/xml,text/xml"})
    return parse_successfactors_sitemap(body, source.get("city"))


def fetch_rss(source: dict) -> list[dict]:
    """Fetch a government RSS or Atom-like RSS feed."""
    body = _http_request(source["url"], headers={"Accept": "application/rss+xml, application/xml, text/xml"})
    return parse_rss_jobs(body, source.get("rss_parser") or "")


def fetch_oracle(source: dict) -> list[dict]:
    """Fetch Oracle Candidate Experience requisitions for one career site."""
    page_size = max(1, int(source.get("page_size", 25)))
    max_pages = max(1, int(source.get("max_pages", 10)))
    found: dict[str, dict] = {}
    total = None
    for page in range(max_pages):
        offset = page * page_size
        finder = (
            f"findReqs;siteNumber={source['site_number']},limit={page_size},offset={offset},sortBy=POSTING_DATES_DESC"
        )
        # The finder value uses Oracle's semicolon syntax and must not be
        # percent-encoded as a normal query parameter.
        query = urllib.parse.urlencode(
            {
                "onlyData": "true",
                "expand": "requisitionList.secondaryLocations",
            }
        )
        url = (
            f"{str(source['api_base']).rstrip('/')}"
            "/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
            f"?{query}&finder={finder}"
        )
        payload = json.loads(_http_request(url, headers={"Accept": "application/json"}).decode("utf-8"))
        rows, total = parse_oracle_jobs(payload, source["public_base"], source["site_number"])
        if not rows:
            break
        for job in rows:
            found[job["url"]] = job
        if total and len(found) >= total:
            break
    return list(found.values())


def fetch_quebec(source: dict) -> list[dict]:
    """Fetch every Quebec public-service posting from the official search API."""
    found: dict[str, dict] = {}
    total = None
    for page in range(1, max(2, int(source.get("max_pages", 10))) + 1):
        body = {
            "sort": {"type": "DATE"},
            "langue": "en",
            "tokenLS": "",
            "page": page,
            "filter": {
                "inputSearch": "",
                "address": "",
                "localisation": {"longitude": "", "latitude": "", "distance": 20},
                "jobComplexity": [],
                "adminRegion": [],
                "division": [],
                "jobCategories": [],
                "jobClasses": [],
                "jobDomain": [],
                "jobDuration": [],
                "offerType": [],
                "levelEducation": [],
                "studyDiscipline": [],
                "postedSince": "",
            },
        }
        payload = json.loads(
            _http_request(
                source["url"],
                data=json.dumps(body).encode("utf-8"),
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "Origin": "https://emplois.carrieres.gouv.qc.ca",
                    "Referer": "https://emplois.carrieres.gouv.qc.ca/plateforme-emploi",
                },
            ).decode("utf-8")
        )
        rows, total = parse_quebec_jobs(payload, source["job_url"])
        if not rows:
            break
        for job in rows:
            found[job["url"]] = job
        if total and len(found) >= total:
            break
    return list(found.values())


def fetch_nl(source: dict) -> list[dict]:
    """Fetch Newfoundland and Labrador public competitions."""
    payload = json.loads(
        _http_request(
            source["url"],
            headers={"Accept": "application/json"},
        ).decode("utf-8")
    )
    if not isinstance(payload, list):
        raise TypeError("Newfoundland competitions response was not a list")
    return parse_nl_jobs(payload, source["job_url"])


def fetch_nb(source: dict) -> list[dict]:
    """Fetch New Brunswick open competitions."""
    return parse_nb_competitions(_get_text(source["url"]))


def fetch_anchor_rows(source: dict) -> list[dict]:
    """Fetch a server-rendered HTML job table."""
    return parse_anchor_rows(_get_text(source["url"]), source)


FETCHERS = {
    "gc_jobs": fetch_gc_jobs,
    "hrsmart_table": fetch_hrsmart,
    "successfactors_search": fetch_successfactors_search,
    "successfactors_tiles": fetch_successfactors_tiles,
    "successfactors_category": fetch_successfactors_category,
    "successfactors_sitemap": fetch_successfactors_sitemap,
    "rss": fetch_rss,
    "oracle_ce": fetch_oracle,
    "quebec_jobs": fetch_quebec,
    "nl_competitions": fetch_nl,
    "nb_competitions": fetch_nb,
    "anchor_rows": fetch_anchor_rows,
}


def _government_settings(search_cfg: dict) -> dict:
    settings = search_cfg.get("government") or {}
    return settings if isinstance(settings, dict) else {}


def _empty_stats(sources: int = 0, skipped: str | None = None) -> dict:
    stats = {
        "found": 0,
        "kept": 0,
        "title_rejected": 0,
        "location_rejected": 0,
        "new": 0,
        "existing": 0,
        "errors": 0,
        "companies": sources,
    }
    if skipped:
        stats["skipped"] = skipped
    return stats


def _process_source(
    key: str,
    source: dict,
    search_cfg: dict,
    *,
    title_filter: bool,
    location_filter: bool,
) -> dict:
    """Fetch, qualify, and store one government source."""
    name = source.get("name") or key
    provider = source.get("provider")
    result = {
        "found": 0,
        "kept": 0,
        "title_rejected": 0,
        "location_rejected": 0,
        "new": 0,
        "existing": 0,
        "error": None,
    }
    fetcher = FETCHERS.get(provider)
    if fetcher is None:
        result["error"] = f"unsupported provider: {provider}"
        return result
    try:
        raw_jobs = fetcher(source)
    except Exception as exc:  # noqa: BLE001 - one portal must not abort the other sources.
        log.error("%s: government adapter error: %s", name, exc)
        result["error"] = str(exc)
        return result

    result["found"] = len(raw_jobs)
    now = datetime.now(UTC).isoformat()
    fallback = source.get("location") or "Canada"
    rows = []
    for job in raw_jobs:
        title = (job.get("title") or "").strip()
        url = job.get("url") or ""
        if not title or not url:
            continue
        if title_filter and not classify_title(title, search_cfg).accepted:
            result["title_rejected"] += 1
            continue
        location = qualify_location(job.get("location"), fallback)
        enforce_location = location_filter or config.location_filter_is_mandatory(search_cfg)
        if enforce_location and not config.location_is_allowed(location, search_cfg):
            result["location_rejected"] += 1
            continue
        description = (job.get("description") or "").strip()
        rows.append(
            (
                url,
                title,
                (job.get("company") or "").strip() or name,
                job.get("salary"),
                description[:500] or None,
                location,
                name,
                f"government_{provider}",
                now,
                _stored_posted_at(job.get("posted_at"), now),
                job.get("application_url") or url,
            )
        )

    result["kept"] = len(rows)
    conn = get_connection()
    for row in rows:
        try:
            conn.execute(
                "INSERT INTO jobs (url, title, company, salary, description, location, site, "
                "strategy, discovered_at, posted_at, application_url) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                row,
            )
            result["new"] += 1
        except sqlite3.IntegrityError:
            conn.execute(
                "UPDATE jobs SET posted_at = COALESCE(posted_at, ?), "
                "location = COALESCE(?, location), company = COALESCE(company, ?) "
                "WHERE url = ?",
                (row[9], row[5], row[2], row[0]),
            )
            result["existing"] += 1
    conn.commit()
    log.info(
        "%s: %d found, %d title-rejected, %d location-rejected, %d kept -> %d new, %d existing",
        name,
        result["found"],
        result["title_rejected"],
        result["location_rejected"],
        result["kept"],
        result["new"],
        result["existing"],
    )
    return result


def run_government_discovery(
    sources: dict | None = None,
    workers: int = 3,
) -> dict:
    """Discover Canadian government jobs from the configured public portals."""
    search_cfg = config.load_search_config()
    settings = _government_settings(search_cfg)
    if not settings.get("enabled", True):
        return _empty_stats(skipped="disabled")

    if sources is None:
        sources = load_government_sources()
    selected = {
        key: source for key, source in sources.items() if isinstance(source, dict) and source.get("enabled", True)
    }
    if not selected:
        log.warning("No Canadian government sources configured.")
        return _empty_stats()

    reconcile_unscored_jobs(init_db(), search_cfg)
    title_filter = bool(settings.get("title_filter", False))
    location_filter = bool(settings.get("location_filter", True))
    grand = _empty_stats(len(selected))

    def record(result: dict) -> None:
        for key in ("found", "kept", "title_rejected", "location_rejected", "new", "existing"):
            grand[key] += result.get(key, 0)
        if result.get("error"):
            grand["errors"] += 1

    keys = list(selected)
    if workers > 1 and len(keys) > 1:
        with ThreadPoolExecutor(max_workers=min(workers, len(keys))) as pool:
            futures = [
                pool.submit(
                    _process_source,
                    key,
                    selected[key],
                    search_cfg,
                    title_filter=title_filter,
                    location_filter=location_filter,
                )
                for key in keys
            ]
            for future in as_completed(futures):
                record(future.result())
    else:
        for key in keys:
            record(
                _process_source(
                    key,
                    selected[key],
                    search_cfg,
                    title_filter=title_filter,
                    location_filter=location_filter,
                )
            )
    return grand
