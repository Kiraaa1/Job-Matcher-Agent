"""Seek Job Matcher - daily orchestrator.

Run via cron. Loads config + candidate profile, crawls Seek for new listings,
scores them, generates tailored resume + cover letter for the top N, writes a
daily report, and emails it out. The script always reaches the email step,
even when individual jobs fail along the way.
"""

from __future__ import annotations

import argparse
import logging
import sys
import traceback
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from crawl import CrawlResult, JobListing, crawl_jobs, load_seen_ids, save_seen_ids
from email_format import build_email_bodies
from generate import GeneratedDocuments, generate_documents
from notify import EmailConfig, send_digest
from score import ScoredJob, rank_jobs, score_jobs
from usage import Pricing, UsageTracker


log = logging.getLogger("seek_matcher")


@dataclass
class RunSummary:
    """Everything we need to render the daily report + email."""

    started_at: datetime
    finished_at: datetime | None = None
    crawl_failures: list[dict[str, str]] = field(default_factory=list)
    score_failures: list[dict[str, str]] = field(default_factory=list)
    generate_failures: list[dict[str, str]] = field(default_factory=list)
    fatal_errors: list[str] = field(default_factory=list)
    discovered: int = 0
    scored: list[ScoredJob] = field(default_factory=list)
    top_jobs: list[ScoredJob] = field(default_factory=list)
    generated_docs: list[GeneratedDocuments] = field(default_factory=list)
    usage: UsageTracker = field(default_factory=UsageTracker)


def _configure_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )


def _load_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"config file not found: {path}")
    with path.open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def _read_text(path: Path) -> str:
    if not path.exists():
        raise FileNotFoundError(f"required input missing: {path}")
    return path.read_text(encoding="utf-8")


def _resolve_path(base: Path, value: str) -> Path:
    p = Path(value)
    return p if p.is_absolute() else (base / p)


