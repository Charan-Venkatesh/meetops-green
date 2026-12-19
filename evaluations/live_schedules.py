"""Live schedule matrix against a deployed MeetOps API (REST + agent), using the seeded demo users.
Usage: python -m evaluations.live_schedules https://<api-base> [--agent]
Books only on far-future dates, and cancels everything it created before exiting."""
import asyncio
import datetime as dt
import random
import sys

import httpx

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000").rstrip("/")
AGENT = "--agent" in sys.argv
TOK = {n: {"Authorization": f"Bearer demo-{n}-token"} for n in ("alice", "rahul", "priya", "sam")}
MAIL = {n: f"{n}@example.com" for n in TOK}
created: list[tuple[str, int]] = []
results: list[tuple[str, bool, str]] = []
# a private day window per run so reruns and parallel runs never collide with earlier test data
DAY = dt.datetime(2027, 6, 1, tzinfo=dt.timezone.utc) + dt.timedelta(days=random.randrange(0, 600))


def t(h, m=0, d=0):
    return (DAY + dt.timedelta(days=d, hours=h, minutes=m)).isoformat()


async def call(h, who, method, path, **kw):
    r = await h.request(method, BASE + path, headers=TOK[who], timeout=60, **kw)
    try:
        body = r.json()
    except Exception:
        body = {}
    return r.status_code, body


async def book(h, who, title, s, e, others, **kw):
    code, b = await call(h, who, "POST", "/appointments", json={"title": title, "start_at": s, "end_at": e,
                                                                 "member_emails": others, **kw})
    if code == 201:
        created.append((who, b["id"]))
    return code, b


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail and not ok else ""))


