import asyncio
import datetime as dt
import email
from email import policy

import pytest
from aiosmtpd.controller import Controller

from backend.core.config import Settings
from backend.services.appointments import AppointmentService
from backend.services.notifications import MAX_ATTEMPTS, OutboxWorker
from tests.conftest import at


class Inbox:
    def __init__(self):
        self.messages = []

    async def handle_DATA(self, server, session, envelope):
        self.messages.append(email.message_from_bytes(envelope.content, policy=policy.default))
        return "250 OK"


@pytest.fixture
def smtp():
    inbox = Inbox()
    ctl = Controller(inbox, hostname="127.0.0.1", port=8026)
    ctl.start()
    yield inbox
    ctl.stop()


def worker(db, port=8026):
    s = Settings()
    object.__setattr__(s, "smtp_host", "127.0.0.1")
    object.__setattr__(s, "smtp_port", port)
    return OutboxWorker(db, s)


def ics_of(msg):
    part = next(p for p in msg.iter_attachments())
    return part.get_content(), part.get_content_type(), part.get_param("method")


async def test_book_reschedule_cancel_send_real_emails_with_ics(db, alice, smtp):
    svc, w = AppointmentService(db), worker(db)
    m = await svc.book(alice, "Roadmap", at(1, 10), at(1, 10, 30), ["rahul@example.com"])
    await svc.reschedule(alice, m["id"], at(1, 14), at(1, 14, 30))
    await svc.cancel(alice, m["id"])
    assert await w.process_once() == 3
    assert len(smtp.messages) == 3
    seqs, methods = [], []
    for msg in smtp.messages:
        body, ctype, method = ics_of(msg)
        assert ctype == "text/calendar" and msg["To"] == "rahul@example.com"
        assert f"UID:meeting-{m['id']}@meetops.ai" in body                       # same UID => calendar updates the same event
        seqs.append(int(next(l for l in body.splitlines() if l.startswith("SEQUENCE:")).split(":")[1]))
        methods.append(method)
    assert seqs == [0, 1, 2] and methods == ["REQUEST", "REQUEST", "CANCEL"]
    assert m["join_url"] in smtp.messages[0].get_body(("plain",)).get_content()
    assert await db.rw.fetchval("SELECT count(*) FROM notification_outbox WHERE status='sent'") == 3


async def test_smtp_down_retries_with_backoff_then_dead_letters(db, alice):
    svc = AppointmentService(db)
    m = await svc.book(alice, "Retry", at(1, 10), at(1, 10, 30), ["rahul@example.com"])
    w = worker(db, port=9)                      # nothing listens here
    await w.process_once()
    row = await db.rw.fetchrow("SELECT status, attempts, last_error, next_attempt_at FROM notification_outbox")
    assert row["status"] == "pending" and row["attempts"] == 1 and row["last_error"]
    assert row["next_attempt_at"] > dt.datetime.now(dt.timezone.utc)           # backoff applied
    assert await w.process_once() == 0                                          # not due yet
    for _ in range(MAX_ATTEMPTS):
        await db.rw.execute("UPDATE notification_outbox SET next_attempt_at = now() WHERE status='pending'")
        await w.process_once()
    assert await db.rw.fetchval("SELECT status FROM notification_outbox") == "failed"
    assert (await svc.get(alice, m["id"]))["status"] == "scheduled"            # booking is unaffected by email trouble


async def test_failed_send_recovers_when_smtp_returns(db, alice, smtp):
    svc = AppointmentService(db)
    await svc.book(alice, "Recover", at(1, 10), at(1, 10, 30), ["rahul@example.com"])
    await worker(db, port=9).process_once()
    await db.rw.execute("UPDATE notification_outbox SET next_attempt_at = now()")
    await worker(db).process_once()
    assert len(smtp.messages) == 1
    assert await db.rw.fetchval("SELECT status FROM notification_outbox") == "sent"


async def test_two_workers_never_send_the_same_email_twice(db, alice, smtp):
    svc = AppointmentService(db)
    for i in range(6):
        await svc.book(alice, f"m{i}", at(1 + i, 10), at(1 + i, 10, 30), ["rahul@example.com"])
    await asyncio.gather(*[worker(db).process_once(batch=3) for _ in range(4)])
    await worker(db).process_once(batch=10)
    assert len(smtp.messages) == 6
    assert await db.rw.fetchval("SELECT count(*) FROM notification_outbox WHERE status='sent'") == 6


async def test_email_content_is_contextual_and_in_recipient_timezone(db, alice, smtp):
    svc = AppointmentService(db)
    m = await svc.book(alice, "Project kickoff", at(1, 10), at(1, 10, 30), ["rahul@example.com"])
    await svc.reschedule(alice, m["id"], at(1, 14), at(1, 14, 30))
    await svc.cancel(alice, m["id"], "Client postponed the launch")
    await worker(db).process_once()
    inv, upd, can = smtp.messages
    assert inv["Subject"].startswith("Invitation: Project kickoff") and "Alice Johnson" in inv["Subject"]
    assert upd["Subject"].startswith("Rescheduled: Project kickoff")
    assert can["Subject"].startswith("Cancelled: Project kickoff")
    plain = inv.get_body(("plain",)).get_content()
    assert plain.startswith("Hi Rahul,") and "Alice Johnson" in plain and m["join_url"] in plain
    assert "Asia/Kolkata" in plain or "your timezone" in plain
    html_part = inv.get_body(("html",)).get_content()
    assert "Join meeting" in html_part and m["join_url"] in html_part
    cancel_plain = can.get_body(("plain",)).get_content()
    assert "Client postponed the launch" in cancel_plain and "Join:" not in cancel_plain


async def test_email_html_escapes_hostile_titles(db, alice, smtp):
    await AppointmentService(db).book(alice, "<script>alert(1)</script>", at(1, 10), at(1, 10, 30), ["rahul@example.com"])
    await worker(db).process_once()
    assert "<script>" not in smtp.messages[0].get_body(("html",)).get_content()
