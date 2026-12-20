"""Email invitations via SMTP + .ics, driven by the transactional outbox.

* The booking transaction only INSERTs outbox rows -> slot blocking never depends on SMTP.
* The worker claims rows with FOR UPDATE SKIP LOCKED (safe with many workers), sends,
  and retries with exponential backoff up to MAX_ATTEMPTS, then marks them failed.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import html
import logging
from email.message import EmailMessage
from zoneinfo import ZoneInfo

import aiosmtplib

from ..core.config import Settings, get_settings
from ..core.db import Database
from .gmail import GoogleConnector

log = logging.getLogger("meetops.outbox")
MAX_ATTEMPTS = 5


def _fmt(d: dt.datetime) -> str:
    """UTC timestamp in iCalendar format (YYYYMMDDTHHMMSSZ)."""
    return d.astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _esc(s: str) -> str:
    """Escape text for an iCalendar property value."""
    return s.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def build_ics(m: dict, attendee_email: str, sequence: int, method: str, sender: str) -> str:
    """Same UID on every update + increasing SEQUENCE => calendar apps update/cancel the SAME event."""
    return "\r\n".join([
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//MeetOps AI//EN", "CALSCALE:GREGORIAN", f"METHOD:{method}",
        "BEGIN:VEVENT",
        f"UID:meeting-{m['id']}@meetops.ai",
        f"SEQUENCE:{sequence}",
        f"DTSTAMP:{_fmt(m['updated_at'])}",
        f"DTSTART:{_fmt(m['start_at'])}",
        f"DTEND:{_fmt(m['end_at'])}",
        f"SUMMARY:{_esc(m['title'])}",
        f"LOCATION:{m['join_url']}",
        f"DESCRIPTION:{_esc('Join: ' + m['join_url'])}",
        f"ORGANIZER;CN={_esc(m['organizer_name'])}:mailto:{sender}",
        f"ATTENDEE;RSVP=TRUE;PARTSTAT=NEEDS-ACTION:mailto:{attendee_email}",
        "STATUS:CANCELLED" if method == "CANCEL" else "STATUS:CONFIRMED",
        "END:VEVENT", "END:VCALENDAR", ""])


def _local(d: dt.datetime, tz: str) -> dt.datetime:
    """Convert to the recipient's time zone, falling back to UTC for an unknown zone name."""
    try:
        return d.astimezone(ZoneInfo(tz))
    except Exception:
        return d.astimezone(dt.timezone.utc)


def _when(m: dict, tz: str) -> tuple[str, str]:
    """('Thursday, 17 December 2026', '3:00 PM - 3:30 PM IST') in the RECIPIENT's timezone."""
    s, e = _local(m["start_at"], tz), _local(m["end_at"], tz)
    day = f"{s:%A}, {s.day} {s:%B %Y}"
    return day, f"{s:%I:%M %p}".lstrip("0") + " - " + f"{e:%I:%M %p %Z}".lstrip("0")


def _subject(kind: str, m: dict, tz: str) -> str:
    """Subject line for an invite, update or cancel message in the recipient's local time."""
    s = _local(m["start_at"], tz)
    short = f"{s:%a} {s.day} {s:%b}, " + f"{s:%I:%M %p %Z}".lstrip("0")
    return {"invite": f"Invitation: {m['title']} - {short} (with {m['organizer_name']})",
            "update": f"Rescheduled: {m['title']} - now {short}",
            "cancel": f"Cancelled: {m['title']} - was {short}"}[kind]


