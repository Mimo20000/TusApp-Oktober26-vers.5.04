import ipaddress
import logging
import os
import re
from html.parser import HTMLParser
from urllib.parse import urlparse

import httpx

import config  # noqa: F401  ensures .env is loaded

logger = logging.getLogger(__name__)

# Emergent managed email proxy. This is a CONSTANT — never read it from the
# environment, so it survives deployment.
EMAIL_BASE_URL = "https://integrations.emergentagent.com"
EMAIL_KEY = os.environ.get("EMERGENT_EMAIL_KEY", "")
EMAIL_FROM_NAME = os.environ.get("EMAIL_FROM_NAME", "TuS Oberhausen II")
EMAIL_REPLY_TO = os.environ.get("EMAIL_REPLY_TO")


# ─── Guardrail gate (structural defense-in-depth for G2 + G3) ────────────────
_SHORTENERS = ("bit.ly", "tinyurl.com", "t.co", "is.gd", "cutt.ly", "goo.gl", "rebrand.ly")
_CRED_ASK = ("reply with your password", "reply with the code", "send your password", "cvv",
             "send us your password", "enter your password below", "confirm your card number",
             "your full card number", "seed phrase", "recovery phrase", "verify your card",
             "social security number", "confirm your bank details")
_HOSTISH = re.compile(r"\b(?:https?://)?((?:[a-z0-9-]+\.)+[a-z]{2,})", re.I)


def _host_ok(host: str) -> bool:
    if not host or "xn--" in host:
        return False
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        pass
    return not any(host == s or host.endswith("." + s) for s in _SHORTENERS)


def _same_site(shown: str, real: str) -> bool:
    return shown == real or real.endswith("." + shown) or shown.endswith("." + real)


