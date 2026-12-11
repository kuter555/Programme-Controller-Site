"""Reports go to the console always, and to one configured channel."""
from __future__ import annotations

import logging
import smtplib
from email.message import EmailMessage
from pathlib import Path

import requests

log = logging.getLogger(__name__)


def send(cfg, subject: str, body: str, images: list[Path] | None = None) -> None:
    print(f"\n=== {subject} ===\n{body}\n")
    channel = cfg["notify"]["channel"]
    env = cfg.env
    images = [p for p in (images or []) if Path(p).exists()]
    try:
        if channel == "email":
            if not env.get("NOTIFY_SMTP_HOST"):
                log.error("email notification NOT sent: NOTIFY_SMTP_HOST is not set in .env")
                return
            _email(env, subject, body, images)
        elif channel == "telegram":
            _telegram(env, subject, body, images)
        elif channel == "slack":
            resp = requests.post(env["NOTIFY_SLACK_WEBHOOK"], json={"text": f"*{subject}*\n{body}"}, timeout=30)
            resp.raise_for_status()
    except Exception as exc:  # a failed alert must never stop a publish
        log.error("could not send %s notification: %s", channel, type(exc).__name__)


def _email(env, subject, body, images) -> None:
    send_email(env, [env["NOTIFY_EMAIL_TO"]], subject, body, [(Path(p), "image", "jpeg") for p in images])


def send_email(env, to: list[str], subject: str, body: str, attachments: list[tuple[Path, str, str]]) -> None:
    """Sends one email through the NOTIFY_SMTP_* server. attachments: (path, maintype, subtype).
    Raises on any failure, so callers decide what a failed send means."""
    if not env.get("NOTIFY_SMTP_HOST"):
        raise RuntimeError("NOTIFY_SMTP_HOST is not set in .env")
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, env["NOTIFY_EMAIL_FROM"], ", ".join(to)
    msg.set_content(body)
    for path, maintype, subtype in attachments:
        msg.add_attachment(Path(path).read_bytes(), maintype=maintype, subtype=subtype, filename=Path(path).name)
    with smtplib.SMTP(env["NOTIFY_SMTP_HOST"], int(env.get("NOTIFY_SMTP_PORT") or 587), timeout=30) as smtp:
        smtp.starttls()
        if env.get("NOTIFY_SMTP_USER"):
            smtp.login(env["NOTIFY_SMTP_USER"], env["NOTIFY_SMTP_PASSWORD"])
        smtp.send_message(msg)


def _telegram(env, subject, body, images) -> None:
    base = f"https://api.telegram.org/bot{env['NOTIFY_TELEGRAM_TOKEN']}"
    chat = env["NOTIFY_TELEGRAM_CHAT_ID"]
    requests.post(f"{base}/sendMessage", data={"chat_id": chat, "text": f"{subject}\n\n{body}"[:4000]}, timeout=30).raise_for_status()
    for path in images:
        with open(path, "rb") as fh:
            requests.post(f"{base}/sendPhoto", data={"chat_id": chat}, files={"photo": fh}, timeout=60).raise_for_status()
