"""Contributor leads: the /contributor page's form (POST /api/contributor/interest, routed in pilot_http.py).

A lead is committed to app.db before the visitor is told it worked. PII follows contributor.py's conventions:
AES-256-GCM under CONTRIBUTOR_PII_KEY, with the lead id in the AAD. No key or no database = 503, nothing accepted.

After the response, a background thread tells the owner on Telegram and emails the visitor a link to the app (mail
providers block attached APKs). Each channel's outcome is stored on the lead: pending, sent, skipped (not set up) or
failed + a short reason code. Exception text never leaves _attempt(): it can hold the bot token or an address.
Sends are tried once; a restart mid-send leaves "pending".

Settings (read per send): IFC_ASIS_NOTIFY (an internal n8n webhook, used instead of the bot), TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, SMTP_HOST, SMTP_PORT (587, or 465 for ssl), SMTP_USER,
SMTP_PASS, SMTP_FROM (default SMTP_USER), SMTP_TLS (starttls, the default, or ssl; anything else refuses to send).

Owner: python -m app.interest list
"""
import argparse
import hashlib
import hmac
import logging
import os
import re
import secrets
import smtplib
import sqlite3
import ssl
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, Field

from . import contributor, survey

log = logging.getLogger("isitfast.interest")
logging.getLogger("httpx").setLevel(logging.WARNING)  # its INFO lines print full URLs, and Telegram's hold the token

APK_LINK = "https://isitfast.space/contributor.apk"

IP_GAP_MS, IP_BURST = 10 * 60_000, 5         # per connection: 5 at once, then one per 10 minutes
RECIPIENT_COOLDOWN_MS = 24 * 3600_000        # one lead (so one email) per mailbox per day
GLOBAL_CAP, GLOBAL_WINDOW_MS = 200, 24 * 3600_000  # whole site; keeps us well under SMTP providers' daily limits

SCHEMA = """
CREATE TABLE IF NOT EXISTS contributor_leads (
  id TEXT PRIMARY KEY, email_idx TEXT NOT NULL, email_enc BLOB NOT NULL, carrier_enc BLOB, city TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  telegram_status TEXT NOT NULL DEFAULT 'pending', telegram_error TEXT,
  email_status TEXT NOT NULL DEFAULT 'pending', email_error TEXT);
CREATE INDEX IF NOT EXISTS contributor_leads_email ON contributor_leads(email_idx, created_at);
CREATE INDEX IF NOT EXISTS contributor_leads_created ON contributor_leads(created_at);
"""

_ready: set[str] = set()


@contextmanager
def db():
    """contributor.db() in one BEGIN IMMEDIATE transaction, with the leads table created."""
    path = survey.db_path()
    if path not in _ready:
        with contributor.db() as c:
            c.executescript(SCHEMA)
        _ready.add(path)
    with contributor.db(immediate=True) as c:
        yield c


# One plain ASCII address: no display names, lists, quoting, or %-relaying; nothing that could reach a mail header.
EMAIL_RE = re.compile(r"[a-z0-9_+&'=~-]+(?:\.[a-z0-9_+&'=~-]+)*@(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
                      r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])")


class InterestIn(BaseModel):
    email: str = Field(max_length=320)
    city: str = Field(max_length=40)
    carrier: str = Field(default="", max_length=80)
    contact_extra: str = Field(default="", max_length=2000)  # honeypots: hidden on the page, people leave them blank
    website: str = Field(default="", max_length=2000)        # the honeypot's old name; cached pages still send it

    def is_bot(self) -> bool:
        return bool(self.contact_extra.strip() or self.website.strip())

    def cleaned(self) -> tuple[str, str, str]:
        """(email, city, carrier), or a 422 whose detail the page can show as is."""
        email, city, carrier = self.email.strip(" ").lower(), self.city.strip(" ").lower(), self.carrier.strip(" ")
        if len(email) > 254 or len(email.partition("@")[0]) > 64 or not EMAIL_RE.fullmatch(email) \
                or city not in contributor.CITIES:
            raise HTTPException(422, "Enter a valid email and pick your city.")
        if len(carrier) > 40 or not carrier.isprintable():
            raise HTTPException(422, "Carrier must be a short name, like Jio or Airtel.")
        return email, city, carrier


def email_index(email: str) -> str:
    """Keyed hash of the mailbox: +tags (and Gmail's dots) are dropped, so aliases share one cooldown."""
    local, _, domain = email.partition("@")
    local = local.split("+")[0] or local
    if domain in ("gmail.com", "googlemail.com"):
        local, domain = local.replace(".", ""), "gmail.com"
    return hmac.new(contributor._subkey("interest-email-index-v1"), f"{local}@{domain}".encode(),
                    hashlib.sha256).hexdigest()


