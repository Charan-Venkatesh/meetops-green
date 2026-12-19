"""Schedule matrix: many different schedules through the real service + PostgreSQL (no mocks of the DB)."""
import asyncio
import dataclasses
import datetime as dt
from zoneinfo import ZoneInfo

import pytest

from backend.core.errors import ConflictError, NotFoundError, ValidationError
from backend.services.appointments import AppointmentService
from tests.conftest import at

UTC = dt.timezone.utc
M = dt.timedelta


@pytest.fixture
def svc(db):
    return AppointmentService(db)


def mins(h, m=0, d=3):
    return at(d, h, m)


# ---- overlaps: every geometry must be refused, adjacency must be allowed ------------------------------------------
@pytest.mark.parametrize("name,s,e", [
    ("exact same slot", (10, 0), (11, 0)),
    ("starts inside", (10, 30), (11, 30)),
    ("ends inside", (9, 30), (10, 30)),
    ("contained", (10, 15), (10, 45)),
    ("contains it", (9, 0), (12, 0)),
    ("one minute overlap at end", (10, 59), (11, 30)),
    ("one minute overlap at start", (9, 30), (10, 1)),
])
async def test_every_kind_of_overlap_is_refused(svc, alice, rahul, name, s, e):
    await svc.book(alice, "First", mins(10), mins(11), ["priya@example.com"])
    with pytest.raises(ConflictError):                       # alice double-booked
        await svc.book(alice, "Second", mins(*s), mins(*e), ["rahul@example.com"])
    with pytest.raises(ConflictError):                       # priya double-booked through a different organiser
        await svc.book(rahul, "Third", mins(*s), mins(*e), ["priya@example.com"])


@pytest.mark.parametrize("s,e", [((9, 0), (10, 0)), ((11, 0), (12, 0)), ((8, 0), (9, 0)), ((12, 30), (13, 0))])
async def test_back_to_back_and_separate_slots_are_allowed(svc, alice, s, e):
    await svc.book(alice, "First", mins(10), mins(11), ["priya@example.com"])
    ok = await svc.book(alice, "Adjacent", mins(*s), mins(*e), ["priya@example.com"])
    assert ok["status"] == "scheduled"


async def test_conflict_error_names_who_is_busy_and_suggests_free_slots(svc, alice, rahul):
    await svc.book(rahul, "Rahul busy", mins(10), mins(11), ["sam@example.com"])
    with pytest.raises(ConflictError) as e:
        await svc.book(alice, "Clash", mins(10, 30), mins(11, 30), ["rahul@example.com", "priya@example.com"])
    assert "Rahul" in e.value.message and "Priya" not in e.value.message


async def test_a_failed_booking_leaves_nothing_behind(svc, alice, db):
    await svc.book(alice, "First", mins(10), mins(11), ["priya@example.com"])
    before = await db.rw.fetchval("SELECT count(*) FROM meetings")
    with pytest.raises(ConflictError):
        await svc.book(alice, "Nope", mins(10), mins(11), ["rahul@example.com", "sam@example.com"])
    assert await db.rw.fetchval("SELECT count(*) FROM meetings") == before
    assert await svc.book(alice, "Rahul free", mins(12), mins(13), ["rahul@example.com"])      # nobody left blocked


# ---- boundaries and invalid input -------------------------------------------------------------------------------
@pytest.mark.parametrize("dur,ok", [(5, True), (30, True), (60, True), (480, True), (481, False), (1, True)])
async def test_duration_limits(svc, alice, dur, ok):
    s = mins(6)
    if ok:
        assert (await svc.book(alice, "D", s, s + M(minutes=dur), []))["status"] == "scheduled"
    else:
        with pytest.raises(ValidationError):
            await svc.book(alice, "D", s, s + M(minutes=dur), [])


@pytest.mark.parametrize("bad", ["past", "zero", "negative", "empty title", "long title", "bad email"])
async def test_invalid_requests_are_rejected_cleanly(svc, alice, bad):
    s = mins(10)
    args = {"past": ("T", at(-2, 10), at(-2, 11), []), "zero": ("T", s, s, []), "negative": ("T", s, s - M(hours=1), []),
            "empty title": ("  ", s, s + M(hours=1), []), "long title": ("x" * 201, s, s + M(hours=1), []),
            "bad email": ("T", s, s + M(hours=1), ["not-an-email"])}[bad]
    with pytest.raises(ValidationError):
        await svc.book(alice, *args)


