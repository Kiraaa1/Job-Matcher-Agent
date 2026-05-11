"""Preview the daily-digest email locally with fake data.

Usage:

    python preview_email.py                # writes previews + opens browser
    python preview_email.py --no-open      # just write files, no browser
    python preview_email.py --send         # build fakes + actually email them
                                           # (uses real SMTP from config.yaml)
    python preview_email.py --variant empty  # preview the no-jobs case
    python preview_email.py --variant fatal  # preview a fatal-error run

The script does not touch Firecrawl, OpenAI, or seen_jobs.json. It only
exercises the email rendering pipeline.
"""

from __future__ import annotations

import argparse
import logging
import sys
import webbrowser
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import yaml

from crawl import JobListing
from email_format import build_email_bodies
from generate import GeneratedDocuments
from main import RunSummary
from notify import EmailConfig, send_digest
from score import FitAssessment, ScoredJob
from usage import Pricing, UsageTracker


log = logging.getLogger("preview_email")


# ---------------------------------------------------------------------------
# Fake data builders
# ---------------------------------------------------------------------------


def _fake_response(prompt: int, cached: int, completion: int) -> SimpleNamespace:
    """Construct an object shaped like an OpenAI chat-completions response so
    UsageTracker.add_response works without modification."""
    return SimpleNamespace(usage=SimpleNamespace(
        prompt_tokens=prompt,
        completion_tokens=completion,
        prompt_tokens_details=SimpleNamespace(cached_tokens=cached),
        completion_tokens_details=SimpleNamespace(reasoning_tokens=0),
    ))


def _seed_tracker(tracker: UsageTracker, n_scored: int, n_top: int) -> None:
    for _ in range(n_scored):
        tracker.record("scoring", _fake_response(2400, 0, 350))
    for _ in range(n_top):
        tracker.record("resume", _fake_response(3200, 1100, 1400))
        tracker.record("cover_letter", _fake_response(3200, 2900, 600))


def _make_scored(job_id, title, company, score, location, salary, date_posted,
                 summary_text, strong, gaps, red_flags=None) -> ScoredJob:
    return ScoredJob(
        job=JobListing(
            job_id=str(job_id),
            url=f"https://au.seek.com/job/{job_id}",
            title=title,
            company=company,
            location=location,
            salary=salary,
            date_posted=date_posted,
            description=f"[mock description for {title} @ {company}]",
        ),
        assessment=FitAssessment(
            fit_score=score,
            strong_matches=strong,
            gaps=gaps,
            red_flags=red_flags or [],
            summary=summary_text,
        ),
    )


def _fake_doc(scored: ScoredJob, outputs_dir: Path, today: str) -> GeneratedDocuments:
    """Create placeholder resume + cover-letter files on disk so the email
    has real attachments to point to."""
    safe = (scored.job.company or "company").split()[0].replace("/", "_")
    title_part = scored.job.title.replace(" ", "_").replace("/", "_")[:40]
    stem = f"{today}_{safe}_{title_part}"
    outputs_dir.mkdir(parents=True, exist_ok=True)
    resume = outputs_dir / f"{stem}_resume.md"
    cover = outputs_dir / f"{stem}_cover_letter.md"
    resume.write_text(f"# {scored.job.title} — Resume\n\n[mock]\n", encoding="utf-8")
    cover.write_text(f"# {scored.job.title} — Cover Letter\n\n[mock]\n", encoding="utf-8")
    return GeneratedDocuments(
        job_id=scored.job.job_id, resume_path=resume, cover_letter_path=cover,
    )


