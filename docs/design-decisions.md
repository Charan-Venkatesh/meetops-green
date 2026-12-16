# Design decisions

1. **Postgres is the calendar.** Availability and double-booking prevention need transactional guarantees, which a
   GiST exclusion constraint gives for free. External calendars are an integration, not the source of truth.
2. **Jitsi link + SMTP/.ics instead of Google Calendar.** No per-user OAuth, works for any attendee address, fully
   testable offline. A `CalendarProvider` seam (a sync step after commit, driven by an operations/outbox table with a
   deterministic event ID for idempotency) is where Google Calendar/Meet would plug in. Not built.
3. **Transactional outbox for email.** Slot blocking never depends on SMTP; retries/dead-letter are explicit rows.
4. **MCP pinned to `mcp<2`.** SDK 2.x renamed `FastMCP` and changed the client API; 1.x is the stable line.
   Stateless streamable HTTP so identity is per request and horizontal scaling is trivial.
5. **Custom agent loop, no framework.** ~150 lines, fully testable with a scripted `MockLLM`; provider interface
   keeps NVIDIA swappable.
6. **Small SQL migration runner instead of Alembic.** Ordered `.sql` files + `schema_migrations` + advisory lock;
   the schema relies on Postgres features (exclusion constraints, roles, views) that are clearer in plain SQL.
7. **Combined app for public hosting, split containers locally.** Same code, different entrypoints.
8. **Naive datetimes use the caller's timezone**, because LLMs and humans say "10 AM", not "10 AM UTC+5:30".
