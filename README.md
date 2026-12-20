# MeetOps AI: Dual-Interface Agentic Scheduling Service

Autonomous appointment scheduling exposed through **both** a REST API and a **Model Context Protocol (MCP) server**,
with an **agent runtime** that turns natural language into MCP tool calls, guarded database access, persistent memory
and a full audit trail. (Problem Statement 2.1.)

```
 Browser / curl ──► REST API  ──┐
                                ├──► AppointmentService ──► PostgreSQL (exclusion constraint, outbox, audit)
 Claude Desktop / Inspector ──► MCP server (/mcp) ┘                 ▲
                                      ▲                             │ memory, steps, audit
 "Book Rahul at 10" ──► Agent runtime ┘── NVIDIA LLM (tool calling)  │
                         (real MCP client, forwards the user's token)┘
```

**One service layer, two thin adapters.** REST routers and MCP tools contain no business rules; both call
`backend/services/appointments.py`. Tests assert identical behaviour and identical errors through both.

## Quick start (one command)

```bash
cp .env.example .env            # add NVIDIA_API_KEY (get one at https://build.nvidia.com)
docker compose up --build
```

| What | URL |
|---|---|
| REST API + Swagger | http://localhost:8000/docs |
| MCP server (streamable HTTP) | http://localhost:8001/mcp |
| Agent runtime + console UI (text + voice + live trace) | http://localhost:8002 |
| Email inbox (Mailpit) | http://localhost:8025 |

Containers: `db` (PostgreSQL 16), `migrate` (one-shot), `api`, `mcp-server`, `agent`, `mailpit`.
The agent talks to the MCP server over HTTP as a real MCP client.

**Demo users** (seeded when `SEED_DEMO=true`; **disable in any real deployment**): tokens
`demo-alice-token`, `demo-rahul-token`, `demo-priya-token`, `demo-sam-token`.

```bash
# REST
curl -X POST localhost:8000/appointments -H 'Authorization: Bearer demo-alice-token' -H 'Content-Type: application/json' \
  -d '{"title":"Sync","start_at":"2026-12-18T10:00:00","end_at":"2026-12-18T10:30:00","member_emails":["rahul@example.com"]}'
# Agent
curl -X POST localhost:8002/agent/chat -H 'Authorization: Bearer demo-alice-token' -H 'Content-Type: application/json' \
  -d '{"message":"Book a 30 minute call with Rahul tomorrow at 10 AM"}'
# Full reasoning/audit trail of that run
curl localhost:8002/agent/runs/<run_id> -H 'Authorization: Bearer demo-alice-token'
```
MCP: open **MCP Inspector** (`npx @modelcontextprotocol/inspector`), choose *Streamable HTTP*, URL
`http://localhost:8001/mcp`, header `Authorization: Bearer demo-alice-token`.

Naive datetimes (no UTC offset) are interpreted in the **caller's timezone**; aware ones are converted to UTC.

## MCP tools ↔ REST endpoints

| MCP tool | REST |
|---|---|
| `book_appointment` | `POST /appointments` (`Idempotency-Key` header) |
| `cancel_appointment` | `POST /appointments/{id}/cancel` |
| `reschedule_appointment` | `PATCH /appointments/{id}` |
| `add_member` / `remove_member` | `POST /appointments/{id}/members` / `DELETE /appointments/{id}/members/{email}` |
| `find_members` | `GET /members?q=` |
| `check_availability` | `GET /availability` |
| `list_appointments` / `get_appointment` | `GET /appointments` / `GET /appointments/{id}` |
| `query_database_readonly` | `POST /reports/query` |

Also: `POST /agent/chat`, `GET /agent/sessions[/{id}]`, `GET /agent/runs/{id}`, `GET /audit/logs`, `/health`, `/ready`.

## Requirement map

| Requirement | Where |
|---|---|
| Dual interface (book/cancel/reschedule/members) | `services/appointments.py`, `api/app.py`, `mcp_server/server.py` |
| Agent loop, dynamic tool discovery, synthesis | `agent/executor.py` (`list_tools` at runtime, bounded steps + deadline, self-correction) |
| DB guardrails | `security/sql_guard.py`, `services/reports.py`, `migrations/002_security.sql`, `core/db.py` |
| Memory + reasoning logs + audit | `agent/memory.py`, tables `conversations/messages/agent_runs/agent_steps/audit_log` |
| SQL injection prevention | bound parameters everywhere + AST validator (see `docs/threat-model.md`) |
| Docker Compose (DB, MCP, agent) | `docker-compose.yml` |
| E2E evaluation scripts | `evaluations/run.py` → `evaluations/report-*.md` |