def build_message(row, m: dict, sender: str, recipient: dict | None = None,
                  attendees: list[str] | None = None) -> EmailMessage:
    """Build the e-mail (plain text, HTML and an .ics attachment) for one outbox row."""
    kind = row["kind"]
    method = "CANCEL" if kind == "cancel" else "REQUEST"
    recipient = recipient or {}
    tz = recipient.get("timezone") or "UTC"
    first = (recipient.get("name") or row["recipient_email"].split("@")[0]).split()[0]
    day, span = _when(m, tz)
    others = [a for a in (attendees or []) if a != recipient.get("name")]
    who = ", ".join(others) if others else m["organizer_name"]
    intro = {
        "invite": f"{m['organizer_name']} has scheduled a meeting with you: {m['title']}.",
        "update": f"{m['organizer_name']} has rescheduled \"{m['title']}\". Please note the new time below; "
                  "your calendar entry has been updated.",
        "cancel": f"{m['organizer_name']} has cancelled \"{m['title']}\". Your calendar entry has been removed.",
    }[kind]
    reason = (m.get("cancel_reason") or "").strip() if kind == "cancel" else ""
    if reason.lower() == "user request":
        reason = ""
    outro = ("Your time is free again. No action is needed." if kind == "cancel" else
             "A calendar invite (.ics) is attached. Accepting it adds the meeting to your calendar. "
             "If this time does not work, reply to " + m["organizer_name"] + " to find another slot.")

    rows = [("Meeting", m["title"]), ("Date", day), ("Time", f"{span} (your timezone: {tz})"),
            ("Organizer", m["organizer_name"]), ("With", who)]
    if kind != "cancel":
        rows.append(("Join", m["join_url"]))
    if reason:
        rows.append(("Reason", reason))

    text = f"Hi {first},\n\n{intro}\n\n" + "\n".join(f"{k}: {v}" for k, v in rows) + f"\n\n{outro}\n\nRegards,\nMeetOps AI\n"

    colour = "#b42318" if kind == "cancel" else "#175cd3"
    trs = "".join(
        f'<tr><td style="padding:6px 16px 6px 0;color:#667085;white-space:nowrap">{html.escape(k)}</td>'
        f'<td style="padding:6px 0;color:#101828">'
        + (f'<a href="{html.escape(v)}" style="color:{colour}">{html.escape(v)}</a>' if k == "Join" else html.escape(v))
        + "</td></tr>" for k, v in rows)
    button = ("" if kind == "cancel" else
              f'<p style="margin:20px 0"><a href="{html.escape(m["join_url"])}" style="background:{colour};color:#fff;'
              'padding:10px 18px;border-radius:6px;text-decoration:none;font-weight:600">Join meeting</a></p>')
    body_html = (f'<div style="font-family:Arial,Helvetica,sans-serif;max-width:560px;margin:auto;color:#101828">'
                 f'<div style="border-top:4px solid {colour};padding-top:16px">'
                 f'<p>Hi {html.escape(first)},</p><p>{html.escape(intro)}</p>'
                 f'<table style="border-collapse:collapse;font-size:14px">{trs}</table>{button}'
                 f'<p style="font-size:14px">{html.escape(outro)}</p>'
                 f'<p style="font-size:12px;color:#667085">Sent automatically by MeetOps AI</p></div></div>')

    msg = EmailMessage()
    msg["From"] = f"MeetOps AI <{sender}>"
    msg["To"] = row["recipient_email"]
    msg["Subject"] = _subject(kind, m, tz)
    msg.set_content(text)
    msg.add_alternative(body_html, subtype="html")
    msg.add_attachment(build_ics(m, row["recipient_email"], row["ics_sequence"], method, sender).encode(),
                       maintype="text", subtype="calendar", params={"method": method, "charset": "UTF-8"},
                       filename="invite.ics")
    return msg