def build_fake_summary(variant: str, outputs_dir: Path) -> RunSummary:
    """Build a RunSummary in one of three shapes for previewing."""
    started = datetime.now() - timedelta(minutes=2, seconds=14)
    finished = datetime.now()
    today = finished.strftime("%Y-%m-%d")

    summary = RunSummary(started_at=started, finished_at=finished)
    summary.usage = UsageTracker(pricing=Pricing())

    if variant == "empty":
        summary.discovered = 0
        return summary

    if variant == "fatal":
        summary.fatal_errors.append(
            "Firecrawl: 401 Unauthorized when scraping search page (check api key)."
        )
        summary.discovered = 0
        return summary

    # Default rich variant — multiple jobs, top 5 with docs.
    jobs = [
        _make_scored(
            91980674, "AI Solutions Architect", "Avanade", 92,
            "Sydney NSW", "$180k - $210k", "3d ago",
            "Strong fit. Candidate's enterprise RAG and MCP server work maps directly to "
            "the role's GenAI architecture remit, and AWS + Azure cross-cloud experience "
            "aligns with Avanade's Microsoft-first stack.",
            ["Production GenAI/RAG architecture", "AWS + Azure dual-cloud experience",
             "MCP server integration"],
            ["Limited large-enterprise scale (>$1B org) experience"],
        ),
        _make_scored(
            92005881, "Senior Backend Engineer - Video AI Engine", "Canva", 85,
            "Sydney NSW", "Not listed", "2d ago",
            "Strong backend + AWS profile aligns well with Canva's distributed systems "
            "needs. Some upskilling needed on video model inference and ML serving.",
            ["Python + distributed backend at scale", "AWS infrastructure depth",
             "Production LLM workflows"],
            ["No direct video AI / model inference experience"],
        ),
        _make_scored(
            91994952, "AI & Automation Engineer", "KPMG", 78,
            "Sydney NSW", "$140k - $170k", "3d ago",
            "Good Python + Azure + automation tooling match. Gap is in Microsoft Power "
            "Platform stack which is central to this role.",
            ["Python and TypeScript", "Azure AI services experience",
             "Automation platform breadth"],
            ["No Power Platform / Copilot Studio experience",
             "Hybrid (3 days office) — verify preference"],
            red_flags=["Professional services environment — different pace from product"],
        ),
        _make_scored(
            91990272, "Data Engineer", "Westpac", 70,
            "Sydney NSW", "$130k - $160k", "3d ago",
            "Python + SQL + cloud foundations are solid; missing Databricks and the "
            "Azure-native data tooling this role specifically asks for.",
            ["Strong Python + SQL fundamentals", "AWS data services exposure"],
            ["No Databricks experience", "No Azure Data Factory / Synapse exposure"],
        ),
        _make_scored(
            91984190, "Senior Software Engineer", "Atlassian", 68,
            "Sydney NSW", "Not listed", "3d ago",
            "Cloud + agile + IaC are matches; the role leans heavily on Java/Kotlin/Node "
            "OOP frameworks that the candidate's profile doesn't emphasise.",
            ["Cloud platform expertise (AWS)", "IaC + agile delivery experience"],
            ["Limited Java/Kotlin/C# experience"],
        ),
    ]
    # Two more lower-scoring ones to populate the "All Jobs Ranked" table.
    jobs.append(_make_scored(
        91988277, "Junior Python Developer", "Recruitment Co.", 42,
        "Sydney NSW", "$80k - $95k", "4d ago",
        "Junior role; candidate is over-levelled. Skills overlap but seniority mismatch.",
        ["Python core skills"],
        ["Significantly over-qualified for junior level"],
    ))
    jobs.append(_make_scored(
        91997869, "Devops Engineer", "Some Startup", 55,
        "Remote", "Not listed", "5d ago",
        "Cloud + IaC experience matches but the role is much more Kubernetes-heavy than "
        "the candidate's current focus.",
        ["AWS depth", "Terraform / Pulumi experience"],
        ["Limited Kubernetes production experience"],
    ))

    summary.scored = jobs
    summary.top_jobs = sorted(jobs, key=lambda s: s.fit_score, reverse=True)[:5]
    summary.discovered = len(jobs)
    summary.generated_docs = [_fake_doc(s, outputs_dir, today) for s in summary.top_jobs]

    # Add one non-fatal failure to show how it renders.
    summary.crawl_failures.append({
        "url": "https://au.seek.com/job/92002388",
        "error": "Firecrawl timeout after 30s",
        "stage": "listing",
    })

    _seed_tracker(summary.usage, n_scored=len(jobs), n_top=len(summary.top_jobs))
    return summary


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

    parser = argparse.ArgumentParser(description="Preview daily-digest email rendering")
    parser.add_argument(
        "--variant", choices=["rich", "empty", "fatal"], default="rich",
        help="Which fake scenario to render.",
    )
    parser.add_argument(
        "--out-dir", default="preview",
        help="Directory to write email_preview.{html,txt} into (default: ./preview).",
    )
    parser.add_argument("--no-open", action="store_true", help="Don't open the HTML in a browser.")
    parser.add_argument(
        "--send", action="store_true",
        help="Actually send the preview email via SMTP from config.yaml. Uses fake data.",
    )
    parser.add_argument(
        "--config", default="config.yaml",
        help="Path to config.yaml when using --send (default: ./config.yaml).",
    )
    args = parser.parse_args(argv)

    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    summary = build_fake_summary(args.variant, out_dir / "mock_outputs")
    today = (summary.finished_at or datetime.now()).strftime("%Y-%m-%d")
    plain, html = build_email_bodies(summary, today)

    html_path = out_dir / "email_preview.html"
    txt_path = out_dir / "email_preview.txt"
    html_path.write_text(html, encoding="utf-8")
    txt_path.write_text(plain, encoding="utf-8")

    log.info("Wrote HTML preview to %s", html_path)
    log.info("Wrote plain-text preview to %s", txt_path)

    if not args.no_open and not args.send:
        webbrowser.open(html_path.as_uri())

    if args.send:
        cfg_path = Path(args.config).resolve()
        if not cfg_path.exists():
            log.error("Config not found at %s — cannot send.", cfg_path)
            return 1
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        email_cfg = EmailConfig.from_dict((raw.get("email") or {}))

        attachments = []
        for docs in summary.generated_docs:
            attachments.append(docs.resume_path)
            attachments.append(docs.cover_letter_path)

        subject = f"[PREVIEW] Daily Digest {today} - {len(summary.top_jobs)} top match(es)"
        sent = send_digest(
            email_cfg, subject, plain,
            attachments=attachments, html_body=html,
        )
        log.info("send_digest returned %s", sent)
        return 0 if sent else 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
