# Seek Job Matcher

A daily, fully automated job-matching pipeline for [Seek.com.au](https://www.seek.com.au). Each morning it:

1. Crawls Seek for new listings matching your saved search.
2. Asks GPT-4o to score each one against your resume + experience profile.
3. Generates a tailored resume and cover letter for the top N matches.
4. Emails you a clean HTML digest with everything attached.

Runs unattended via cron (Linux/macOS) or Task Scheduler (Windows). Tracks token usage and dollar cost per run.

---

## Features

- **Two-stage Firecrawl scraping** — search-results page first, then per-listing detail pages with full descriptions.
- **Structured-output scoring** — GPT-4o returns a strict JSON schema with `fit_score`, `strong_matches`, `gaps`, `red_flags`, and a plain-English summary.
- **Tailored documents** — two independent OpenAI calls per top job produce a reworded/reordered resume and a 3–4-paragraph cover letter, never fabricating new experience.
- **Persistent deduplication** — `seen_jobs.json` keeps you from reprocessing the same listing.
- **HTML email digest** with attachments (resumes, cover letters, full markdown report). Plain-text fallback for any client that doesn't render HTML.
- **Per-run cost reporting** broken down by scoring / resume / cover-letter calls.
- **Robust error handling** — Firecrawl or OpenAI failures on individual jobs never crash the run, and the email always goes out (even if the run aborts).

## Project structure

```
.
├── main.py                  # orchestrator (entry point for cron / scheduler)
├── crawl.py                 # Firecrawl scraping + dedup
├── score.py                 # GPT-4o scoring + ranking
├── generate.py              # tailored resume + cover letter generation
├── email_format.py          # HTML + plain-text email rendering
├── notify.py                # SMTP delivery
├── usage.py                 # token / cost tracking
├── preview_email.py         # local email preview harness (no API calls)
├── config.example.yaml      # copy to config.yaml and fill in
├── inputs/
│   ├── resume.example.md
│   └── experience_summary.example.md
└── outputs/                 # generated files land here (gitignored)
```

## Setup

### 1. Install

Requires Python 3.11+.

```bash
python -m venv .venv
# Windows:
.venv\Scripts\activate
# macOS / Linux:
source .venv/bin/activate

pip install -r requirements.txt
```

### 2. Configure

```bash
cp config.example.yaml config.yaml
cp inputs/resume.example.md inputs/resume.md
cp inputs/experience_summary.example.md inputs/experience_summary.md
```

Then edit:

- **`config.yaml`** — fill in your Seek search URL, [Firecrawl](https://firecrawl.dev) API key, [OpenAI](https://platform.openai.com) API key, and SMTP credentials.
- **`inputs/resume.md`** — your real resume in Markdown.
- **`inputs/experience_summary.md`** — supplementary context, deeper project detail, skills, constraints.

`config.yaml`, both populated input files, `seen_jobs.json`, and `outputs/` are all gitignored.

### 3. Get a Gmail app password (if using Gmail SMTP)

1. Enable 2-Step Verification at [myaccount.google.com/security](https://myaccount.google.com/security).
2. Generate a 16-character app password at [myaccount.google.com/apppasswords](https://myaccount.google.com/apppasswords).
3. Paste it into `config.yaml` under `email.password`.

### 4. Preview the email locally (no API calls, no emails sent)

```bash
python preview_email.py                # opens HTML preview in your browser
python preview_email.py --variant empty
python preview_email.py --variant fatal
python preview_email.py --send         # actually emails the fake digest via SMTP
```

### 5. Run

```bash
python main.py --verbose
```

## Scheduling

### Windows (Task Scheduler)

```powershell
schtasks /create /tn "SeekJobMatcher" `
  /tr "C:\path\to\python.exe C:\path\to\repo\main.py" `
  /sc daily /st 10:00 /f
```

Useful follow-ups:

```powershell
schtasks /run    /tn "SeekJobMatcher"    # run now
schtasks /query  /tn "SeekJobMatcher" /v # check last result
schtasks /change /tn "SeekJobMatcher" /st 08:00
schtasks /delete /tn "SeekJobMatcher" /f
```

### Linux / macOS (cron)

```cron
0 10 * * * cd /path/to/repo && /path/to/python main.py
```

## Configuration reference

| Key                              | Purpose                                                              |
| -------------------------------- | -------------------------------------------------------------------- |
| `seek.search_url`                | Seek search URL with filters already applied.                        |
| `firecrawl.api_key`              | Firecrawl API key.                                                   |
| `openai.api_key`                 | OpenAI API key.                                                      |
| `openai.model`                   | Model used for scoring + generation (default `gpt-4o`).              |
| `top_n`                          | How many top-ranked jobs to tailor docs for.                         |
| `max_jobs_per_run`               | Cap on Firecrawl scrapes per run. `0` = no cap.                      |
| `pricing.{input,cached_input,output}` | USD per 1M tokens. Used for the cost summary only.              |
| `email.*`                        | SMTP host/port/credentials and sender/recipient.                     |
| `email.keep_local_files`         | If `false`, generated files are deleted after a successful email send. |

## Cost example

A run that scores 7 jobs and tailors 5 cost about **$0.23 USD** in OpenAI calls in our tests (gpt-4o, with prompt caching on the resume/cover-letter pair). The cost summary is printed to the terminal at the end of every run and appended to `daily_report.md`.

## Error handling

- Firecrawl failures on a specific job are logged and skipped, never fatal.
- OpenAI calls retry once with exponential backoff, then are skipped and logged.
- The email digest always fires, even when the run aborts — the report will note the failure.
- Exit code is `1` if any fatal error was recorded, `0` otherwise. Useful for cron monitoring.

## License

MIT.
