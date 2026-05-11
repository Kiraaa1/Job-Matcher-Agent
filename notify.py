"""Email digest delivery via stdlib smtplib."""

from __future__ import annotations

import logging
import smtplib
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Iterable


log = logging.getLogger(__name__)


@dataclass
class EmailConfig:
    """Subset of ``config.yaml -> email`` needed to send a digest."""

    enabled: bool
    smtp_host: str
    smtp_port: int
    use_tls: bool
    username: str
    password: str
    sender: str
    recipient: str
    subject_prefix: str = "[Seek Matcher]"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "EmailConfig":
        return cls(
            enabled=bool(data.get("enabled", True)),
            smtp_host=str(data.get("smtp_host", "")),
            smtp_port=int(data.get("smtp_port", 587)),
            use_tls=bool(data.get("use_tls", True)),
            username=str(data.get("username", "")),
            password=str(data.get("password", "")),
            sender=str(data.get("sender", data.get("username", ""))),
            recipient=str(data.get("recipient", "")),
            subject_prefix=str(data.get("subject_prefix", "[Seek Matcher]")),
        )


def send_digest(
    cfg: EmailConfig,
    subject: str,
    body: str,
    attachments: Iterable[Path] | None = None,
    html_body: str | None = None,
) -> bool:
    """Send the daily digest, optionally with file attachments + HTML body.

    Returns True on success, False on any failure. We deliberately swallow all
    SMTP errors here: per the spec the script must always finish, and a failed
    email should be logged rather than crash the run.

    When ``html_body`` is provided the message is sent as a multipart/alternative
    so clients can pick HTML if they support it and fall back to ``body`` if not.
    """
    if not cfg.enabled:
        log.info("Email delivery disabled in config; skipping send.")
        return False

    if not (cfg.smtp_host and cfg.sender and cfg.recipient):
        log.warning("Email config incomplete (host/sender/recipient); skipping send.")
        return False

    full_subject = f"{cfg.subject_prefix} {subject}".strip()

    message = EmailMessage()
    message["Subject"] = full_subject
    message["From"] = cfg.sender
    message["To"] = cfg.recipient
    message.set_content(body)
    if html_body:
        message.add_alternative(html_body, subtype="html")

    # Attach each file (Markdown -> text/markdown so it previews nicely in
    # most mail clients). Missing files are logged and skipped.
    for path in attachments or []:
        try:
            data = path.read_bytes()
        except OSError as exc:
            log.warning("Skipping attachment %s: %s", path, exc)
            continue
        message.add_attachment(
            data,
            maintype="text",
            subtype="markdown",
            filename=path.name,
        )

    try:
        with smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=30) as smtp:
            smtp.ehlo()
            if cfg.use_tls:
                smtp.starttls()
                smtp.ehlo()
            if cfg.username and cfg.password:
                smtp.login(cfg.username, cfg.password)
            smtp.send_message(message)
        log.info("Sent daily digest to %s", cfg.recipient)
        return True
    except (smtplib.SMTPException, OSError) as exc:
        log.exception("Failed to send daily digest: %s", exc)
        return False
