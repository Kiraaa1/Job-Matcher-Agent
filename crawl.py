"""Firecrawl-powered crawling for Seek.com.au.

Two-stage scrape:
  1. Scrape the search results page once and pull out the individual job-listing
     URLs (Seek uses paths of the form ``/job/<id>``).
  2. Scrape each job page to grab its full description, then assemble a
     normalised record for downstream scoring.

The module also handles persistent deduplication via ``seen_jobs.json`` so the
same Seek listing is never processed across runs.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urljoin, urlparse

from firecrawl import Firecrawl


log = logging.getLogger(__name__)


SEEK_BASE = "https://www.seek.com.au"
# Seek individual listings live at /job/<numeric id>, sometimes with a trailing
# slug or query string. This regex captures the numeric id portion.
JOB_PATH_RE = re.compile(r"/job/(\d+)")


@dataclass
class JobListing:
    """Normalised representation of a Seek job listing."""

    job_id: str
    url: str
    title: str = ""
    company: str = ""
    location: str = ""
    salary: str = ""
    date_posted: str = ""
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CrawlResult:
    """Container returned by :func:`crawl_jobs`."""

    jobs: list[JobListing] = field(default_factory=list)
    failures: list[dict[str, str]] = field(default_factory=list)


def load_seen_ids(path: Path) -> set[str]:
    """Read previously processed job ids from disk. Returns empty set if missing
    or malformed (we never want a broken cache to crash a run)."""
    if not path.exists():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return {str(x) for x in data}
        if isinstance(data, dict) and "ids" in data:
            return {str(x) for x in data["ids"]}
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("Could not parse %s (%s); starting with empty seen set.", path, exc)
    return set()


def save_seen_ids(path: Path, ids: Iterable[str]) -> None:
    """Persist the union of all-time seen job ids to disk."""
    path.parent.mkdir(parents=True, exist_ok=True)
    sorted_ids = sorted(set(ids))
    path.write_text(json.dumps({"ids": sorted_ids}, indent=2), encoding="utf-8")


def _extract_job_id(url: str) -> str | None:
    match = JOB_PATH_RE.search(url)
    return match.group(1) if match else None


def _normalise_job_url(url: str) -> str:
    """Strip query/fragment and ensure a stable, absolute Seek URL."""
    if url.startswith("/"):
        url = urljoin(SEEK_BASE, url)
    parsed = urlparse(url)
    path = parsed.path
    # Some Seek links include tracking params; we drop them so the same job
    # always maps to the same canonical URL.
    return f"{parsed.scheme}://{parsed.netloc}{path}"


def _collect_links_from_document(doc: Any) -> list[str]:
    """Firecrawl returns either a Pydantic Document (v2) or a plain dict
    depending on version. Normalise both into a flat list of URL strings."""
    links: list[str] = []
    raw_links = getattr(doc, "links", None)
    if raw_links is None and isinstance(doc, dict):
        raw_links = doc.get("links")
    if not raw_links:
        return links
    for entry in raw_links:
        if isinstance(entry, str):
            links.append(entry)
        elif isinstance(entry, dict):
            for key in ("url", "href"):
                if entry.get(key):
                    links.append(entry[key])
                    break
    return links


def _document_markdown(doc: Any) -> str:
    md = getattr(doc, "markdown", None)
    if md is None and isinstance(doc, dict):
        md = doc.get("markdown")
    return md or ""


def discover_job_urls(client: Firecrawl, search_url: str) -> list[str]:
    """Scrape the Seek search page and return canonical job-listing URLs."""
    log.info("Scraping Seek search page: %s", search_url)
    doc = client.scrape(search_url, formats=["markdown", "links"])

    candidate_urls: set[str] = set()

    # 1. Use the explicit links format if present.
    for link in _collect_links_from_document(doc):
        if JOB_PATH_RE.search(link):
            candidate_urls.add(_normalise_job_url(link))

    # 2. As a fallback, scan the rendered markdown for /job/<id> paths. Seek
    #    occasionally renders job tiles whose anchors do not surface cleanly in
    #    the links array.
    markdown = _document_markdown(doc)
    for match in JOB_PATH_RE.finditer(markdown):
        candidate_urls.add(_normalise_job_url(urljoin(SEEK_BASE, match.group(0))))

    urls = sorted(candidate_urls)
    log.info("Found %d candidate job URLs on search page.", len(urls))
    return urls


# ---------------------------------------------------------------------------
# Per-listing extraction helpers.
# ---------------------------------------------------------------------------


def _first_match(pattern: str, text: str, flags: int = re.IGNORECASE) -> str:
    m = re.search(pattern, text, flags)
    return m.group(1).strip() if m else ""


def _extract_company_from_header(markdown: str) -> str:
    """Seek renders the company as the first non-empty plain-text line
    immediately after the job-title H1, e.g.::

        # AI Solutions Architect

        AVANADE ASIA PTE LTD

        3.5[22 reviews]

    We walk the lines after the H1, skip blanks and rating lines, and unwrap
    Markdown link syntax so ``[Acme](https://...)`` becomes ``Acme``.
    """
    lines = markdown.splitlines()
    seen_h1 = False
    rating_re = re.compile(r"^\s*[\d.]+\s*\[?\s*\d*\s*(reviews?)?\s*\]?\s*$", re.IGNORECASE)
    md_link_re = re.compile(r"^\[([^\]]+)\]\([^)]+\)\s*$")

    for raw in lines:
        line = raw.strip()
        if not seen_h1:
            if line.startswith("# "):
                seen_h1 = True
            continue
        if not line:
            continue
        # Skip rating lines like "3.5[22 reviews]" or section headers.
        if rating_re.match(line):
            continue
        if line.startswith(("#", "*", "-", ">")) or line.lower().startswith("posted"):
            continue
        # Unwrap [text](url) link syntax.
        m = md_link_re.match(line)
        if m:
            line = m.group(1).strip()
        # Strip leftover markdown emphasis.
        line = re.sub(r"^[\*_]+|[\*_]+$", "", line).strip()
        if line:
            return line
    return ""


def _parse_listing_markdown(markdown: str) -> dict[str, str]:
    """Pull title/company/location/salary/date out of Seek's rendered markdown.

    Seek's HTML is React-rendered; Firecrawl's markdown conversion produces a
    fairly consistent header layout but we keep these heuristics defensive so a
    layout tweak does not crash the whole pipeline - we'd rather log a blank
    field and keep going.
    """
    info: dict[str, str] = {}

    info["title"] = _first_match(r"^#\s+(.+)$", markdown, re.MULTILINE)
    info["company"] = _extract_company_from_header(markdown)

    info["location"] = (
        _first_match(r"\*\*Location\*\*[:\s]+(.+)", markdown)
        or _first_match(r"Location[:\s]+(.+)$", markdown, re.MULTILINE | re.IGNORECASE)
    )

    info["salary"] = (
        _first_match(r"\*\*(?:Salary|Pay|Remuneration)\*\*[:\s]+(.+)", markdown)
        or _first_match(r"(\$[\d,]+(?:\s*-\s*\$[\d,]+)?(?:\s*(?:per|/)\s*\w+)?)", markdown)
    )

    info["date_posted"] = (
        _first_match(r"Posted\s+(.+?)(?:\.|\n|$)", markdown)
        or _first_match(r"(\d+\s+(?:day|hour|minute)s?\s+ago)", markdown)
    )

    return {k: v for k, v in info.items() if v}


def scrape_job(client: Firecrawl, url: str) -> JobListing:
    """Scrape a single Seek job page into a :class:`JobListing`.

    Raises whatever Firecrawl raises on failure; callers are expected to wrap
    this in a try/except so one bad listing doesn't sink the run.
    """
    job_id = _extract_job_id(url) or url
    doc = client.scrape(url, formats=["markdown"])
    markdown = _document_markdown(doc)
    if not markdown:
        raise RuntimeError(f"Firecrawl returned no markdown for {url}")

    parsed = _parse_listing_markdown(markdown)
    return JobListing(
        job_id=job_id,
        url=url,
        title=parsed.get("title", ""),
        company=parsed.get("company", ""),
        location=parsed.get("location", ""),
        salary=parsed.get("salary", ""),
        date_posted=parsed.get("date_posted", ""),
        description=markdown,
    )


# ---------------------------------------------------------------------------
# High-level entry point.
# ---------------------------------------------------------------------------


def crawl_jobs(
    api_key: str,
    search_url: str,
    seen_ids: set[str],
    max_jobs: int | None = None,
) -> CrawlResult:
    """End-to-end crawl: discover URLs, filter, scrape each, return results.

    ``seen_ids`` is read-only here; the caller is responsible for persisting
    the updated set after the run so that partial failures still get retried
    on the next run.
    """
    result = CrawlResult()
    client = Firecrawl(api_key=api_key)

    try:
        urls = discover_job_urls(client, search_url)
    except Exception as exc:  # noqa: BLE001 - we log everything from Firecrawl
        log.exception("Failed to scrape Seek search page: %s", exc)
        result.failures.append({"url": search_url, "error": str(exc), "stage": "search"})
        return result

    new_urls: list[str] = []
    for url in urls:
        job_id = _extract_job_id(url)
        if not job_id:
            continue
        if job_id in seen_ids:
            continue
        new_urls.append(url)

    if max_jobs and max_jobs > 0:
        new_urls = new_urls[:max_jobs]

    log.info("Scraping %d new job listings (after dedup).", len(new_urls))

    for url in new_urls:
        try:
            job = scrape_job(client, url)
            if not job.description.strip():
                raise RuntimeError("empty description")
            result.jobs.append(job)
        except Exception as exc:  # noqa: BLE001 - per-listing failures must not crash the run
            log.warning("Skipping %s: %s", url, exc)
            result.failures.append({"url": url, "error": str(exc), "stage": "listing"})

    return result