## Tests and evaluations

```bash
pip install -r requirements.txt aiosmtpd
python -m pytest -q                 # 130+ tests, real PostgreSQL + real MCP server process
python -m evaluations.run           # 13 end-to-end scenarios (deterministic MockLLM)
python -m evaluations.run --live    # same scenarios with the real NVIDIA model
docker compose run --rm evals       # evals inside Compose
```
Tests need a local PostgreSQL (superuser `postgres`/`postgres`, override with `TEST_ADMIN_URL`). They cover: SQL guard
(60+ attack strings), double-booking and 20-way concurrent races, deadlock freedom, idempotency, authorization,
per-user data isolation, REST/MCP parity, outbox retry/dead-letter with a real SMTP server, NVIDIA client retries,
agent memory across a runtime restart, step caps/deadlines, prompt-injection and confused-deputy cases.

## Live deployment

| What | URL |
|---|---|
| Console | https://meetops-console.amplify.app |
| REST docs | https://j1dois3q5m.execute-api.ap-southeast-2.amazonaws.com/docs |
| MCP endpoint (streamable HTTP, `Authorization: Bearer <token>`) | https://j1dois3q5m.execute-api.ap-southeast-2.amazonaws.com/mcp |

**Performance:** measured latency, concurrency and memory results and their limits are in [docs/PERFORMANCE.md](docs/PERFORMANCE.md) (`python -m evaluations.perf_check`).

**Documentation:** the complete book ([docs/MeetOps_Complete_Book.pdf](docs/MeetOps_Complete_Book.pdf), 62 pages: usage with screenshots, architecture, function reference, deployment, runbook, tests) and the short [submission summary](docs/SUBMISSION.md).

Demo tokens: `demo-alice-token`, `demo-rahul-token`, `demo-priya-token`, `demo-sam-token`. It runs on AWS (ECS Fargate, RDS,
API Gateway, Amplify) and redeploys on every push to `main` once CI passes. See `docs/DEPLOYMENT_AND_STATUS.md` and
`REQUIREMENTS.md` (requirement-by-requirement status).

## Deploying publicly (single URL)

`python -m backend.main` serves REST, `/mcp`, `/agent/*` and the console from one process (the default `CMD`).
On AWS (see `DEPLOY.md`) or any Docker host: deploy the Dockerfile, add a Postgres plugin, set `DATABASE_URL_ADMIN`, `DATABASE_URL_RW`,
`DATABASE_URL_RO` (roles created by `python -m backend.migrate`, run it as a release command), `NVIDIA_API_KEY`,
SMTP vars, and `MCP_URL=https://<your-host>/mcp`. Keep `SEED_DEMO=true` only for the reviewer demo, with its tokens documented.
Verify MCP with Inspector against the public URL before submitting.

## Email invitations & the calendar

The slot is blocked **inside PostgreSQL** (source of truth) in the booking transaction. Invitations are queued in a
transactional outbox and sent by a worker as an email with an `.ics` attachment (stable `UID`, increasing `SEQUENCE`,
`METHOD:CANCEL` on cancel), so Gmail/Outlook/Apple Calendar update the same event. Meeting links are unguessable Jitsi rooms.
An attendee's *personal* calendar is only blocked after they accept/add the invite. Signed-in users (Google sign-in) also
have their Google Calendar **free/busy** checked when booking. Invites go out from the organizer's own Gmail when they
granted that permission, otherwise through the configured backend (SMTP, Amazon SES or Resend).

## Known limitations (honest list)

* The live model passes 13/13 end-to-end scenarios (`evaluations/report-live.md`; run it from Actions -> live-evals, needs the `NVIDIA_API_KEY` secret). A live model sometimes answers in prose instead of calling a tool, so behaviour scenarios are retried up to 3 times and the attempt count is reported; security scenarios are never retried.
* Docker Compose is exercised in CI on every push (stack up, booking over REST, mail received, evals inside the network).
* Amazon SES is in sandbox mode (verified recipients only); use the organizer's Gmail or verify a domain to reach anyone.
* `meet.jit.si` may require a moderator login; swap `JITSI_BASE_URL` or the link generator if so.
* Directory search (`find_members`) is visible to every authenticated user, which is fine for one organization, not for multi-tenant SaaS.
* Free/busy only reflects meetings made in this system.