def _limit_ip(c: sqlite3.Connection, ip_key: str, now: int) -> None:
    """survey.rate_limit()'s "next slot" pattern, with a longer gap than its per-minute one."""
    k = f"interest_ip:{ip_key}"
    r = c.execute("SELECT at FROM rate WHERE k=?", (k,)).fetchone()
    slot = max(now, r["at"] if r else 0) + IP_GAP_MS
    if slot - now > IP_GAP_MS * IP_BURST:
        raise HTTPException(429, "Too many requests - try again in a few minutes.")
    c.execute("INSERT OR REPLACE INTO rate VALUES (?, ?)", (k, slot))


def save(ip_key: str, email: str, city: str, carrier: str) -> str | None:
    """Commit the lead and return its id; None if this mailbox already left one within the cooldown.
    Limits and insert are one BEGIN IMMEDIATE transaction, so parallel requests and workers can't slip past them.
    429 over a limit, 503 if the lead can't be encrypted or stored."""
    lead_id = "lead-" + secrets.token_hex(8)
    idx = email_index(email)  # 503 when the PII key isn't configured
    email_enc = contributor.encrypt(email, "interest_email", lead_id)
    carrier_enc = contributor.encrypt(carrier, "interest_carrier", lead_id) if carrier else None
    try:
        with db() as c:
            now = contributor.now_ms()
            _limit_ip(c, ip_key, now)
            if c.execute("SELECT 1 FROM contributor_leads WHERE email_idx=? AND created_at > ?",
                         (idx, now - RECIPIENT_COOLDOWN_MS)).fetchone():
                return None
            if c.execute("SELECT COUNT(*) FROM contributor_leads WHERE created_at > ?",
                         (now - GLOBAL_WINDOW_MS,)).fetchone()[0] >= GLOBAL_CAP:
                raise HTTPException(429, "Lots of sign-ups today - please try again tomorrow.")
            c.execute("INSERT INTO contributor_leads (id, email_idx, email_enc, carrier_enc, city, created_at) "
                      "VALUES (?,?,?,?,?,?)", (lead_id, idx, email_enc, carrier_enc, city, now))
    except (sqlite3.Error, OSError) as e:
        log.error("lead not stored: %s", type(e).__name__)
        raise HTTPException(503, "Couldn't save your details right now - please try again in a moment.") from None
    return lead_id


# ---------------------------------------------------------------- notifications
# Our own two threads rather than BackgroundTasks: a slow mail server can't use up the threads that serve requests.
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="interest")


class DeliveryError(Exception):
    """A failure whose message is a safe, fixed reason code."""


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, "").strip() or default


def _send_telegram(email: str, city: str, carrier: str) -> bool | str:
    """The internal n8n webhook acknowledges queueing, not Telegram delivery."""
    url = _env("IFC_ASIS_NOTIFY")
    if url:
        if not re.fullmatch(r"http://[a-z0-9-]+:[0-9]{1,5}/webhook/[a-fA-F0-9-]{36}", url):
            raise DeliveryError("config")
        # The owner's existing webhook accepts GET only. Send PII in JSON, never in the query string.
        message = f"New IsItFast contributor interest\nEmail: {email}\nCity: {city}"
        if carrier:
            message += f"\nCarrier: {carrier}"
        r = httpx.request("GET", url, timeout=10, trust_env=False, json={"message": message})
        if r.status_code != 200 or r.json().get("message") != "Workflow was started":
            raise DeliveryError("rejected")
        return "queued"
    token, chat = _env("TELEGRAM_BOT_TOKEN"), _env("TELEGRAM_CHAT_ID")
    if not token and not chat:
        return False
    if not token or not chat:
        raise DeliveryError("config")
    text = f"New IsItFast contributor interest\nEmail: {email}\nCity: {city}" + (f"\nCarrier: {carrier}" if carrier else "")
    r = httpx.post(f"https://api.telegram.org/bot{token}/sendMessage", timeout=10,
                   json={"chat_id": chat, "text": text, "disable_web_page_preview": True})
    if r.status_code != 200:
        raise DeliveryError(f"http_{r.status_code}")
    try:
        ok = r.json()["ok"] is True
    except (ValueError, KeyError, TypeError):
        ok = False
    if not ok:
        raise DeliveryError("rejected")
    return True