def _build_report(summary: RunSummary, today: str) -> str:
    """Render the daily_report.md content from the run summary."""
    lines: list[str] = []
    lines.append(f"# Seek Job Matcher - Daily Report ({today})")
    lines.append("")

    started = summary.started_at.strftime("%Y-%m-%d %H:%M:%S")
    finished = (summary.finished_at or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
    lines.append(f"- Run started: {started}")
    lines.append(f"- Run finished: {finished}")
    lines.append(f"- New job listings discovered: {summary.discovered}")
    lines.append(f"- Successfully scored: {len(summary.scored)}")
    lines.append(f"- Top jobs selected for tailoring: {len(summary.top_jobs)}")
    lines.append(f"- Tailored document sets written: {len(summary.generated_docs)}")
    lines.append("")

    if summary.fatal_errors:
        lines.append("## Fatal Errors")
        for err in summary.fatal_errors:
            lines.append(f"- {err}")
        lines.append("")

    if summary.scored:
        ranked = rank_jobs(summary.scored)
        lines.append("## Ranked Jobs")
        lines.append("")
        lines.append("| # | Title | Company | Score | Summary |")
        lines.append("| - | ----- | ------- | ----- | ------- |")
        for idx, item in enumerate(ranked, start=1):
            title = (item.job.title or "Unknown").replace("|", "/")
            company = (item.job.company or "Unknown").replace("|", "/")
            summary_text = (item.assessment.summary or "").replace("\n", " ").replace("|", "/")
            if len(summary_text) > 160:
                summary_text = summary_text[:157] + "..."
            lines.append(
                f"| {idx} | {title} | {company} | {item.assessment.fit_score} | {summary_text} |"
            )
        lines.append("")

    if summary.top_jobs:
        lines.append("## Top Job Breakdowns")
        lines.append("")
        for idx, item in enumerate(summary.top_jobs, start=1):
            job = item.job
            a = item.assessment
            lines.append(f"### {idx}. {job.title or 'Unknown'} - {job.company or 'Unknown'} (score: {a.fit_score})")
            lines.append("")
            if job.location:
                lines.append(f"- Location: {job.location}")
            if job.salary:
                lines.append(f"- Salary: {job.salary}")
            if job.date_posted:
                lines.append(f"- Posted: {job.date_posted}")
            lines.append(f"- URL: {job.url}")
            lines.append("")
            lines.append(f"**Summary:** {a.summary}")
            lines.append("")
            if a.strong_matches:
                lines.append("**Strong matches:**")
                for s in a.strong_matches:
                    lines.append(f"- {s}")
                lines.append("")
            if a.gaps:
                lines.append("**Gaps:**")
                for s in a.gaps:
                    lines.append(f"- {s}")
                lines.append("")
            if a.red_flags:
                lines.append("**Red flags:**")
                for s in a.red_flags:
                    lines.append(f"- {s}")
                lines.append("")

    if summary.usage.by_category:
        lines.append("## Token Usage & Cost")
        lines.append("")
        lines.append(summary.usage.to_markdown())
        lines.append("")

    all_failures = (
        [(f, "crawl") for f in summary.crawl_failures]
        + [(f, "score") for f in summary.score_failures]
        + [(f, "generate") for f in summary.generate_failures]
    )
    if all_failures:
        lines.append("## Failures")
        lines.append("")
        for fail, stage in all_failures:
            label = fail.get("title") or fail.get("url") or "?"
            lines.append(f"- ({stage}) {label}: {fail.get('error', 'unknown error')}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _do_run(config_path: Path) -> RunSummary:
    summary = RunSummary(started_at=datetime.now())

    project_root = config_path.parent.resolve()
    cfg = _load_config(config_path)
    summary.usage = UsageTracker(pricing=Pricing.from_dict(cfg.get("pricing")))

    seek_cfg = cfg.get("seek", {}) or {}
    firecrawl_cfg = cfg.get("firecrawl", {}) or {}
    openai_cfg = cfg.get("openai", {}) or {}
    paths_cfg = cfg.get("paths", {}) or {}

    search_url = seek_cfg.get("search_url")
    firecrawl_key = firecrawl_cfg.get("api_key")
    openai_key = openai_cfg.get("api_key")
    model = openai_cfg.get("model", "gpt-4o")
    top_n = int(cfg.get("top_n", 5))
    max_jobs_per_run = int(cfg.get("max_jobs_per_run", 0) or 0)

    inputs_dir = _resolve_path(project_root, paths_cfg.get("inputs_dir", "inputs"))
    outputs_dir = _resolve_path(project_root, paths_cfg.get("outputs_dir", "outputs"))
    seen_path = _resolve_path(project_root, paths_cfg.get("seen_jobs_file", "seen_jobs.json"))

    missing: list[str] = []
    if not search_url:
        missing.append("seek.search_url")
    if not firecrawl_key:
        missing.append("firecrawl.api_key")
    if not openai_key:
        missing.append("openai.api_key")
    if missing:
        raise RuntimeError("Missing required config keys: " + ", ".join(missing))

    base_resume = _read_text(inputs_dir / "resume.md")
    experience = _read_text(inputs_dir / "experience_summary.md")
    profile_markdown = base_resume.strip() + "\n\n---\n\n" + experience.strip()

    seen_ids = load_seen_ids(seen_path)
    log.info("Loaded %d previously-seen job ids.", len(seen_ids))

    # ----- Step 1: crawl -----
    crawl_result: CrawlResult
    try:
        crawl_result = crawl_jobs(
            api_key=firecrawl_key,
            search_url=search_url,
            seen_ids=seen_ids,
            max_jobs=max_jobs_per_run or None,
        )
    except Exception as exc:  # noqa: BLE001
        log.exception("Crawl step failed entirely: %s", exc)
        summary.fatal_errors.append(f"crawl: {exc}")
        crawl_result = CrawlResult()

    summary.crawl_failures.extend(crawl_result.failures)
    summary.discovered = len(crawl_result.jobs)

    # Persist seen ids immediately - jobs we managed to scrape should never be
    # retried, even if scoring blows up later.
    for job in crawl_result.jobs:
        seen_ids.add(job.job_id)
    try:
        save_seen_ids(seen_path, seen_ids)
    except OSError as exc:
        log.warning("Could not persist seen_jobs.json: %s", exc)
        summary.fatal_errors.append(f"persist seen_jobs.json: {exc}")

    # ----- Step 2: score -----
    if crawl_result.jobs:
        try:
            scored, score_failures = score_jobs(
                api_key=openai_key,
                model=model,
                jobs=crawl_result.jobs,
                profile_markdown=profile_markdown,
                tracker=summary.usage,
            )
        except Exception as exc:  # noqa: BLE001
            log.exception("Scoring step failed entirely: %s", exc)
            summary.fatal_errors.append(f"score: {exc}")
            scored, score_failures = [], []
        summary.scored = scored
        summary.score_failures = score_failures
    else:
        log.info("No new jobs to score this run.")

    # ----- Step 3: select top N + generate -----
    if summary.scored:
        ranked = rank_jobs(summary.scored)
        summary.top_jobs = ranked[: max(top_n, 0)]

        if summary.top_jobs:
            try:
                generated, generate_failures = generate_documents(
                    api_key=openai_key,
                    model=model,
                    top_jobs=summary.top_jobs,
                    base_resume=base_resume,
                    experience_summary=experience,
                    outputs_dir=outputs_dir,
                    tracker=summary.usage,
                )
            except Exception as exc:  # noqa: BLE001
                log.exception("Generation step failed entirely: %s", exc)
                summary.fatal_errors.append(f"generate: {exc}")
                generated, generate_failures = [], []
            summary.generated_docs = generated
            summary.generate_failures = generate_failures

    summary.finished_at = datetime.now()
    return summary


def _write_report(outputs_dir: Path, report_md: str, date_stamp: str) -> Path:
    outputs_dir.mkdir(parents=True, exist_ok=True)
    report_path = outputs_dir / f"{date_stamp}_daily_report.md"
    report_path.write_text(report_md, encoding="utf-8")
    return report_path


def _cleanup_local_files(paths: list[Path]) -> None:
    """Delete generated artifacts after they have been emailed successfully."""
    for p in paths:
        try:
            if p.exists():
                p.unlink()
                log.info("Removed local artifact %s", p)
        except OSError as exc:
            log.warning("Could not remove %s: %s", p, exc)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Seek Job Matcher daily run")
    parser.add_argument(
        "--config", default="config.yaml", help="Path to config.yaml (default: ./config.yaml)",
    )
    parser.add_argument("--verbose", action="store_true", help="Enable debug logging")
    args = parser.parse_args(argv)

    _configure_logging(args.verbose)

    config_path = Path(args.config).resolve()
    project_root = config_path.parent

    today = datetime.now().strftime("%Y-%m-%d")

    # We keep the report + email outside the main try so that even a config
    # loading failure still produces an artifact + email.
    summary: RunSummary | None = None
    report_md: str = ""

    try:
        summary = _do_run(config_path)
    except Exception as exc:  # noqa: BLE001 - we must still email a digest
        log.exception("Run aborted: %s", exc)
        summary = RunSummary(started_at=datetime.now(), finished_at=datetime.now())
        summary.fatal_errors.append(f"run aborted: {exc}")
        summary.fatal_errors.append(traceback.format_exc(limit=4))

    report_md = _build_report(summary, today)

    # Best-effort write of daily_report.md.
    report_path: Path | None = None
    cfg_raw: dict[str, Any] = {}
    try:
        cfg_raw = _load_config(config_path) if config_path.exists() else {}
        paths_cfg = (cfg_raw.get("paths") or {})
        outputs_dir = _resolve_path(project_root, paths_cfg.get("outputs_dir", "outputs"))
        report_path = _write_report(outputs_dir, report_md, today)
        log.info("Wrote daily report to %s", report_path)
    except Exception as exc:  # noqa: BLE001 - report write is best-effort
        log.exception("Could not write daily report: %s", exc)

    # Collect attachments: tailored docs + the daily report itself.
    attachments: list[Path] = []
    for docs in summary.generated_docs:
        attachments.append(docs.resume_path)
        attachments.append(docs.cover_letter_path)
    if report_path is not None:
        attachments.append(report_path)

    # Always attempt the email digest.
    email_sent = False
    email_cfg: EmailConfig | None = None
    try:
        email_cfg = EmailConfig.from_dict((cfg_raw.get("email") or {}))
        subject = f"Daily Digest {today} - {len(summary.top_jobs)} top match(es)"
        plain_body, html_body = build_email_bodies(summary, today)
        email_sent = send_digest(
            email_cfg, subject, plain_body,
            attachments=attachments, html_body=html_body,
        )
    except Exception as exc:  # noqa: BLE001
        log.exception("Email digest step failed: %s", exc)

    # Optional cleanup: drop local artifacts only after a successful send so
    # we never lose work if delivery fails.
    keep_local_files = bool((cfg_raw.get("email") or {}).get("keep_local_files", True))
    if email_sent and not keep_local_files:
        _cleanup_local_files(attachments)
    elif not email_sent and not keep_local_files:
        log.warning(
            "Email send failed; keeping local artifacts despite keep_local_files=false.",
        )

    # Final terminal summary of token usage + cost.
    if summary.usage.by_category:
        print()
        print("=" * 72)
        print(f"OpenAI Usage Summary - {today}")
        print("=" * 72)
        print(summary.usage.format_table())
        print("=" * 72)

    # Exit code reflects whether we hit any fatal error, but we still ran.
    return 1 if summary.fatal_errors else 0


if __name__ == "__main__":
    sys.exit(main())
