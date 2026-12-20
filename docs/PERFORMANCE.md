# Performance and efficiency notes

What was measured, how to repeat it, which design choices produce the numbers, and what has **not** been measured.
All figures were taken on 20 December 2026 at commit `daadac5` plus the docstring changes (no behaviour changes).

## How to repeat

```
python -m evaluations.perf_check --base http://localhost:8000 --writes --pid <server pid>   # local or throw-away database
python -m evaluations.perf_check --base https://<api-gateway-host>                           # read-only, safe on a shared deployment
```

`evaluations/perf_check.py` uses only the standard library. Without `--writes` it calls GET endpoints only. With
`--writes` it books meetings (a fresh block of days on every run) and runs the same-slot race.

## Results

**Local** (MacBook, one uvicorn process, PostgreSQL 16 on the same machine, Python client on the same machine, fresh migrated database):

| Operation | n | p50 | p95 | max |
|---|---|---|---|---|
| `GET /ready` | 200 | 0.8 ms | 1.0 ms | 10.8 ms |
| `GET /appointments`, one at a time | 200 | 1.5 ms | 1.6 ms | 14.9 ms |
| `GET /appointments`, 20 in parallel | 400 | 8.1 ms | 13.8 ms | 36.5 ms |
| `POST /appointments` (book, two people, outbox row written) | 60 | 2.6 ms | 3.0 ms | 5.3 ms |

- Throughput with 20 parallel readers: about 2,200 requests/s (the Python client shares the CPU, so this is a floor).
- **Concurrency correctness:** 20 simultaneous bookings of the same slot gave exactly **one 200 and nineteen 409**. 60 of 60 distinct bookings succeeded.
- **Memory:** the server started at 87 MB. After the first run it was 90 MB. Eight further passes of 1,600 requests each (about 13,000
  requests in total) moved it from 90 MB to 94 MB; it was flat from the third pass on. No growth trend was observed.

**Live (AWS ap-southeast-2, measured from India, so network distance dominates):**

| Step | Time |
|---|---|
| TCP + TLS connection set-up | 560 to 740 ms |
| First byte after the connection is ready (`/ready`) | 290 to 370 ms (one outlier at 650 ms) |

The first byte includes one network round trip (about 190 ms from this location), so API Gateway, the container and the database
account for roughly 100 to 180 ms. A client that keeps the connection open pays the 560 to 740 ms only once; `perf_check.py` opens a
new connection per call, which is why its live figures (about 1 s) look slower than the server is.

**Agent requests** are bound by the language model, not by this service. A multi-tool booking takes about 20 to 30 seconds on the live
deployment (several model calls plus tool calls). That is longer than API Gateway's 30 s limit allows for a synchronous call, so the console
uses `background: true`: the server saves the run, returns 202 immediately, and the client polls `GET /agent/runs/{id}`.

## Design choices behind the numbers

| Concern | What the code does |
|---|---|
| Connection management | Two asyncpg pools: read-write (max 10, 30 s command timeout) and read-only (max 3, 10 s). Idle connections are recycled (300 s and 60 s). |
| Double booking without app-level locking contention | A PostgreSQL exclusion constraint (`no_double_booking`, GiST) is the authority. Per-user advisory locks serialize bookings of the same people. Conflicts return 409 in a few milliseconds. |
| Index use | `meetings_start_idx`, `messages_conv_idx (conversation_id, id)`, `agent_steps_run_idx (run_id, id)`, `audit_actor_idx (actor_user_id, id DESC)`, a partial index on pending outbox rows and one on running agent runs. |
| Notifications off the request path | A transactional outbox: the booking commits the mail row in the same transaction, and a background worker sends it. The worker claims rows with `FOR UPDATE SKIP LOCKED`, so several workers cannot double-send; failures back off exponentially. |
| No blocking calls on the event loop | HTTP and SMTP are async (`httpx`, `aiosmtplib`). The one blocking client, SES via boto3, runs in `asyncio.to_thread`. |
| Bounded memory | Per-IP rate limiter: sliding window, at most 5,000 IPs tracked. Voice debug log: at most 100 users with 80 events each. Token caches hold one entry per connected user and are dropped on disconnect or error. Agent tool results fed to the model are length-limited. |
| Bounded work per request | Analytics SQL: one SELECT, at most 100 rows, 3 s statement timeout, read-only transaction. Agent runs: at most 8 steps and a 60 s deadline. Free-slot search: at most a 7-day window and a fixed result limit. |
| Retries | Model calls retry transient failures (429, 5xx, timeouts) with backoff. Booking requests are safe to retry through `Idempotency-Key`. |
| Interrupted work | Runs record a heartbeat; a run whose process died is finished as `interrupted` from its recorded steps and is never replayed. |

## Known limits (not hidden)

- **No sustained load test.** The longest local run was about 13,000 requests; nothing was run for hours, and no multi-instance test was done.
- **One Fargate task.** The rate limiter, the demo quota and the background-run tasks live in the process. With more than one task they would be
  per task, and a restart ends in-flight runs (recovered as `interrupted`, not lost silently).
- **Local numbers are not production numbers.** They show the cost of the code and the queries, not of the network or of RDS sizing.
- **`_free_slots` is a linear scan** (days × 15-minute steps × busy intervals). It is bounded by the 7-day window and a small busy list per
  person, so it stays in the low milliseconds, but it is not designed for people with thousands of meetings in the window.
- **Agent latency** is dominated by the model and is not improved by this code beyond fewer, cheaper steps and the background pattern above.