class _EmailScan(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags, self.urls, self.anchors = set(), [], []
        self._href, self._text = None, []

    def handle_starttag(self, tag, attrs):
        self.tags.add(tag.lower())
        self.urls += [v for k, v in attrs if k.lower() in ("href", "src") and v]
        if tag.lower() == "a":
            self._href = dict((k.lower(), v) for k, v in attrs).get("href")
            self._text = []

    def handle_data(self, data):
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag.lower() == "a" and self._href is not None:
            self.anchors.append((self._href, "".join(self._text)))
            self._href, self._text = None, []


def _assert_safe_email(subject: str, html: str) -> None:
    scan = _EmailScan()
    scan.feed(html)
    if scan.tags & {"form", "input", "textarea", "select"}:
        raise ValueError("No forms or input fields in email (G2)")
    body = f"{subject}\n{html}".lower()
    for p in _CRED_ASK:
        if p in body:
            raise ValueError(f"Email asks the recipient for credentials: {p!r} (G2)")
    for url in scan.urls:
        low = url.strip().lower()
        if low.startswith(("mailto:", "tel:", "cid:", "#")):
            continue
        if not low.startswith("https://"):
            raise ValueError(f"Email links/assets must be absolute https: {url!r} (G3)")
        host = urlparse(low).hostname or ""
        if not _host_ok(host) or urlparse(low).username is not None:
            raise ValueError(f"Shortened, numeric-host or credential-bearing URL: {url!r} (G3)")
    for href, text in scan.anchors:
        real = urlparse(href.strip().lower()).hostname or ""
        if not real:
            continue
        for m in _HOSTISH.finditer(text):
            if not _same_site(m.group(1).lower(), real):
                raise ValueError(f"Anchor text {m.group(1)!r} ≠ real link host {real!r} (G3)")


def _send_email(to: str, subject: str, html: str) -> None:
    """Send a single transactional email via the Emergent managed proxy (sync)."""
    _assert_safe_email(subject, html)  # G2/G3 gate — never skip
    if not EMAIL_KEY:
        logger.warning("EMERGENT_EMAIL_KEY not set — email to %s not sent", to)
        return
    payload = {"to": [to], "subject": subject, "html": html, "from_name": EMAIL_FROM_NAME}
    if EMAIL_REPLY_TO:
        payload["contact_email"] = EMAIL_REPLY_TO
    try:
        with httpx.Client(timeout=30) as client:
            resp = client.post(
                f"{EMAIL_BASE_URL}/api/v1/email/send",
                headers={"X-Email-Key": EMAIL_KEY},
                json=payload,
            )
        resp.raise_for_status()
        logger.info("Email sent to %s (%s)", to, resp.json().get("id"))
    except httpx.HTTPStatusError as e:
        try:
            code = e.response.json().get("code", "")
            msg = e.response.json().get("message", "")
        except ValueError:
            code, msg = "", ""
        if code in ("insufficient_credits", "integration_disabled", "daily_limit_reached"):
            logger.warning("Email paused: %s (%s): %s", code, e.response.status_code, msg)
        else:
            logger.error("Email send failed: %s %s", e.response.status_code, e.response.text)
    except Exception as e:
        logger.warning("Failed to send email to %s: %s", to, e)


def send_reset_code(email: str, code: str, name: str):
    """Sends the 6-digit password reset code. Runs as a background task."""
    first = (name or "").split()[0] if name else "Sportsfreund"
    html = f"""
    <div style="font-family:Arial,Helvetica,sans-serif;max-width:480px;margin:0 auto">
      <h2 style="color:#DA291C">TuS Oberhausen II</h2>
      <p>Hallo {first},</p>
      <p>du hast angefordert, dein Passwort zurückzusetzen. Dein Code lautet:</p>
      <p style="font-size:32px;font-weight:bold;letter-spacing:6px;color:#DA291C;
                background:#FEECEB;padding:16px 24px;border-radius:12px;text-align:center">
        {code}
      </p>
      <p>Gib diesen Code in der App ein, um ein neues Passwort zu vergeben.
         Der Code ist 15 Minuten gültig.</p>
      <p style="color:#8A8A8E;font-size:13px">
         Falls du das nicht warst, kannst du diese E-Mail ignorieren.
         Die TuS Oberhausen II App fragt dich niemals per E-Mail nach deinem Passwort.</p>
    </div>
    """
    _send_email(email, "Passwort zurücksetzen – Dein Code", html)


def send_rsvp_reminder(email: str, name: str, event: dict, hours_left: int) -> None:
    """Reminder for a player who hasn't answered zusagen/absagen yet.

    Called synchronously from ``reminders.check_and_send_rsvp_reminders`` after
    the atomic upsert marker was inserted, so we're guaranteed to fire at most
    once per (event, player, 3h-slot).
    """
    first = (name or "").split()[0] if name else "Sportsfreund"
    kind = event.get("type") or "Termin"
    opponent = (event.get("opponent") or "").strip()
    title = f"Spiel vs. {opponent}" if kind == "Spiel" and opponent else kind
    date = event.get("date") or ""
    try:
        y, m, d = date.split("-")
        date_de = f"{d}.{m}.{y}"
    except ValueError:
        date_de = date
    time_s = event.get("time") or ""
    location = (event.get("location") or "").strip()
    when = f"{date_de} um {time_s} Uhr" if time_s else date_de
    where_line = f"<p><strong>Ort:</strong> {location}</p>" if location else ""

    if hours_left <= 6:
        urgency = "🚨 Nur noch wenige Stunden – bitte JETZT abstimmen"
    elif hours_left <= 24:
        urgency = f"⏰ In {hours_left} Stunden geht's los"
    elif hours_left > 48:
        urgency = f"📅 In {round(hours_left / 24)} Tagen ist der nächste Termin"
    else:
        urgency = f"📅 In {hours_left} Stunden ist der nächste Termin"

    html = f"""
    <div style="font-family:Arial,Helvetica,sans-serif;max-width:480px;margin:0 auto">
      <h2 style="color:#DA291C;margin-bottom:4px">TuS Oberhausen II</h2>
      <p style="color:#8A8A8E;margin-top:0">{urgency}</p>
      <p>Hallo {first},</p>
      <p>du hast beim folgenden Termin noch <strong>nicht abgestimmt</strong>:</p>
      <div style="background:#FEECEB;border-left:4px solid #DA291C;padding:14px 18px;border-radius:8px;margin:14px 0">
        <p style="margin:0;font-size:16px;font-weight:bold;color:#1A1A1A">{title}</p>
        <p style="margin:6px 0 0 0;color:#4A4A4A"><strong>Wann:</strong> {when}</p>
        {where_line}
      </div>
      <p>Bitte öffne die App und tippe auf <strong>Zusagen</strong> oder <strong>Absagen</strong>,
         damit dein Team planen kann.</p>
      <p style="color:#8A8A8E;font-size:12px;margin-top:24px">
         Du bekommst höchstens 4 Erinnerungen pro Termin (4 Tage, 2 Tage, 1 Tag und 6 Stunden vorher), nie nachts.
         Sobald du geantwortet hast, hört sie automatisch auf.
      </p>
    </div>
    """
    _send_email(email, f"⏰ Bitte abstimmen: {title} – {when}", html)