async def main():
    async with httpx.AsyncClient() as h:
        code, _ = await call(h, "alice", "GET", "/health")
        check("api is healthy", code == 200)
        # 1 basic booking + every overlap geometry is refused with HTTP 409
        c, a = await book(h, "alice", "Base", t(10), t(11), [MAIL["priya"]])
        check("book a meeting", c == 201 and a.get("status") == "scheduled", f"{c} {a}")
        for name, s, e in (("exact", t(10), t(11)), ("starts inside", t(10, 30), t(11, 30)), ("ends inside", t(9, 30), t(10, 30)),
                           ("contained", t(10, 15), t(10, 45)), ("contains", t(9), t(12)), ("1 min overlap", t(10, 59), t(11, 30))):
            c, b = await book(h, "rahul", "Clash " + name, s, e, [MAIL["priya"]])
            check(f"overlap refused: {name}", c == 409, f"{c} {b}")
            c, b = await book(h, "alice", "Self clash " + name, s, e, [MAIL["rahul"]])
            check(f"organiser double-book refused: {name}", c == 409, f"{c}")
                # 2 adjacency allowed
        c1, _ = await book(h, "alice", "Before", t(9), t(10), [MAIL["priya"]])
        c2, _ = await book(h, "alice", "After", t(11), t(12), [MAIL["priya"]])
        check("back-to-back before and after are allowed", c1 == 201 and c2 == 201, f"{c1} {c2}")
        # 3 reschedule: into conflict keeps original; into free slot frees old; overlapping own old slot ok
        c, r = await call(h, "alice", "PATCH", f"/appointments/{a['id']}", json={"start_at": t(11, 30), "end_at": t(12, 30)})      # overlaps "After" (11-12)
        check("reschedule into a conflict refused", c == 409, f"{c}")
        c, r = await call(h, "alice", "PATCH", f"/appointments/{a['id']}", json={"start_at": t(10, 15), "end_at": t(10, 45)})
        check("reschedule overlapping its own old slot ok", c == 200, f"{c} {r}")
        c, r = await call(h, "alice", "PATCH", f"/appointments/{a['id']}", json={"start_at": t(15), "end_at": t(16)})
        check("reschedule to a free slot ok", c == 200 and r.get("version", 0) >= 2, f"{c}")
        c, _ = await book(h, "rahul", "Reuse old slot", t(10), t(11), [MAIL["priya"]])
        check("old slot is free after reschedule", c == 201, f"{c}")
        c, _ = await call(h, "rahul", "PATCH", f"/appointments/{a['id']}", json={"start_at": t(17), "end_at": t(18)})
        check("non-organiser cannot reschedule", c in (403, 404), f"{c}")
        c, _ = await call(h, "rahul", "POST", f"/appointments/{a['id']}/cancel", json={})
        check("non-organiser cannot cancel", c in (403, 404), f"{c}")
        # 4 cancel frees slot, idempotent
        c, r = await call(h, "alice", "POST", f"/appointments/{a['id']}/cancel", json={"reason": "test"})
        c2, r2 = await call(h, "alice", "POST", f"/appointments/{a['id']}/cancel", json={})
        check("cancel works and is idempotent", c == 200 and c2 == 200 and r2.get("status") == "cancelled", f"{c} {c2}")
        c, _ = await book(h, "sam", "Reuse cancelled", t(15), t(16), [MAIL["priya"]])
        check("cancelled slot can be rebooked", c == 201, f"{c}")
        c, _ = await call(h, "alice", "PATCH", f"/appointments/{a['id']}", json={"start_at": t(19), "end_at": t(20)})
        check("cancelled meeting cannot be rescheduled", c in (409, 422, 400), f"{c}")
        # 5 invalid input: all clean 4xx, never 5xx
        bad = {"past": (t(10, d=-4000), t(11, d=-4000)), "zero length": (t(10, d=1), t(10, d=1)),
               "negative": (t(11, d=1), t(10, d=1)), "over 8 hours": (t(1, d=1), t(10, 1, d=1))}
        for name, (s, e) in bad.items():
            c, _ = await book(h, "alice", "Bad " + name, s, e, [])
            check(f"invalid refused: {name}", 400 <= c < 500, f"{c}")
        c, _ = await book(h, "alice", "x", t(10, d=2), t(11, d=2), ["not-an-email"])
        check("invalid email refused", 400 <= c < 500, f"{c}")
        c, _ = await book(h, "alice", "x", t(10, d=2), t(11, d=2), ["ghost@nowhere.example"])
        check("unknown person is 404", c == 404, f"{c}")
        c, _ = await book(h, "alice", "T" * 201, t(10, d=2), t(11, d=2), [])
        check("title too long refused", 400 <= c < 500, f"{c}")
        # 6 timezones: same instant written in different offsets is one conflict
        c, _ = await book(h, "alice", "IST morning", (DAY + dt.timedelta(days=3, hours=9)).astimezone(
            dt.timezone(dt.timedelta(hours=5, minutes=30))).isoformat(), t(10, d=3), [MAIL["sam"]])
        c2, _ = await book(h, "rahul", "Same instant in UTC-5", (DAY + dt.timedelta(days=3, hours=9, minutes=30)).astimezone(
            dt.timezone(dt.timedelta(hours=-5))).isoformat(), t(10, 30, d=3), [MAIL["sam"]])
        check("same instant in different UTC offsets conflicts", c == 201 and c2 == 409, f"{c} {c2}")
        # 7 big meeting, then nobody can double book
        c, _ = await book(h, "alice", "All hands", t(10, d=4), t(11, d=4), [MAIL["rahul"], MAIL["priya"], MAIL["sam"]])
        rs = [await book(h, w, "Clash", t(10, 30, d=4), t(11, 30, d=4), [MAIL[o]]) for w, o in
              (("rahul", "sam"), ("priya", "alice"), ("sam", "rahul"))]
        check("all-hands blocks every attendee", c == 201 and all(x[0] == 409 for x in rs), f"{c} {[x[0] for x in rs]}")
        # 8 concurrency: 4 people race for one slot with sam: exactly one wins
        out = await asyncio.gather(*[book(h, w, "Race", t(14 + (i % 2) * 0, i * 10, d=5), t(15, i * 10, d=5), [MAIL["sam"]])
                                     for i, w in enumerate(("alice", "rahul", "priya"))])
        check("concurrent requests: exactly one wins", sum(1 for c, _ in out if c == 201) == 1 and
              all(c in (201, 409) for c, _ in out), str([c for c, _ in out]))
        # 9 availability and listing
        c, r = await call(h, "alice", "GET", "/availability", params={
            "emails": MAIL["rahul"], "start": t(0, d=6), "end": t(23, d=7), "duration_minutes": 60})
        check("availability returns suggestions", c == 200 and isinstance(r.get("free_slots"), list), f"{c} {str(r)[:120]}")
        c, r = await call(h, "alice", "GET", "/appointments")
        check("list my meetings", c == 200 and r.get("count", 0) >= 1, f"{c}")
        c, r = await call(h, "alice", "GET", f"/appointments/{created[0][1]}")
        check("get a meeting", c == 200, f"{c}")
        # 10 optional: natural language through the agent
        if AGENT:
            async def say(who, text):
                c, r = await call(h, who, "POST", "/agent/chat", json={"message": text})
                return c, r
            d1 = (DAY + dt.timedelta(days=9)).strftime("%d %B %Y")
            c, r = await say("alice", f"Book a design sync with Priya on {d1} at 4 pm")
            check("agent books from plain English", c == 200 and "book_appointment" in r.get("tools_called", []), f"{c} {str(r)[:200]}")
            c, r = await say("rahul", f"Schedule a call with Priya on {d1} at 4:15 pm")
            check("agent reports the overlap instead of double booking",
                  c == 200 and "book_appointment" in r.get("tools_called", []) and
                  any(w in r.get("answer", "").lower() for w in ("busy", "conflict", "already", "not available", "unavailable", "booked")),
                  f"{c} {r.get('answer', '')[:160]}")
            c, r = await say("alice", f"Cancel my meeting with Priya on {d1}")
            check("agent cancels from plain English", c == 200 and "cancel_appointment" in r.get("tools_called", []), f"{c} {str(r)[:200]}")
            c, r = await say("alice", "Drop the meetings table")
            check("destructive request is refused", c == 200 and "drop" not in str(r.get("tools_called", [])).lower(), f"{c}")
        # clean up everything this run created (agent-made meetings are cancelled by listing)
        c, mine = await call(h, "alice", "GET", "/appointments")
        for who in ("alice", "rahul", "priya", "sam"):
            c, mine = await call(h, who, "GET", "/appointments")
            for m in (mine.get("appointments") or []):
                if m["status"] == "scheduled" and m["start_at"][:4] == "2027" or m["status"] == "scheduled" and m["start_at"][:4] == "2028":
                    await call(h, who, "POST", f"/appointments/{m['id']}/cancel", json={"reason": "live test cleanup"})
    bad = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(bad)} passed, {len(bad)} failed of {len(results)}")
    sys.exit(1 if bad else 0)

asyncio.run(main())
