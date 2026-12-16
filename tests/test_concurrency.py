import asyncio
import datetime as dt

from backend.core.errors import ConflictError
from backend.services.appointments import AppointmentService
from tests.conftest import at


async def test_20_simultaneous_bookings_one_winner(db, alice, sam, priya):
    svc = AppointmentService(db)
    s = at(1, 11)
    who = [alice, sam, priya, alice, sam] * 4

    async def attempt(w, i):
        try:
            return await svc.book(w, f"race-{i}", s, s + dt.timedelta(minutes=30), ["rahul@example.com"])
        except ConflictError:
            return None

    results = await asyncio.gather(*(attempt(w, i) for i, w in enumerate(who)))
    assert len([r for r in results if r]) == 1
    assert await db.rw.fetchval("SELECT count(*) FROM meetings") == 1
    assert await db.rw.fetchval("SELECT count(*) FROM notification_outbox") == 1   # exactly one invite queued
    assert await db.rw.fetchval("SELECT count(*) FROM member_slots WHERE user_id=2") == 1


async def test_overlapping_participant_sets_do_not_deadlock(db, alice, sam, priya, rahul):
    """Opposite attendee orderings used to be a classic deadlock; slots are inserted in sorted order."""
    svc = AppointmentService(db)
    s = at(1, 14)

    async def attempt(w, emails):
        try:
            return await svc.book(w, "x", s, s + dt.timedelta(minutes=30), emails)
        except ConflictError:
            return None

    combos = [(alice, ["rahul@example.com", "priya@example.com"]), (sam, ["priya@example.com", "rahul@example.com"]),
              (priya, ["alice@example.com", "sam@example.com"]), (rahul, ["sam@example.com", "alice@example.com"])]
    jobs = [attempt(w, e) for w, e in combos for _ in range(3)]      # 12 fresh coroutines
    results = await asyncio.gather(*jobs)       # any DeadlockDetectedError would propagate and fail the test
    winners = [r for r in results if r]
    assert 1 <= len(winners) <= 2, f'{len(winners)} winners'
    # invariant: no user ever holds overlapping slots
    dup = await db.rw.fetchval("SELECT count(*) FROM (SELECT user_id FROM member_slots GROUP BY user_id HAVING count(*) > 1) t")
    assert dup == 0


async def test_same_idempotency_key_in_parallel_creates_one_meeting(db, alice):
    svc = AppointmentService(db)
    s = at(1, 16)
    res = await asyncio.gather(*[svc.book(alice, "once", s, s + dt.timedelta(minutes=30), ["rahul@example.com"],
                                          idempotency_key="same") for _ in range(10)])
    assert len({r["id"] for r in res}) == 1
    assert await db.rw.fetchval("SELECT count(*) FROM meetings") == 1


async def test_concurrent_reschedules_keep_slots_consistent(db, alice):
    svc = AppointmentService(db)
    m = await svc.book(alice, "r", at(1, 10), at(1, 10, 30), ["rahul@example.com"])
    await asyncio.gather(*[svc.reschedule(alice, m["id"], at(1, 12 + i % 3), at(1, 12 + i % 3, 30)) for i in range(9)],
                         return_exceptions=True)
    n = await db.rw.fetchval("SELECT count(*) FROM member_slots WHERE meeting_id=$1", m["id"])
    assert n == 2
    assert await db.rw.fetchval("SELECT count(DISTINCT slot) FROM member_slots WHERE meeting_id=$1", m["id"]) == 1