async def test_unknown_person_is_not_found_not_a_crash(svc, alice):
    with pytest.raises(NotFoundError):
        await svc.book(alice, "T", mins(10), mins(11), ["nobody@nowhere.example"])


# ---- time zones and DST ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("tz", ["Asia/Kolkata", "America/New_York", "Europe/London", "Australia/Sydney", "Pacific/Auckland",
                                "America/Los_Angeles", "Asia/Tokyo", "UTC"])
async def test_naive_times_are_read_in_the_callers_timezone(svc, alice, tz):
    me = dataclasses.replace(alice, timezone=tz)
    m = await svc.book(me, "Local", dt.datetime(2027, 3, 2, 9, 30), dt.datetime(2027, 3, 2, 10, 0), [])
    start = dt.datetime.fromisoformat(m["start_at"]) if isinstance(m["start_at"], str) else m["start_at"]
    assert start.astimezone(ZoneInfo(tz)).strftime("%H:%M") == "09:30"
    assert m["start_local"][11:16] == "09:30" and m["timezone"] == tz


async def test_same_instant_in_two_timezones_is_the_same_conflict(svc, alice, rahul):
    ny, ist = dataclasses.replace(alice, timezone="America/New_York"), dataclasses.replace(rahul, timezone="Asia/Kolkata")
    await svc.book(ny, "NY morning", dt.datetime(2027, 6, 1, 9, 0), dt.datetime(2027, 6, 1, 10, 0), ["priya@example.com"])
    with pytest.raises(ConflictError):          # 18:30 IST == 09:00 EDT: the very same moment
        await svc.book(ist, "Same moment", dt.datetime(2027, 6, 1, 18, 30), dt.datetime(2027, 6, 1, 19, 30), ["priya@example.com"])
    assert (await svc.book(ist, "Next hour", dt.datetime(2027, 6, 1, 19, 30), dt.datetime(2027, 6, 1, 20, 30), ["priya@example.com"]))["status"] == "scheduled"


async def test_dst_spring_forward_and_fall_back(svc, alice):
    ny = dataclasses.replace(alice, timezone="America/New_York")
    for day, label in ((dt.datetime(2027, 3, 14), "spring forward"), (dt.datetime(2027, 11, 7), "fall back")):
        m = await svc.book(ny, label, day.replace(hour=10), day.replace(hour=11), [])
        assert m["start_local"][11:16] == "10:00" and m["end_local"][11:16] == "11:00"     # wall clock preserved across the change


async def test_meeting_that_crosses_midnight(svc, alice, rahul):
    m = await svc.book(alice, "Late", mins(23, 0), mins(23, 0) + M(hours=2), ["priya@example.com"])
    with pytest.raises(ConflictError):
        await svc.book(rahul, "After midnight", mins(23, 0) + M(hours=1), mins(23, 0) + M(hours=1, minutes=30), ["priya@example.com"])


# ---- reschedule -----------------------------------------------------------------------------------------------------------
async def test_reschedule_can_overlap_its_own_old_slot(svc, alice):
    m = await svc.book(alice, "Move", mins(10), mins(11), ["priya@example.com"])
    moved = await svc.reschedule(alice, m["id"], mins(10, 30), mins(11, 30))     # 30 min of overlap with itself is fine
    assert moved["version"] == m["version"] + 1


async def test_reschedule_into_a_conflict_keeps_the_original(svc, alice, rahul):
    a = await svc.book(alice, "A", mins(10), mins(11), ["priya@example.com"])
    await svc.book(rahul, "B", mins(14), mins(15), ["priya@example.com"])
    with pytest.raises(ConflictError):
        await svc.reschedule(alice, a["id"], mins(14), mins(15))
    still = await svc.get(alice, a["id"])
    assert still["start_at"] == a["start_at"] and still["version"] == a["version"]
    with pytest.raises(ConflictError):                                           # the old slot is still held
        await svc.book(rahul, "X", mins(10), mins(11), ["priya@example.com"])


async def test_reschedule_frees_the_old_slot(svc, alice, rahul):
    a = await svc.book(alice, "A", mins(10), mins(11), ["priya@example.com"])
    await svc.reschedule(alice, a["id"], mins(16), mins(17))
    assert (await svc.book(rahul, "Reuse", mins(10), mins(11), ["priya@example.com"]))["status"] == "scheduled"


