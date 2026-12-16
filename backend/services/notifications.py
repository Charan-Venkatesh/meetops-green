"""Email invitations via SMTP + .ics, driven by the transactional outbox.

* The booking transaction only INSERTs outbox rows -> slot blocking never depends on SMTP.
* The worker claims rows with FOR UPDATE SKIP LOCKED (safe with many workers), sends,
  and retries with exponential backoff up to MAX_ATTEMPTS, then marks them failed.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
from email.message import EmailMessage

import aiosmtplib

from ..core.config import Settings, get_settings
from ..core.db import Database

log = logging.getLogger("meetops.outbox")
MAX_ATTEMPTS = 5


def _fmt(d: dt.datetime) -> str:
    return d.astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _esc(s: str) -> str:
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


def build_message(row, m: dict, sender: str) -> EmailMessage:
    method = "CANCEL" if row["kind"] == "cancel" else "REQUEST"
    subject = {"invite": "Invitation", "update": "Updated invitation", "cancel": "Cancelled"}[row["kind"]]
    msg = EmailMessage()
    msg["From"] = f"MeetOps AI <{sender}>"
    msg["To"] = row["recipient_email"]
    msg["Subject"] = f"{subject}: {m['title']}"
    when = f"{m['start_at']:%a %d %b %Y %H:%M} - {m['end_at']:%H:%M} UTC"
    body = f"{m['title']}\nOrganizer: {m['organizer_name']}\nWhen: {when}\n"
    body += "This meeting was cancelled.\n" if method == "CANCEL" else f"Join: {m['join_url']}\n"
    msg.set_content(body)
    msg.add_attachment(build_ics(m, row["recipient_email"], row["ics_sequence"], method, sender).encode(),
                       maintype="text", subtype="calendar", params={"method": method, "charset": "UTF-8"},
                       filename="invite.ics")
    return msg


class OutboxWorker:
    def __init__(self, db: Database, settings: Settings | None = None):
        self.db, self.s = db, settings or get_settings()
        self._task: asyncio.Task | None = None

    async def _send(self, msg: EmailMessage) -> None:
        await aiosmtplib.send(msg, hostname=self.s.smtp_host, port=self.s.smtp_port,
                              username=self.s.smtp_user or None, password=self.s.smtp_pass or None,
                              start_tls=self.s.smtp_starttls, timeout=15)

    async def process_once(self, batch: int = 10) -> int:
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
                    await self._send(build_message(r, dict(m), self.s.sender_email))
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
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
