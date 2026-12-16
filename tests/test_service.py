import asyncio
import datetime as dt

import pytest

from backend.core.errors import ConflictError, NotFoundError, PermissionDeniedError, ValidationError
from backend.services.appointments import AppointmentService
from tests.conftest import at


@pytest.fixture
def svc(db):
    return AppointmentService(db)


async def book(svc, who, title="Sync", day=1, hour=10, dur=30, emails=("rahul@example.com",), **kw):
    s = at(day, hour)
    return await svc.book(who, title, s, s + dt.timedelta(minutes=dur), list(emails), **kw)


async def test_book_creates_meeting_members_slots_and_outbox(svc, alice, db):
    m = await book(svc, alice, emails=["rahul@example.com", "priya@example.com"])
    assert m["status"] == "scheduled" and m["join_url"].startswith("https://meet.jit.si/meetops-")
    assert {x["email"] for x in m["members"]} == {"alice@example.com", "rahul@example.com", "priya@example.com"}
    assert await db.rw.fetchval("SELECT count(*) FROM member_slots WHERE meeting_id=$1", m["id"]) == 3
    out = await db.rw.fetch("SELECT recipient_email, kind, ics_sequence FROM notification_outbox ORDER BY id")
    assert {(r["recipient_email"], r["kind"], r["ics_sequence"]) for r in out} == {
        ("rahul@example.com", "invite", 0), ("priya@example.com", "invite", 0)}


async def test_naive_datetime_is_interpreted_in_callers_timezone(svc, alice):
    day = (dt.datetime.now() + dt.timedelta(days=3)).date()
    m = await svc.book(alice, "TZ", f"{day}T10:00:00", f"{day}T10:30:00", [])
    assert m["start_local"].startswith(f"{day}T10:00") and m["start_local"].endswith("+05:30")


@pytest.mark.parametrize("kwargs, exc", [
    (dict(title=""), ValidationError),
    (dict(title="x" * 201), ValidationError),
    (dict(dur=-5), ValidationError),
    (dict(dur=9 * 60), ValidationError),
    (dict(day=-1), ValidationError),
    (dict(emails=["not-an-email"]), ValidationError),
    (dict(emails=["ghost@nowhere.com"]), NotFoundError),
])
async def test_validation(svc, alice, kwargs, exc):
    with pytest.raises(exc):
        await book(svc, alice, **kwargs)


async def test_double_booking_is_rejected_with_who_and_alternatives(svc, alice, sam):
    await book(svc, alice, emails=["rahul@example.com"])
    with pytest.raises(ConflictError) as e:
        await book(svc, sam, title="Clash", emails=["rahul@example.com"])
    assert "Rahul" in e.value.message
    assert e.value.details["busy"][0]["email"] == "rahul@example.com"
    assert len(e.value.details["suggested_slots"]) >= 1


async def test_failed_booking_leaves_no_rows_and_no_email(svc, alice, sam, db):
    await book(svc, alice, emails=["rahul@example.com"])
    with pytest.raises(ConflictError):
        await book(svc, sam, emails=["priya@example.com", "rahul@example.com"])
    assert await db.rw.fetchval("SELECT count(*) FROM meetings") == 1
    assert await db.rw.fetchval("SELECT count(*) FROM notification_outbox") == 1   # only the first booking's invite
    assert await db.rw.fetchval("SELECT count(*) FROM member_slots WHERE user_id=3") == 0  # priya not left blocked


async def test_back_to_back_meetings_are_allowed(svc, alice):
    await book(svc, alice, hour=10, dur=30)
    await book(svc, alice, title="Next", hour=10, dur=30, emails=[]) if False else None
    s = at(1, 10, 30)
    m2 = await svc.book(alice, "Next", s, s + dt.timedelta(minutes=30), ["rahul@example.com"])
    assert m2["status"] == "scheduled"


async def test_reschedule_updates_slot_and_bumps_sequence(svc, alice, db):
    m = await book(svc, alice)
    s = at(1, 15)
    r = await svc.reschedule(alice, m["id"], s, s + dt.timedelta(minutes=30))
    assert r["version"] == 1 and r["join_url"] == m["join_url"]
    # old slot is free again, new one is taken
    await svc.book(alice, "Reuse old slot", at(1, 10), at(1, 10, 30), [])
    seqs = await db.rw.fetch("SELECT kind, ics_sequence FROM notification_outbox WHERE recipient_email='rahul@example.com' ORDER BY id")
    assert [(x["kind"], x["ics_sequence"]) for x in seqs] == [("invite", 0), ("update", 1)]


async def test_reschedule_conflict_is_atomic_and_keeps_old_time(svc, alice, sam, db):
    m = await book(svc, alice, hour=10)
    await book(svc, sam, title="Rahul busy at 3", hour=15, emails=["rahul@example.com"])
    with pytest.raises(ConflictError):
        await svc.reschedule(alice, m["id"], at(1, 15), at(1, 15, 30))
    same = await svc.get(alice, m["id"])
    assert same["version"] == 0 and same["start_at"] == m["start_at"]
    assert await db.rw.fetchval("SELECT count(*) FROM member_slots WHERE meeting_id=$1", m["id"]) == 2


