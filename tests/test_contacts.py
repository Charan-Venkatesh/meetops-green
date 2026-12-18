"""Contacts: a person can add up to 20 invitees by email, book them, and invitees get email with the meeting link."""
import pytest

from backend.core.errors import ConflictError, NotFoundError, ValidationError
from backend.services.appointments import MAX_CONTACTS, AppointmentService
from tests.conftest import at


@pytest.fixture
def svc(db):
    return AppointmentService(db)


async def test_add_contact_then_book_and_invite_is_queued(svc, alice, db):
    c = await svc.add_contact(alice, "Asha Rao", "Asha.Rao@Example.com", "Asia/Kolkata")
    assert c["created"] and c["email"] == "asha.rao@example.com" and c["remaining"] == MAX_CONTACTS - 1
    m = await svc.book(alice, "Kickoff", at(1, 10), at(1, 10, 30), ["asha.rao@example.com"])
    assert m["join_url"].startswith("https://")
    rows = await db.rw.fetch("SELECT recipient_email, kind FROM notification_outbox WHERE meeting_id=$1", m["id"])
    assert ("asha.rao@example.com", "invite") in {(r["recipient_email"], r["kind"]) for r in rows}


async def test_add_contact_is_idempotent_and_rejects_bad_input(svc, alice):
    first = await svc.add_contact(alice, "Asha", "asha@example.com")
    again = await svc.add_contact(alice, "Asha", "ASHA@example.com")
    assert first["id"] == again["id"] and again["created"] is False
    for bad in (("", "x@y.io"), ("Name", "not-an-email"), ("Name", "a b@x.io")):
        with pytest.raises(ValidationError):
            await svc.add_contact(alice, *bad)
    with pytest.raises(ValidationError):
        await svc.add_contact(alice, "Name", "n@x.io", "Mars/Olympus")


async def test_limit_of_20_contacts_per_person(svc, alice, rahul):
    for i in range(MAX_CONTACTS):
        await svc.add_contact(alice, f"P{i}", f"p{i}@example.com")
    with pytest.raises(ConflictError):
        await svc.add_contact(alice, "One too many", "extra@example.com")
    assert (await svc.list_contacts(alice))["count"] == MAX_CONTACTS
    await svc.add_contact(rahul, "Mine", "rahul-contact@example.com")       # the cap is per person


async def test_contacts_are_private_to_their_owner(svc, alice, rahul):
    await svc.add_contact(alice, "Secret Contact", "secret@example.com")
    assert (await svc.find_members(alice, "secret"))["count"] == 1
    assert (await svc.find_members(rahul, "secret"))["count"] == 0
    assert (await svc.list_contacts(rahul))["count"] == 0
    with pytest.raises(NotFoundError):
        await svc.book(rahul, "Nope", at(1, 11), at(1, 11, 30), ["secret@example.com"])
    with pytest.raises(NotFoundError):
        await svc.add_contact(rahul, "Steal", "secret@example.com")


async def test_remove_contact_frees_a_slot_but_not_with_upcoming_meetings(svc, alice):
    await svc.add_contact(alice, "Asha", "asha@example.com")
    m = await svc.book(alice, "Sync", at(2, 10), at(2, 10, 30), ["asha@example.com"])
    with pytest.raises(ConflictError):
        await svc.remove_contact(alice, "asha@example.com")
    await svc.cancel(alice, m["id"])
    assert (await svc.remove_contact(alice, "asha@example.com"))["removed"] == "asha@example.com"
    assert (await svc.list_contacts(alice))["count"] == 0


async def test_free_slots_compare_my_and_contact_schedule(svc, alice):
    await svc.add_contact(alice, "Asha", "asha@example.com")
    await svc.book(alice, "Busy", at(3, 10), at(3, 11), ["asha@example.com"])
    out = await svc.check_availability(alice, ["asha@example.com"], at(3, 9), at(3, 13), 60, 5)
    starts = [s["start_at"] for s in out["free_slots"]]
    assert out["participants"] == ["asha@example.com"] and starts
    assert not any(at(3, 10).isoformat() == x for x in starts)
