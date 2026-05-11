"""Email body rendering — plain text + HTML.

Builds two parallel renderings of a :class:`main.RunSummary` for use as the
daily digest. The HTML version is intentionally minimal: inline styles, table-
based layout, system fonts, no JavaScript or external assets. Render targets
are the major mail clients (Gmail web, Apple Mail, Outlook).

Design goals stated by the user: clear, concise, easy to look at, casual but
professional, no fancy graphics.
"""

from __future__ import annotations

import html
import textwrap
from datetime import datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from main import RunSummary


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _format_duration(seconds: float) -> str:
    if seconds < 1:
        return "<1s"
    if seconds < 60:
        return f"{int(seconds)}s"
    minutes = int(seconds // 60)
    rem = int(seconds % 60)
    return f"{minutes}m {rem:02d}s"


def _duration_text(summary: "RunSummary") -> str:
    if not summary.finished_at:
        return ""
    delta = (summary.finished_at - summary.started_at).total_seconds()
    return _format_duration(delta)


def _score_color(score: int) -> str:
    """Score-band colour, picked to be readable on white in any mail client."""
    if score >= 80:
        return "#16a34a"  # green
    if score >= 65:
        return "#0891b2"  # teal
    if score >= 50:
        return "#d97706"  # amber
    return "#6b7280"  # gray


def _files_for_job(summary: "RunSummary", job_id: str) -> list[str]:
    files: list[str] = []
    for docs in summary.generated_docs:
        if docs.job_id == job_id:
            files.append(docs.resume_path.name)
            files.append(docs.cover_letter_path.name)
    return files


def _ranked(summary: "RunSummary") -> list[Any]:
    return sorted(summary.scored, key=lambda s: s.fit_score, reverse=True)


def _greeting_line(summary: "RunSummary") -> str:
    """The lead sentence shown right after 'Hi Edward,'."""
    if summary.fatal_errors:
        return "Heads up — this run hit a fatal error. Details below."
    if not summary.scored:
        return "Nothing new on Seek today. Quiet day on the search."
    n = len(summary.top_jobs)
    if n == 0:
        return f"Scored {len(summary.scored)} new listings — see the rankings below."
    word = "match" if n == 1 else "matches"
    return f"Here's today's run — {n} top {word} ready to look at."


# ---------------------------------------------------------------------------
# Plain text
# ---------------------------------------------------------------------------


def build_plain_text(summary: "RunSummary", today: str) -> str:
    """Plain-text body — used as the fallback for clients that don't render HTML."""
    sep = "-" * 56
    lines: list[str] = []

    lines.append("SEEK JOB MATCHER — DAILY DIGEST")
    lines.append(today)
    lines.append("")
    lines.append("Hi Edward,")
    lines.append("")
    lines.append(_greeting_line(summary))
    lines.append("")

    lines.append("SUMMARY")
    lines.append(sep)
    lines.append(f"  Discovered:  {summary.discovered}")
    lines.append(f"  Scored:      {len(summary.scored)}")
    lines.append(f"  Tailored:    {len(summary.generated_docs)}")
    duration = _duration_text(summary)
    if duration:
        lines.append(f"  Run time:    {duration}")
    if summary.usage.by_category:
        cost = summary.usage.total_cost()
        lines.append(f"  OpenAI cost: ${cost:.4f}")
    lines.append("")

    if summary.top_jobs:
        lines.append("TOP MATCHES")
        lines.append(sep)
        for idx, item in enumerate(summary.top_jobs, start=1):
            job = item.job
            score = item.assessment.fit_score
            title = job.title or "Unknown role"
            company = job.company or "Unknown company"

            lines.append(f"{idx}. {title}")
            lines.append(f"   {company}  ·  fit {score}/100")

            summary_text = (item.assessment.summary or "").strip()
            if summary_text:
                wrapped = textwrap.wrap(
                    summary_text, width=64,
                    initial_indent="   ", subsequent_indent="   ",
                )
                lines.extend(wrapped)

            lines.append(f"   → {job.url}")

            files = _files_for_job(summary, job.job_id)
            if files:
                lines.append(f"   Attached: {files[0]}")
                for f in files[1:]:
                    lines.append(f"             {f}")
            lines.append("")

    # Compact full ranking — only show if there's anything outside the top N.
    if summary.scored and len(summary.scored) > len(summary.top_jobs):
        lines.append("ALL JOBS RANKED")
        lines.append(sep)
        for idx, item in enumerate(_ranked(summary), start=1):
            title = (item.job.title or "Unknown")[:36]
            company = (item.job.company or "Unknown")[:24]
            lines.append(f"  {idx:>2}. [{item.assessment.fit_score:>3}] {title} — {company}")
        lines.append("")

    all_failures = (
        list(summary.crawl_failures)
        + list(summary.score_failures)
        + list(summary.generate_failures)
    )
    if all_failures or summary.fatal_errors:
        lines.append("ISSUES")
        lines.append(sep)
        for err in summary.fatal_errors:
            lines.append(f"  [fatal] {err}")
        for fail in all_failures:
            label = fail.get("title") or fail.get("url") or "?"
            lines.append(f"  [{fail.get('stage', '?')}] {label}: {fail.get('error', '')}")
        lines.append("")

    lines.append(sep)
    lines.append("Full report attached as daily_report.md")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# HTML
# ---------------------------------------------------------------------------

# Reusable inline style fragments. Kept short so the generated HTML is easy to
# inspect when debugging.
_FONT = "-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif"
_BODY_BG = "#f5f5f7"
_CARD_BG = "#ffffff"
_BORDER = "#ececec"
_TEXT = "#1f2937"
_MUTED = "#6b7280"
_LINK = "#0b5fff"


def _h(value: str) -> str:
    """Shorthand HTML-escape."""
    return html.escape(value or "", quote=False)


def _score_badge_html(score: int) -> str:
    color = _score_color(score)
    return (
        f'<span style="display:inline-block;padding:3px 11px;border-radius:999px;'
        f'background:{color};color:#fff;font-size:12px;font-weight:600;'
        f"font-family:{_FONT};line-height:1.4;\">"
        f"{score}</span>"
    )


def _stat_cell(label: str, value: str) -> str:
    return (
        f'<td align="center" style="padding:0 6px;">'
        f'<div style="font-size:11px;letter-spacing:0.06em;color:{_MUTED};'
        f'text-transform:uppercase;font-family:{_FONT};">{_h(label)}</div>'
        f'<div style="font-size:18px;font-weight:600;color:{_TEXT};margin-top:2px;'
        f'font-family:{_FONT};">{_h(value)}</div>'
        f"</td>"
    )


def _job_card_html(idx: int, item: Any, summary: "RunSummary") -> str:
    job = item.job
    score = item.assessment.fit_score
    title = _h(job.title or "Unknown role")
    company = _h(job.company or "Unknown company")
    url = _h(job.url)
    summary_text = _h((item.assessment.summary or "").strip())

    files = _files_for_job(summary, job.job_id)
    files_html = ""
    if files:
        items = "".join(
            f'<div style="font-family:{_FONT};font-size:12px;color:{_MUTED};'
            f'margin-top:2px;">📎 {_h(f)}</div>'
            for f in files
        )
        files_html = f'<div style="margin-top:10px;">{items}</div>'

    return f"""
    <tr><td style="padding:18px 0;border-top:1px solid {_BORDER};">
      <table width="100%" cellpadding="0" cellspacing="0" role="presentation">
        <tr>
          <td style="vertical-align:top;">
            <div style="font-family:{_FONT};font-size:11px;color:{_MUTED};font-weight:600;">#{idx}</div>
            <div style="font-family:{_FONT};font-size:16px;font-weight:600;color:{_TEXT};line-height:1.35;margin-top:2px;">
              {title}
            </div>
            <div style="font-family:{_FONT};font-size:13px;color:{_MUTED};margin-top:2px;">
              {company}
            </div>
          </td>
          <td align="right" style="vertical-align:top;padding-left:12px;white-space:nowrap;">
            {_score_badge_html(score)}
          </td>
        </tr>
      </table>
      <p style="font-family:{_FONT};font-size:13px;line-height:1.55;color:#374151;margin:10px 0 0;">
        {summary_text}
      </p>
      <div style="margin-top:10px;">
        <a href="{url}" style="font-family:{_FONT};font-size:13px;color:{_LINK};text-decoration:none;">
          View on Seek →
        </a>
      </div>
      {files_html}
    </td></tr>
    """


def _ranked_table_html(summary: "RunSummary") -> str:
    rows: list[str] = []
    ranked = _ranked(summary)
    for idx, item in enumerate(ranked, start=1):
        score = item.assessment.fit_score
        title = _h(item.job.title or "Unknown")
        company = _h(item.job.company or "Unknown")
        rows.append(
            f"<tr>"
            f'<td style="padding:8px 10px;font-family:{_FONT};font-size:13px;color:{_MUTED};">{idx}</td>'
            f'<td style="padding:8px 10px;font-family:{_FONT};font-size:13px;color:{_TEXT};">{title}</td>'
            f'<td style="padding:8px 10px;font-family:{_FONT};font-size:13px;color:{_MUTED};">{company}</td>'
            f'<td style="padding:8px 10px;font-family:{_FONT};font-size:13px;color:{_score_color(score)};font-weight:600;text-align:right;">{score}</td>'
            f"</tr>"
        )

    header = (
        f'<tr style="background:#fafafa;">'
        f'<th align="left" style="padding:8px 10px;font-family:{_FONT};font-size:11px;color:{_MUTED};text-transform:uppercase;letter-spacing:0.06em;font-weight:600;">#</th>'
        f'<th align="left" style="padding:8px 10px;font-family:{_FONT};font-size:11px;color:{_MUTED};text-transform:uppercase;letter-spacing:0.06em;font-weight:600;">Role</th>'
        f'<th align="left" style="padding:8px 10px;font-family:{_FONT};font-size:11px;color:{_MUTED};text-transform:uppercase;letter-spacing:0.06em;font-weight:600;">Company</th>'
        f'<th align="right" style="padding:8px 10px;font-family:{_FONT};font-size:11px;color:{_MUTED};text-transform:uppercase;letter-spacing:0.06em;font-weight:600;">Score</th>'
        f"</tr>"
    )
    return (
        f'<table width="100%" cellpadding="0" cellspacing="0" '
        f'style="border:1px solid {_BORDER};border-radius:6px;border-collapse:separate;border-spacing:0;overflow:hidden;">'
        f"{header}{''.join(rows)}</table>"
    )


def _section_heading(text: str) -> str:
    return (
        f'<div style="font-family:{_FONT};font-size:11px;color:{_MUTED};'
        f'text-transform:uppercase;letter-spacing:0.08em;font-weight:600;'
        f'margin:24px 0 12px;">{_h(text)}</div>'
    )


def _failures_html(summary: "RunSummary") -> str:
    all_failures = (
        [(f, "crawl") for f in summary.crawl_failures]
        + [(f, "score") for f in summary.score_failures]
        + [(f, "generate") for f in summary.generate_failures]
    )
    if not all_failures and not summary.fatal_errors:
        return ""

    items: list[str] = []
    for err in summary.fatal_errors:
        items.append(
            f'<li style="font-family:{_FONT};font-size:13px;color:#b91c1c;margin-bottom:6px;">'
            f'<strong>Fatal:</strong> {_h(err)}</li>'
        )
    for fail, stage in all_failures:
        label = fail.get("title") or fail.get("url") or "?"
        items.append(
            f'<li style="font-family:{_FONT};font-size:13px;color:{_MUTED};margin-bottom:6px;">'
            f"<strong>{_h(stage)}</strong> · {_h(label)}: {_h(fail.get('error', ''))}</li>"
        )
    return (
        _section_heading("Issues")
        + f'<ul style="margin:0;padding-left:18px;">{"".join(items)}</ul>'
    )


def build_html(summary: "RunSummary", today: str) -> str:
    """Render the full HTML email body."""
    duration = _duration_text(summary)
    cost = summary.usage.total_cost() if summary.usage.by_category else 0.0

    # Top-of-card stat strip (4 cells at most).
    stat_cells: list[str] = [
        _stat_cell("Discovered", str(summary.discovered)),
        _stat_cell("Scored", str(len(summary.scored))),
        _stat_cell("Tailored", str(len(summary.generated_docs))),
    ]
    if cost > 0:
        stat_cells.append(_stat_cell("Cost", f"${cost:.2f}"))
    elif duration:
        stat_cells.append(_stat_cell("Run time", duration))
    stat_row = (
        f'<table width="100%" cellpadding="0" cellspacing="0" role="presentation"><tr>'
        + "".join(stat_cells) + "</tr></table>"
    )

    top_cards = ""
    if summary.top_jobs:
        cards = "".join(
            _job_card_html(idx, item, summary)
            for idx, item in enumerate(summary.top_jobs, start=1)
        )
        top_cards = (
            _section_heading(f"Top Matches ({len(summary.top_jobs)})")
            + f'<table width="100%" cellpadding="0" cellspacing="0" role="presentation">{cards}</table>'
        )

    ranked_section = ""
    if summary.scored and len(summary.scored) > len(summary.top_jobs):
        ranked_section = _section_heading("All Jobs Ranked") + _ranked_table_html(summary)

    issues_section = _failures_html(summary)

    pretty_date = today
    try:
        pretty_date = datetime.strptime(today, "%Y-%m-%d").strftime("%A, %d %B %Y")
    except ValueError:
        pass

    return f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><title>Seek Job Matcher — Daily Digest</title></head>
<body style="margin:0;padding:0;background:{_BODY_BG};">
  <table width="100%" cellpadding="0" cellspacing="0" role="presentation" style="background:{_BODY_BG};">
    <tr><td align="center" style="padding:28px 12px;">
      <table width="620" cellpadding="0" cellspacing="0" role="presentation"
             style="max-width:620px;background:{_CARD_BG};border:1px solid {_BORDER};border-radius:10px;overflow:hidden;">

        <tr><td style="padding:24px 28px 18px;border-bottom:1px solid {_BORDER};">
          <div style="font-family:{_FONT};font-size:11px;letter-spacing:0.1em;color:{_MUTED};text-transform:uppercase;font-weight:600;">
            Seek Job Matcher
          </div>
          <div style="font-family:{_FONT};font-size:20px;font-weight:600;color:{_TEXT};margin-top:4px;">
            Daily Digest
          </div>
          <div style="font-family:{_FONT};font-size:13px;color:{_MUTED};margin-top:2px;">
            {_h(pretty_date)}
          </div>
        </td></tr>

        <tr><td style="padding:18px 28px 6px;">
          <p style="font-family:{_FONT};font-size:14px;line-height:1.55;color:{_TEXT};margin:0;">
            Hi Edward,
          </p>
          <p style="font-family:{_FONT};font-size:14px;line-height:1.55;color:{_TEXT};margin:8px 0 0;">
            {_h(_greeting_line(summary))}
          </p>
        </td></tr>

        <tr><td style="padding:14px 28px 8px;">
          {stat_row}
        </td></tr>

        <tr><td style="padding:0 28px 24px;">
          {top_cards}
          {ranked_section}
          {issues_section}
        </td></tr>

        <tr><td style="padding:14px 28px;background:#fafafa;border-top:1px solid {_BORDER};">
          <div style="font-family:{_FONT};font-size:12px;color:{_MUTED};">
            Full report attached as <strong>daily_report.md</strong>.
            Tailored resumes and cover letters for each top match are attached individually.
          </div>
        </td></tr>

      </table>
    </td></tr>
  </table>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def build_email_bodies(summary: "RunSummary", today: str) -> tuple[str, str]:
    """Return ``(plain_text, html)`` bodies for the given run summary."""
    return build_plain_text(summary, today), build_html(summary, today)
