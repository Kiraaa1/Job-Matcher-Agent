"""Tailored resume + cover letter generation via OpenAI.

Two independent calls per top-ranked job:
  * tailored resume - reorders/rewords bullets in the base resume to mirror the
    job description, without inventing experience.
  * cover letter - 3-4 short paragraphs aimed at the role + company.

Each call is wrapped in :func:`score.call_with_retry` so a transient OpenAI
error gets one automatic retry before being abandoned.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from openai import OpenAI

from crawl import JobListing
from score import FitAssessment, ScoredJob, call_with_retry
from usage import UsageTracker


log = logging.getLogger(__name__)


RESUME_SYSTEM_PROMPT = (
    "You are an expert technical resume writer. You will be given a candidate's "
    "base resume, supplementary experience notes, a job description, and a fit "
    "analysis. Rewrite the resume in clean Markdown so that:\n"
    "  - bullets are reworded and reordered to mirror the job description's "
    "language and priorities;\n"
    "  - the candidate's strongest matches are foregrounded;\n"
    "  - irrelevant content is de-emphasised or removed;\n"
    "  - NO new facts, employers, dates, credentials, or skills are fabricated;\n"
    "  - structure (sections, headings) stays professional and ATS-friendly.\n"
    "Return ONLY the final resume Markdown. Do not include preamble, "
    "explanations, or code fences."
)


COVER_LETTER_SYSTEM_PROMPT = (
    "You are an expert career coach writing tailored cover letters. You will "
    "be given a candidate's base resume, supplementary experience notes, a job "
    "description, and a fit analysis. Produce a professional cover letter in "
    "Markdown, 3-4 paragraphs, addressed to the hiring team. The letter should:\n"
    "  - open with a specific reason for interest in this company/role;\n"
    "  - cite 2-3 concrete strengths from the candidate that map to the job's "
    "stated needs;\n"
    "  - acknowledge gaps gracefully where appropriate, without overselling;\n"
    "  - close with a clear, polite call to action.\n"
    "Tone: confident, specific, conversational - avoid clichés like 'I am "
    "writing to apply'. Do not fabricate experience. Return ONLY the cover "
    "letter Markdown - no preamble, no code fences."
)


_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass
class GeneratedDocuments:
    """Files that landed on disk for a single job."""

    job_id: str
    resume_path: Path
    cover_letter_path: Path


def _safe_filename_part(value: str, fallback: str) -> str:
    """Turn arbitrary text into something safe for a filesystem path."""
    cleaned = _SAFE_FILENAME_RE.sub("_", value.strip()) if value else ""
    cleaned = cleaned.strip("._-")
    return cleaned[:60] or fallback


def _build_user_payload(
    base_resume: str,
    experience_summary: str,
    job: JobListing,
    assessment: FitAssessment,
) -> str:
    return (
        "# Base Resume (Markdown)\n"
        f"{base_resume.strip()}\n\n"
        "# Experience Summary (Markdown)\n"
        f"{experience_summary.strip()}\n\n"
        "# Job Description\n"
        f"Title: {job.title or 'Unknown'}\n"
        f"Company: {job.company or 'Unknown'}\n"
        f"Location: {job.location or 'Unknown'}\n"
        f"Salary: {job.salary or 'Not listed'}\n"
        f"URL: {job.url}\n\n"
        f"{job.description.strip()}\n\n"
        "# Fit Analysis (JSON)\n"
        "```json\n"
        f"{_assessment_to_json(assessment)}\n"
        "```\n"
    )


def _assessment_to_json(assessment: FitAssessment) -> str:
    import json
    return json.dumps(assessment.to_dict(), indent=2)


def _strip_code_fences(text: str) -> str:
    """If the model still wraps the answer in ```...``` despite instructions,
    strip the outer fence so the file on disk is clean Markdown."""
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        return "\n".join(lines).strip() + "\n"
    return stripped + "\n"


def _generate_markdown(
    client: OpenAI,
    model: str,
    system_prompt: str,
    user_payload: str,
    category: str,
    tracker: UsageTracker | None = None,
) -> str:
    response = client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_payload},
        ],
        temperature=0.4,
    )
    if tracker is not None:
        tracker.record(category, response)
    return _strip_code_fences(response.choices[0].message.content or "")


def generate_for_job(
    client: OpenAI,
    model: str,
    scored: ScoredJob,
    base_resume: str,
    experience_summary: str,
    outputs_dir: Path,
    tracker: UsageTracker | None = None,
) -> GeneratedDocuments:
    """Generate and persist tailored resume + cover letter for one job.

    Raises on unrecoverable failure - the caller decides whether to skip.
    """
    job = scored.job
    payload = _build_user_payload(base_resume, experience_summary, job, scored.assessment)

    resume_md = call_with_retry(
        _generate_markdown, client, model, RESUME_SYSTEM_PROMPT, payload,
        category="resume", tracker=tracker,
    )
    cover_md = call_with_retry(
        _generate_markdown, client, model, COVER_LETTER_SYSTEM_PROMPT, payload,
        category="cover_letter", tracker=tracker,
    )

    outputs_dir.mkdir(parents=True, exist_ok=True)
    company_part = _safe_filename_part(job.company, fallback="company")
    title_part = _safe_filename_part(job.title, fallback=f"job_{job.job_id}")
    date_part = datetime.now().strftime("%Y-%m-%d")
    stem = f"{date_part}_{company_part}_{title_part}"

    resume_path = outputs_dir / f"{stem}_resume.md"
    cover_path = outputs_dir / f"{stem}_cover_letter.md"

    resume_path.write_text(resume_md, encoding="utf-8")
    cover_path.write_text(cover_md, encoding="utf-8")

    log.info("Wrote tailored docs for %s @ %s", job.title or job.job_id, job.company or "?")
    return GeneratedDocuments(job_id=job.job_id, resume_path=resume_path, cover_letter_path=cover_path)


def generate_documents(
    api_key: str,
    model: str,
    top_jobs: list[ScoredJob],
    base_resume: str,
    experience_summary: str,
    outputs_dir: Path,
    tracker: UsageTracker | None = None,
) -> tuple[list[GeneratedDocuments], list[dict[str, str]]]:
    """Drive :func:`generate_for_job` for every top job, collecting failures."""
    client = OpenAI(api_key=api_key)
    generated: list[GeneratedDocuments] = []
    failures: list[dict[str, str]] = []

    for scored in top_jobs:
        try:
            docs = generate_for_job(
                client, model, scored, base_resume, experience_summary, outputs_dir,
                tracker=tracker,
            )
            generated.append(docs)
        except Exception as exc:  # noqa: BLE001 - generation failure is non-fatal
            log.exception("Document generation failed for %s: %s", scored.job.url, exc)
            failures.append({
                "url": scored.job.url,
                "title": scored.job.title,
                "error": str(exc),
                "stage": "generate",
            })

    return generated, failures