async def test_optimistic_lock(svc, alice):
    m = await book(svc, alice)
    await svc.reschedule(alice, m["id"], at(1, 12), at(1, 12, 30), expected_version=0)
    with pytest.raises(ConflictError):
        await svc.reschedule(alice, m["id"], at(1, 13), at(1, 13, 30), expected_version=0)


async def test_cancel_frees_slot_notifies_and_is_idempotent(svc, alice, sam, db):
    m = await book(svc, alice)
    c = await svc.cancel(alice, m["id"], "no longer needed")
    assert c["status"] == "cancelled"
    again = await svc.cancel(alice, m["id"])
    assert again["already_cancelled"] is True
    await svc.book(sam, "Takes the freed slot", at(1, 10), at(1, 10, 30), ["rahul@example.com"])
    kinds = [r["kind"] for r in await db.rw.fetch("SELECT kind FROM notification_outbox WHERE recipient_email='rahul@example.com' ORDER BY id")]
    assert kinds == ["invite", "cancel", "invite"]
    with pytest.raises(ConflictError):
        await svc.reschedule(alice, m["id"], at(2), at(2, 10, 30))


async def test_only_organizer_can_modify_and_denials_are_audited(svc, alice, rahul, db):
    m = await book(svc, alice)
    for op in (svc.cancel(rahul, m["id"]), svc.reschedule(rahul, m["id"], at(2), at(2, 10, 30)),
               svc.add_members(rahul, m["id"], ["sam@example.com"]), svc.remove_members(rahul, m["id"], ["alice@example.com"])):
        with pytest.raises(PermissionDeniedError):
            await op
    assert await db.rw.fetchval("SELECT count(*) FROM audit_log WHERE decision='denied' AND actor_user_id=$1", rahul.user_id) == 4
    assert (await svc.get(alice, m["id"]))["status"] == "scheduled"


async def test_non_members_cannot_see_or_touch_a_meeting(svc, alice, sam):
    m = await book(svc, alice)
    with pytest.raises(NotFoundError):
        await svc.get(sam, m["id"])
    with pytest.raises(NotFoundError):
        await svc.cancel(sam, m["id"])
    assert (await svc.list(sam))["count"] == 0


async def test_missing_scope_is_rejected(svc, alice):
    from dataclasses import replace
    weak = replace(alice, scopes=frozenset({"appointments:read"}))
    with pytest.raises(PermissionDeniedError):
        await book(svc, weak)


async def test_add_and_remove_members(svc, alice, db):
    m = await book(svc, alice, emails=["rahul@example.com"])
    a = await svc.add_members(alice, m["id"], ["priya@example.com", "rahul@example.com"])
    assert a["added"] == ["priya@example.com"] and a["already_members"] == ["rahul@example.com"]
    assert len(a["members"]) == 3
    r = await svc.remove_members(alice, m["id"], ["rahul@example.com"])
    assert {x["email"] for x in r["members"]} == {"alice@example.com", "priya@example.com"}
    assert await db.rw.fetchval("SELECT count(*) FROM member_slots WHERE user_id=2") == 0   # rahul is free again
    with pytest.raises(ValidationError):
        await svc.remove_members(alice, m["id"], ["alice@example.com"])
    with pytest.raises(NotFoundError):
        await svc.remove_members(alice, m["id"], ["sam@example.com"])


async def test_add_member_who_is_busy_conflicts(svc, alice, sam):
    m = await book(svc, alice, emails=[])
    await book(svc, sam, title="Priya busy", emails=["priya@example.com"])
    with pytest.raises(ConflictError):
        await svc.add_members(alice, m["id"], ["priya@example.com"])


async def test_idempotency_key_replays_and_detects_misuse(svc, alice, db):
    a = await book(svc, alice, idempotency_key="k1")
    b = await book(svc, alice, idempotency_key="k1")
    assert b["id"] == a["id"] and b["idempotent_replay"] is True
    assert await db.rw.fetchval("SELECT count(*) FROM meetings") == 1
    with pytest.raises(ConflictError):
        await book(svc, alice, title="Different", idempotency_key="k1")


async def test_check_availability_skips_busy_times(svc, alice, sam):
    await book(svc, alice, emails=["rahul@example.com"], day=2, hour=4)   # 09:30 IST
    res = await svc.check_availability(alice, ["rahul@example.com"], at(2, 0), at(3, 0), 30, 5)
    starts = {s["start_at"] for s in res["free_slots"]}
    assert at(2, 4).isoformat() not in starts


async def test_list_filters_and_orders(svc, alice):
    await book(svc, alice, title="B", day=3)
    a = await book(svc, alice, title="A", day=2)
    await svc.cancel(alice, a["id"])
    assert [x["title"] for x in (await svc.list(alice))["appointments"]] == ["A", "B"]
    assert [x["title"] for x in (await svc.list(alice, status="scheduled"))["appointments"]] == ["B"]
    with pytest.raises(ValidationError):
        await svc.list(alice, status="bogus")


async def test_find_members_is_safe_against_wildcards_and_injection(svc, alice):
    assert (await svc.find_members(alice, "rah"))["count"] == 1
    assert (await svc.find_members(alice, "%"))["count"] == 0
    assert (await svc.find_members(alice, "'; DROP TABLE users;--"))["count"] == 0
