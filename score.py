"""Scoring + ranking via OpenAI.

For every new job we ask gpt-4o to return a strict JSON object describing fit.
The schema is enforced via the Responses ``json_schema`` response format so we
never have to parse free-form prose. Each call gets one automatic retry with
exponential backoff before being abandoned.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from openai import OpenAI, OpenAIError

from crawl import JobListing
from usage import UsageTracker


log = logging.getLogger(__name__)


SCORE_SCHEMA: dict[str, Any] = {
    "name": "job_fit_assessment",
    "strict": True,
    "schema": {
        "type": "object",
        "additionalProperties": False,
        "required": ["fit_score", "strong_matches", "gaps", "red_flags", "summary"],
        "properties": {
            "fit_score": {
                "type": "integer",
                "minimum": 0,
                "maximum": 100,
                "description": "Overall 0-100 fit score for this candidate and role.",
            },
            "strong_matches": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Concrete points where the candidate clearly meets the requirement.",
            },
            "gaps": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Requirements the candidate does not currently demonstrate.",
            },
            "red_flags": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Reasons the candidate should be cautious about this role (visa, seniority mismatch, contract type, etc.).",
            },
            "summary": {
                "type": "string",
                "description": "2-3 sentence plain English assessment.",
            },
        },
    },
}


SYSTEM_PROMPT = (
    "You are an experienced technical recruiter assessing how well a candidate "
    "matches a single job description. Be honest and specific. Reward concrete "
    "evidence in the candidate's profile and penalise missing must-have "
    "requirements. Return ONLY the structured JSON requested."
)


@dataclass
class FitAssessment:
    """LLM-derived assessment for a single job. Mirrors :data:`SCORE_SCHEMA`."""

    fit_score: int
    strong_matches: list[str] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)
    red_flags: list[str] = field(default_factory=list)
    summary: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FitAssessment":
        return cls(
            fit_score=int(data.get("fit_score", 0)),
            strong_matches=list(data.get("strong_matches", [])),
            gaps=list(data.get("gaps", [])),
            red_flags=list(data.get("red_flags", [])),
            summary=str(data.get("summary", "")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "fit_score": self.fit_score,
            "strong_matches": self.strong_matches,
            "gaps": self.gaps,
            "red_flags": self.red_flags,
            "summary": self.summary,
        }


@dataclass
class ScoredJob:
    """Pairing of a :class:`JobListing` with its :class:`FitAssessment`."""

    job: JobListing
    assessment: FitAssessment

    @property
    def fit_score(self) -> int:
        return self.assessment.fit_score


def call_with_retry(
    fn,
    *args,
    retries: int = 1,
    base_delay: float = 2.0,
    **kwargs,
):
    """Run ``fn(*args, **kwargs)`` with one exponential-backoff retry on failure.

    Per the spec we retry exactly once before giving up. ``retries`` is left as
    a parameter so callers / tests can override.
    """
    attempt = 0
    while True:
        try:
            return fn(*args, **kwargs)
        except (OpenAIError, ValueError, json.JSONDecodeError) as exc:
            attempt += 1
            if attempt > retries:
                raise
            delay = base_delay * (2 ** (attempt - 1))
            log.warning(
                "OpenAI call failed (%s); retrying in %.1fs (attempt %d/%d).",
                exc, delay, attempt, retries,
            )
            time.sleep(delay)


def _build_user_message(job: JobListing, profile_markdown: str) -> str:
    return (
        "# Candidate Profile\n"
        f"{profile_markdown.strip()}\n\n"
        "# Job Listing\n"
        f"Title: {job.title or 'Unknown'}\n"
        f"Company: {job.company or 'Unknown'}\n"
        f"Location: {job.location or 'Unknown'}\n"
        f"Salary: {job.salary or 'Not listed'}\n"
        f"Posted: {job.date_posted or 'Unknown'}\n"
        f"URL: {job.url}\n\n"
        "## Full Description\n"
        f"{job.description.strip()}\n"
    )


def _score_one(
    client: OpenAI,
    model: str,
    job: JobListing,
    profile_markdown: str,
    tracker: UsageTracker | None = None,
) -> FitAssessment:
    """Single (no-retry) OpenAI call to score one job."""
    response = client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": _build_user_message(job, profile_markdown)},
        ],
        response_format={"type": "json_schema", "json_schema": SCORE_SCHEMA},
        temperature=0.2,
    )
    if tracker is not None:
        tracker.record("scoring", response)
    content = response.choices[0].message.content or "{}"
    data = json.loads(content)
    return FitAssessment.from_dict(data)


def score_jobs(
    api_key: str,
    model: str,
    jobs: list[JobListing],
    profile_markdown: str,
    tracker: UsageTracker | None = None,
) -> tuple[list[ScoredJob], list[dict[str, str]]]:
    """Score every job and return ``(scored_jobs, failures)`` in original order.

    Jobs whose OpenAI calls fail (after the one retry) are recorded in
    ``failures`` so the daily report can surface them; they simply don't appear
    in the ranked output.
    """
    client = OpenAI(api_key=api_key)
    scored: list[ScoredJob] = []
    failures: list[dict[str, str]] = []

    for job in jobs:
        try:
            assessment = call_with_retry(
                _score_one, client, model, job, profile_markdown, tracker=tracker,
            )
            scored.append(ScoredJob(job=job, assessment=assessment))
            log.info(
                "Scored %s @ %s: %d",
                job.title or job.job_id, job.company or "?", assessment.fit_score,
            )
        except Exception as exc:  # noqa: BLE001 - any failure here is non-fatal
            log.exception("Scoring failed for %s: %s", job.url, exc)
            failures.append({"url": job.url, "title": job.title, "error": str(exc), "stage": "score"})

    return scored, failures


def rank_jobs(scored: list[ScoredJob]) -> list[ScoredJob]:
    """Return scored jobs sorted by fit_score descending (stable)."""
    return sorted(scored, key=lambda s: s.fit_score, reverse=True)