class OutboxWorker:
    """Background worker that delivers queued notifications with retry, backoff and a dead-letter state."""
    def __init__(self, db: Database, settings: Settings | None = None):
        self.db, self.s = db, settings or get_settings()
        self._task: asyncio.Task | None = None
        self.google = GoogleConnector(db, self.s)
        from .google_login import GoogleLogin
        self.login = GoogleLogin(db, self.s)

    async def _send(self, msg: EmailMessage) -> None:
        """Deliver one message through the configured backend (SMTP, Resend or SES)."""
        if self.s.email_backend == "resend":           # Resend HTTPS API: any recipient once the sending domain is verified
            await self._send_resend(msg)
            return
        if self.s.email_backend == "ses":              # Amazon SES (IAM role credentials; no password in config)
            await asyncio.to_thread(self._send_ses, msg)
            return
        await aiosmtplib.send(msg, hostname=self.s.smtp_host, port=self.s.smtp_port,
                              username=self.s.smtp_user or None, password=self.s.smtp_pass or None,
                              start_tls=self.s.smtp_starttls, timeout=15)

    async def _send_resend(self, msg: EmailMessage) -> None:
        """Send through the Resend HTTPS API."""
        import base64
        import httpx
        if not self.s.resend_api_key or not self.s.resend_from:
            raise RuntimeError("RESEND_API_KEY and RESEND_FROM must be set for EMAIL_BACKEND=resend")
        body = msg.get_body(preferencelist=("html", "plain"))
        atts = [{"filename": p.get_filename() or "invite.ics", "content": base64.b64encode(p.get_payload(decode=True)).decode()}
                for p in msg.iter_attachments()]
        payload = {"from": self.s.resend_from, "to": [msg["To"]], "subject": msg["Subject"]}
        payload["html" if body is not None and body.get_content_type() == "text/html" else "text"] = \
            body.get_content() if body is not None else ""
        if atts:
            payload["attachments"] = atts
        async with httpx.AsyncClient(timeout=20) as h:
            r = await h.post("https://api.resend.com/emails", json=payload,
                             headers={"Authorization": f"Bearer {self.s.resend_api_key}"})
        if r.status_code >= 300:
            raise RuntimeError(f"Resend rejected the email ({r.status_code}): {r.text[:200]}")

    def _send_ses(self, msg: EmailMessage) -> None:
        """Send through Amazon SES; blocking, so it is run in a worker thread."""
        import boto3
        boto3.client("sesv2", region_name=self.s.ses_region).send_email(
            FromEmailAddress=self.s.sender_email, Destination={"ToAddresses": [msg["To"]]},
            Content={"Raw": {"Data": msg.as_bytes()}})

    async def _via_calendar(self, c, r, m) -> bool:
        """True if this outbox row was handled by Google Calendar (event created/moved/deleted with sendUpdates=all, so
        Google emails the guests). The meeting row is locked so concurrent workers never double-create the event."""
        if not await self.login.can_write_events(m["organizer_id"]):
            return False
        m = await c.fetchrow("SELECT m.*, u.name AS organizer_name FROM meetings m JOIN users u ON u.id=m.organizer_id "
                             "WHERE m.id=$1 FOR UPDATE OF m", r["meeting_id"])
        if r["ics_sequence"] <= m["gcal_synced_version"]:
            return True
        emails = [x["email"] for x in await c.fetch(
            "SELECT u.email FROM meeting_members mm JOIN users u ON u.id=mm.user_id "
            "WHERE mm.meeting_id=$1 AND mm.role <> 'organizer' ORDER BY u.email", r["meeting_id"])]
        ev = await self.login.sync_event(m["organizer_id"], dict(m), emails)
        await c.execute("UPDATE meetings SET gcal_event_id=$2, gcal_synced_version=$3 WHERE id=$1",
                        r["meeting_id"], ev, m["version"])
        log.info("outbox %s synced to Google Calendar of user %s (event %s)", r["id"], m["organizer_id"], ev)
        return True

    async def process_once(self, batch: int = 10) -> int:
        """Claim up to `batch` pending rows (FOR UPDATE SKIP LOCKED), deliver them, and record sent or retry; returns how many were handled."""
        n = 0
        async with self.db.rw.acquire() as c, c.transaction():
            rows = await c.fetch(
                "SELECT * FROM notification_outbox WHERE status='pending' AND next_attempt_at <= now() "
                "ORDER BY id FOR UPDATE SKIP LOCKED LIMIT $1", batch)
            for r in rows:
                m = await c.fetchrow(
                    "SELECT m.*, u.name AS organizer_name FROM meetings m JOIN users u ON u.id=m.organizer_id "
                    "WHERE m.id=$1", r["meeting_id"])
                try:
                    if await self._via_calendar(c, r, m):      # Google Calendar sent (or already sent) this invitation
                        await c.execute("UPDATE notification_outbox SET status='sent', sent_at=now(), attempts=attempts+1, "
                                        "last_error=NULL WHERE id=$1", r["id"])
                        n += 1
                        continue
                    rcpt = await c.fetchrow("SELECT name, timezone FROM users WHERE lower(email)=lower($1)",
                                            r["recipient_email"])
                    names = [x["name"] for x in await c.fetch(
                        "SELECT u.name FROM meeting_members mm JOIN users u ON u.id=mm.user_id "
                        "WHERE mm.meeting_id=$1 ORDER BY (mm.role='organizer') DESC, u.name", r["meeting_id"])]
                    msg = build_message(r, dict(m), self.s.sender_email, dict(rcpt) if rcpt else None, names)
                    if await self.google.has(m["organizer_id"]):      # organiser connected Gmail: send AS them
                        sender = await self.google.send(m["organizer_id"], msg, m["organizer_name"])
                        log.info("outbox %s sent via Gmail as %s to %s", r["id"], sender, r["recipient_email"])
                    else:
                        await self._send(msg)
                        log.info("outbox %s sent via %s to %s", r["id"], self.s.email_backend, r["recipient_email"])
                    await c.execute("UPDATE notification_outbox SET status='sent', sent_at=now(), attempts=attempts+1, "
                                    "last_error=NULL WHERE id=$1", r["id"])
                except Exception as e:
                    attempts = r["attempts"] + 1
                    status = "failed" if attempts >= MAX_ATTEMPTS else "pending"
                    await c.execute(
                        "UPDATE notification_outbox SET attempts=$2, status=$3, last_error=$4, "
                        "next_attempt_at = clock_timestamp() + ($5 || ' seconds')::interval WHERE id=$1",
                        r["id"], attempts, status, f"{type(e).__name__}: {e}"[:500], str(min(2 ** attempts, 300)))
                    log.warning("outbox %s failed attempt %s: %s", r["id"], attempts, e)
                n += 1
        return n

    async def _loop(self) -> None:
        """Poll the outbox forever, sleeping when it is empty and surviving individual errors."""
        while True:
            try:
                if await self.process_once() == 0:
                    await asyncio.sleep(2)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("outbox loop error")
                await asyncio.sleep(5)

    def start(self) -> None:
        """Start the polling loop as a background task."""
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        """Cancel the polling loop and wait for it to end."""
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