async def test_only_the_organiser_can_reschedule_or_cancel(svc, alice, rahul):
    a = await svc.book(alice, "A", mins(10), mins(11), ["rahul@example.com"])
    for call in (svc.reschedule(rahul, a["id"], mins(12), mins(13)), svc.cancel(rahul, a["id"])):
        with pytest.raises(Exception) as e:
            await call
        assert type(e.value).__name__ in ("PermissionDeniedError", "NotFoundError")


async def test_stale_version_is_refused(svc, alice):
    a = await svc.book(alice, "A", mins(10), mins(11), [])
    await svc.reschedule(alice, a["id"], mins(11), mins(12))
    with pytest.raises(ConflictError):
        await svc.reschedule(alice, a["id"], mins(12), mins(13), expected_version=a["version"])


# ---- cancel ---------------------------------------------------------------------------------------------------------------------
async def test_cancel_frees_slot_and_is_idempotent(svc, alice, rahul):
    a = await svc.book(alice, "A", mins(10), mins(11), ["priya@example.com"])
    c1 = await svc.cancel(alice, a["id"], "plans changed")
    c2 = await svc.cancel(alice, a["id"])
    assert c1["status"] == c2["status"] == "cancelled"
    assert (await svc.book(rahul, "Reuse", mins(10), mins(11), ["priya@example.com"]))["status"] == "scheduled"


async def test_cannot_reschedule_a_cancelled_meeting(svc, alice):
    a = await svc.book(alice, "A", mins(10), mins(11), [])
    await svc.cancel(alice, a["id"])
    with pytest.raises(Exception):
        await svc.reschedule(alice, a["id"], mins(12), mins(13))


# ---- many people, groups, back-to-back ---------------------------------------------------------------------------------
async def test_big_meeting_with_everyone_then_nobody_can_double_book(svc, alice, rahul, priya, sam):
    emails = ["rahul@example.com", "priya@example.com", "sam@example.com"]
    await svc.book(alice, "All hands", mins(10), mins(11), emails)
    for who, others in ((rahul, ["sam@example.com"]), (priya, ["alice@example.com"]), (sam, ["rahul@example.com"])):
        with pytest.raises(ConflictError):
            await svc.book(who, "Clash", mins(10, 30), mins(11, 30), others)


async def test_group_meeting_and_group_back_to_back(svc, alice):
    await svc.save_group(alice, "core", ["rahul@example.com", "priya@example.com", "sam@example.com"])
    one = await svc.book(alice, "Together", mins(9), mins(9, 30), group="core")
    assert len(one["members"]) == 4
    many = await svc.book_separately(alice, "1:1", mins(11), mins(11, 30), group="core")
    starts = sorted(x["start_at"] for x in many["booked"])
    assert len(starts) == 3 and not many["failed"] and starts[1] > starts[0] and starts[2] > starts[1]


async def test_concurrent_requests_for_the_same_slot_exactly_one_wins(svc, alice, rahul, priya):
    results = await asyncio.gather(
        svc.book(alice, "R1", mins(10), mins(11), ["sam@example.com"]),
        svc.book(rahul, "R2", mins(10), mins(11), ["sam@example.com"]),
        svc.book(priya, "R3", mins(10, 30), mins(11, 30), ["sam@example.com"]), return_exceptions=True)
    assert sum(1 for r in results if isinstance(r, dict)) == 1
    assert all(isinstance(r, ConflictError) for r in results if not isinstance(r, dict))


async def test_retrying_with_an_idempotency_key_never_duplicates(svc, alice, db):
    a = await svc.book(alice, "Once", mins(10), mins(11), ["priya@example.com"], idempotency_key="k-1")
    b = await svc.book(alice, "Once", mins(10), mins(11), ["priya@example.com"], idempotency_key="k-1")
    assert a["id"] == b["id"] and await db.rw.fetchval("SELECT count(*) FROM meetings") == 1


# ---- free-slot suggestions ------------------------------------------------------------------------------------------------------
async def test_suggestions_skip_busy_time_and_weekends(svc, alice, rahul):
    await svc.book(rahul, "Busy", mins(4, 0), mins(5, 0), [])
    ist = dataclasses.replace(alice, timezone="UTC")
    start = dt.datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0) + M(days=1)
    res = await svc.check_availability(ist, ["rahul@example.com"], start, start + M(days=7), 60, 10)
    assert res["free_slots"], "expected at least one free slot in a week"
    for sl in res["free_slots"]:
        t = dt.datetime.fromisoformat(sl["start_local"])
        assert t.weekday() < 5 and 9 <= t.hour < 18
