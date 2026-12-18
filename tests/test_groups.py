"""Bulk import, contact groups, group meetings (invite/reschedule/cancel notify everyone) and separate meetings."""
import pytest

from backend.core.errors import NotFoundError, ValidationError
from backend.services.appointments import AppointmentService
from tests.conftest import at

PEOPLE = [{"name": "Asha", "email": "asha@example.com"}, {"name": "Ben", "email": "ben@example.com"},
          {"name": "Chi", "email": "chi@example.com"}]


@pytest.fixture
def svc(db):
    return AppointmentService(db)


async def kinds(db, mid):
    rows = await db.rw.fetch("SELECT recipient_email, kind FROM notification_outbox WHERE meeting_id=$1", mid)
    return {(r["recipient_email"], r["kind"]) for r in rows}


async def test_bulk_import_reports_bad_rows_and_duplicates(svc, alice):
    r = await svc.import_contacts(alice, PEOPLE + [{"name": "Bad", "email": "nope"}, {"name": "Asha", "email": "ASHA@example.com"}])
    assert len(r["added"]) == 3 and len(r["failed"]) == 1 and r["already_contacts"] == ["asha@example.com"]
    with pytest.raises(ValidationError):
        await svc.import_contacts(alice, [])


async def test_group_meeting_invites_reschedules_and_cancels_for_everyone(svc, alice, db):
    await svc.import_contacts(alice, PEOPLE)
    g = await svc.save_group(alice, "Design Team", [p["email"] for p in PEOPLE])
    assert g["member_count"] == 3
    m = await svc.book(alice, "Review", at(1, 10), at(1, 10, 30), group="design team")        # case-insensitive
    assert {e for e, k in await kinds(db, m["id"]) if k == "invite"} == {p["email"] for p in PEOPLE}
    await svc.reschedule(alice, m["id"], at(1, 11), at(1, 11, 30))
    assert {e for e, k in await kinds(db, m["id"]) if k == "update"} == {p["email"] for p in PEOPLE}
    await svc.cancel(alice, m["id"])
    assert {e for e, k in await kinds(db, m["id"]) if k == "cancel"} == {p["email"] for p in PEOPLE}


async def test_separate_meetings_are_back_to_back_with_own_invites(svc, alice, db):
    await svc.import_contacts(alice, PEOPLE)
    r = await svc.book_separately(alice, "1:1", at(2, 9), at(2, 9, 30), [p["email"] for p in PEOPLE])
    assert len(r["booked"]) == 3 and not r["failed"]
    assert len({b["id"] for b in r["booked"]}) == 3 and len({b["join_url"] for b in r["booked"]}) == 3
    starts = sorted(b["start_at"] for b in r["booked"])
    assert starts[0] < starts[1] < starts[2]
    for b in r["booked"]:
        assert (b["email"], "invite") in await kinds(db, b["id"])


async def test_groups_are_private_and_editable(svc, alice, rahul):
    await svc.import_contacts(alice, PEOPLE)
    await svc.save_group(alice, "Team", ["asha@example.com", "ben@example.com"])
    assert (await svc.list_groups(rahul))["count"] == 0
    with pytest.raises(NotFoundError):
        await svc.book(rahul, "x", at(3, 10), at(3, 10, 30), group="Team")
    with pytest.raises(NotFoundError):                                  # someone else's contact cannot join my group
        await svc.save_group(rahul, "Mine", ["asha@example.com"])
    await svc.remove_group_members(alice, "Team", ["ben@example.com"])
    assert [m["email"] for m in (await svc.list_groups(alice))["groups"][0]["members"]] == ["asha@example.com"]
    await svc.delete_group(alice, "Team")
    assert (await svc.list_groups(alice))["count"] == 0