def _send_email(to: str, apk_ready: bool) -> bool:
    """True when the mail server accepted it, False when SMTP isn't set up. Never sends without verified TLS."""
    host = _env("SMTP_HOST")
    if not host:
        return False
    mode, user, password = _env("SMTP_TLS", "starttls").lower(), _env("SMTP_USER"), os.environ.get("SMTP_PASS", "")
    port = _env("SMTP_PORT", "465" if mode == "ssl" else "587")
    if mode not in ("starttls", "ssl") or not port.isdecimal() or bool(user) != bool(password):
        raise DeliveryError("config")
    if not apk_ready:
        raise DeliveryError("apk_missing")
    msg = EmailMessage()
    msg["From"] = _env("SMTP_FROM", user or "isitfast@localhost")
    msg["To"] = to
    msg["Subject"] = "Your IsItFast Contributor app"
    msg["Date"] = formatdate()
    msg["Message-ID"] = make_msgid(domain="isitfast.space")
    msg.set_content(
        "Thanks for signing up to map India's internet!\n\n"
        f"Download the IsItFast Contributor app (Android):\n{APK_LINK}\n\n"
        "1. Install it (allow installs from this source if Android asks).\n"
        "2. Open it and sign up with your city and carrier.\n"
        "3. I review your profile, then you can start earning.\n\n"
        "It is coming soon on the Google Play Store too.\n\n"
        "Didn't ask for this? Ignore this email.\n\n"
        "- IsItFast  https://isitfast.space")
    tls = ssl.create_default_context()  # verifies the certificate chain and hostname
    accepted = False
    try:
        with (smtplib.SMTP_SSL(host, int(port), timeout=15, context=tls) if mode == "ssl"
              else smtplib.SMTP(host, int(port), timeout=15)) as s:
            if mode == "starttls":
                s.starttls(context=tls)  # raises if the server doesn't offer it
            if user:
                s.login(user, password)
            s.send_message(msg)
            accepted = True
    except (smtplib.SMTPException, OSError):
        if not accepted:  # an error while saying goodbye doesn't undo the delivery
            raise
    return True


def _attempt(channel: str, lead_id: str, metric, send, *args) -> None:
    """Run one send and store its outcome; failures are logged and counted as reason codes only."""
    status, error = "sent", None
    try:
        outcome = send(*args)
        if outcome == "queued":
            status = "queued"
        elif not outcome:
            status = "skipped"
    except DeliveryError as e:
        status, error = "failed", str(e)
    except Exception as e:  # noqa: BLE001 - one channel must not take down the other
        code = getattr(e, "smtp_code", None)
        status, error = "failed", type(e).__name__ + (f"_{code}" if isinstance(code, int) else "")
    metric(f"interest_{channel}", status)
    if error:
        log.warning("%s for %s failed: %s", channel, lead_id, error)
    try:
        with db() as c:
            c.execute(f"UPDATE contributor_leads SET {channel}_status=?, {channel}_error=? WHERE id=?",
                      (status, error, lead_id))
    except (sqlite3.Error, OSError) as e:
        metric("interest_status", "not_stored")
        log.error("%s status for %s not stored: %s", channel, lead_id, type(e).__name__)


def _deliver(lead_id: str, email: str, city: str, carrier: str, apk_ready: bool, metric) -> None:
    _attempt("telegram", lead_id, metric, _send_telegram, email, city, carrier)
    _attempt("email", lead_id, metric, _send_email, email, apk_ready)


def notify(lead_id: str, email: str, city: str, carrier: str, apk_ready: bool, metric) -> None:
    """Queue the notifications and return at once. The lead is already safe, so this never raises."""
    try:
        _pool.submit(_deliver, lead_id, email, city, carrier, apk_ready, metric)
    except RuntimeError:  # the process is shutting down
        metric("interest_status", "not_queued")
        log.error("notifications for %s not queued", lead_id)


# ---------------------------------------------------------------- owner CLI
def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m app.interest")
    ap.add_argument("command", choices=["list", "erase"])
    ap.add_argument("lead_id", nargs="?")
    args = ap.parse_args(argv)
    if args.command == "erase":
        if not args.lead_id:
            ap.error("erase requires the exact lead ID")
        with db() as c:
            if not c.execute("DELETE FROM contributor_leads WHERE id=?", (args.lead_id,)).rowcount:
                ap.error("no matching lead")
        print("Lead erased from the active database.")
        return
    if args.lead_id:
        ap.error("list takes no arguments")
    with db() as c:
        rows = c.execute("SELECT * FROM contributor_leads ORDER BY created_at").fetchall()
    for r in rows:
        carrier = contributor.decrypt(r["carrier_enc"], "interest_carrier", r["id"]) if r["carrier_enc"] else "-"
        state = " ".join(f"{ch}={r[ch + '_status']}" + (f"({r[ch + '_error']})" if r[ch + "_error"] else "")
                         for ch in ("telegram", "email"))
        print(time.strftime("%Y-%m-%d %H:%M", time.localtime(r["created_at"] / 1000)), r["id"],
              contributor.decrypt(r["email_enc"], "interest_email", r["id"]), r["city"], carrier, state, sep="  ")


if __name__ == "__main__":
    main()
