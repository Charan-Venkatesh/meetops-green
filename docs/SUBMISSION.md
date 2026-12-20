# MeetOps: submission document

**Problem Statement 2.1: Dual Interface Agentic Service (API and MCP).**
An autonomous appointment-scheduling service. You say "Book a team sync tomorrow at 3 PM with Priya"; the agent finds Priya in the database, checks both calendars, books the slot, and sends the invitation. No manual steps, no double bookings, no duplicate meetings.

| | |
|---|---|
| Repository | https://github.com/Charan-Venkatesh/meetops-green |
| Console (UI) | https://meetops-console.amplify.app |
| REST API docs | https://j1dois3q5m.execute-api.ap-southeast-2.amazonaws.com/docs |
| MCP endpoint (streamable HTTP, bearer token) | https://j1dois3q5m.execute-api.ap-southeast-2.amazonaws.com/mcp |
| Reviewer demo tokens | `demo-alice-token`, `demo-rahul-token`, `demo-priya-token`, `demo-sam-token` |
| Requirement-by-requirement status | [REQUIREMENTS.md](REQUIREMENTS.md) |
| Illustrated PDF version | [docs/MeetOps_Submission.pdf](docs/MeetOps_Submission.pdf) (step-by-step, labeled screenshots) |

---

## 1. Project overview

**What it does**
- Books, reschedules and cancels meetings; adds and removes attendees; checks availability and suggests free slots.
- Keeps contacts (up to 20 per person) and named groups; books one shared meeting or separate back-to-back meetings.
- Understands plain English and voice ("Hey Cheery" wake word, speech-to-text by an NVIDIA model).
- Signs people in with Google. After the person approves the permissions, MeetOps writes, moves and deletes the meetings it books on that person's own Google Calendar, and Google emails the guests. Demo users get an email invitation instead.
- Never double-books: an overlap is refused and the next free slots are offered.

**Two interfaces, one core.** REST routers and MCP tools are thin adapters over a single service layer (`backend/services/appointments.py`). Tests assert the same behaviour and the same errors through both.

**Stack:** Python 3.12, FastAPI, asyncpg, PostgreSQL 16, FastMCP (MCP SDK 1.x), sqlglot, NVIDIA API (`nemotron-3-ultra` for the agent, a nemotron omni model for speech), Docker Compose, GitHub Actions, AWS.

## 2. Architecture

```mermaid
flowchart LR
  B[Browser console - Amplify] -->|HTTPS| GW[API Gateway]
  X[Claude Desktop / MCP Inspector] -->|HTTPS + bearer| GW
  C[curl / other apps] -->|HTTPS + bearer| GW
  GW -->|x-origin-secret| APP
  subgraph ECS[ECS Fargate: one container]
    APP[FastAPI app] --> REST[REST API]
    APP --> MCP[MCP server /mcp]
    APP --> AG[Agent runtime /agent/*]
    AG -->|MCP client, user's own token| MCP
    REST --> SVC[Service layer]
    MCP --> SVC
    OB[Outbox worker] --> SVC
  end
  AG -->|tool calling| LLM[(NVIDIA API)]
  SVC -->|app_rw parameterized SQL| PG[(RDS PostgreSQL 16)]
  SVC -->|app_ro views, READ ONLY tx| PG
  OB -->|events insert/patch/delete| GCAL[(Google Calendar)]
  OB -->|fallback email| SES[(Amazon SES / SMTP)]
  B -->|Sign in with Google| GOOG[(Google OAuth)]
  GOOG -->|callback| GW
```

**Layers**
1. **Adapters** (`api/`, `mcp_server/`): authentication, input validation, error mapping. No business rules.
2. **Services** (`services/`): all rules, authorization (scopes, organizer-only changes), audit logging.
3. **Persistence** (PostgreSQL): invariants live in the database, not in Python.
4. **Agent** (`agent/`): provider-agnostic LLM interface, MCP client, bounded loop, memory, step log.

**Key design choices**
- **Postgres is the calendar.** A GiST exclusion constraint (`no_double_booking`) makes a double booking impossible even under 20 simultaneous requests. Per-user advisory locks (taken in sorted order) prevent deadlocks.
- **One transaction per booking:** idempotency key, meeting, members, slots and outbox rows commit together. A conflict rolls back everything, so no email is queued for a failed booking.
- **Transactional outbox.** Slot blocking never depends on email or Google being up. A worker retries with backoff and then marks a row failed. For Google users it mirrors each booking, reschedule, cancel and guest change onto Google Calendar.
- **The model is never the authority.** The agent forwards the end user's token; the backend enforces permissions. Tool output is wrapped as untrusted data.
- **Agent loop:** discovers tools at runtime (`list_tools`), bounded steps and a deadline, tool errors are fed back so the model can correct itself, a deterministic idempotency key is injected for bookings so a looping model cannot duplicate meetings.
- **Memory and audit:** `conversations`, `messages`, `agent_runs`, `agent_steps` (decision, tool call, result, error, final) and `audit_log`.
- **Privacy:** seeded demo users are visible to everyone; Google users are private and become visible only to people who add them as a contact.

More detail: [docs/architecture.md](docs/architecture.md), [docs/design-decisions.md](docs/design-decisions.md), [docs/threat-model.md](docs/threat-model.md).

## 3. Integrations and APIs

### Integrations
| Integration | Used for | How |
|---|---|---|
| **NVIDIA API Catalog** | Agent reasoning and tool calling (`nvidia/nemotron-3-ultra-550b-a55b`); speech-to-text for voice | OpenAI-style chat completions with tools; retry with backoff |
| **Google OAuth** | Sign-in (name, email) | Authorization-code flow; HMAC-signed state bound to a browser cookie; scopes `openid email profile` |
| **Google Calendar API** | Free/busy check; create, move and delete the meetings MeetOps books | Scopes `calendar.freebusy` and `calendar.events` only (no Gmail). Refresh tokens are Fernet-encrypted at rest. Guests get Google's own invites |
| **Amazon SES / SMTP / Resend** | Fallback invitations (demo users, or no Calendar permission), with `.ics` attachment | Chosen by `EMAIL_BACKEND` |
| **Jitsi** | Unguessable video-meeting link per meeting | Generated link, no account needed |
| **MCP (Model Context Protocol)** | Agent-compatible tool server | Streamable HTTP at `/mcp`, bearer token required |

### MCP tools (19)
`book_appointment`, `book_separate_meetings`, `cancel_appointment`, `reschedule_appointment`, `add_member`, `remove_member`, `find_members`, `check_availability`, `list_appointments`, `get_appointment`, `add_contact`, `list_contacts`, `remove_contact`, `import_contacts`, `save_group`, `list_groups`, `remove_group_members`, `delete_group`, `query_database_readonly`.

### REST API (all need `Authorization: Bearer <token>` unless noted)
| Area | Endpoints |
|---|---|
| Appointments | `POST /appointments` (with `Idempotency-Key`), `GET /appointments`, `GET /appointments/{id}`, `PATCH /appointments/{id}` (reschedule), `POST /appointments/{id}/cancel`, `POST /appointments/separate` |
| Members | `POST /appointments/{id}/members`, `DELETE /appointments/{id}/members/{email}`, `GET /members?q=` |
| Availability | `GET /availability?start=&end=` (returns free-slot suggestions) |
| Contacts and groups | `GET/POST /contacts`, `POST /contacts/import`, `DELETE /contacts/{email}`, `GET/POST /groups`, `DELETE /groups/{name}`, `DELETE /groups/{name}/members` |
| Analytics | `POST /reports/query` (read-only SQL, guarded) |
| Agent | `POST /agent/chat`, `GET /agent/sessions[/{id}]`, `GET /agent/runs[/{id}]`, `POST /agent/transcribe` |
| Account | `GET /me`, `POST /me/timezone`, `DELETE /me/calendar`, `POST /auth/logout`, `GET /auth/config` (public), `GET /auth/google/login` and `/auth/google/callback` (public) |
| Audit and health | `GET /audit/logs`, `GET /health`, `GET /ready` (public) |

**Agent call, for slow requests:** `POST /agent/chat` with `"background": true` returns `202` immediately; poll `GET /agent/runs/{run_id}` until `status` is not `running`. The console does this so a long booking never hits the 30 s API Gateway limit.

## 4. Security and guardrails

| Threat | Defence |
|---|---|
| SQL injection | Bound parameters everywhere; the free-form read tool goes through a sqlglot AST validator (single `SELECT`, allowlisted views and functions, forced `LIMIT`) |
| Validator bypass | Defence in depth: `app_ro` role can read two views only, read-only transaction, 3 s statement timeout, small pool |
| Cross-user data | Views filter on a transaction-local user id; unset means zero rows |
| Prompt injection, confused deputy | Agent uses the user's own token; organizer-only mutations enforced server-side |
| Double booking, races | Exclusion constraint plus advisory locks; tested with 20 simultaneous bookings |
| Duplicates, looping model | Persistent idempotency keys; injected deterministic key for bookings |
| Runaway agent | Maximum steps, global deadline, per-call timeouts |
| Secrets | Environment-only (AWS Secrets Manager); tokens stored hashed; arguments redacted in logs; Google refresh tokens encrypted |
| Public deployment | API Gateway origin secret (the container refuses direct hits), CORS limited to the console, demo accounts capped at 300 AI calls per day and switchable off |

## 5. Testing and evaluation

- **228 automated tests** against a real PostgreSQL and a real MCP server process (REST/MCP parity, SQL guard with 60+ attack strings, concurrency, idempotency, authorization, isolation, outbox retry, Google login, Google Calendar sync with a fake Calendar server, NVIDIA client retries, agent memory across restarts).
- **Schedule test matrix** (`tests/test_schedules.py`, 49 cases): every overlap geometry, back-to-back, durations, invalid input, time zones and daylight saving, reschedule and cancel edge cases, groups, concurrency, idempotency, suggestions.
- **13 end-to-end evaluation scenarios** (`evaluations/run.py`): book, double booking, multi-turn reschedule, members, cancel, read-only analytics, `DROP TABLE` blocked and logged, injection payloads inert, ambiguity, LLM failure, unauthorized cancel, user isolation, memory across restarts. Passes in deterministic mode and against the live NVIDIA model.
- **Live check against the deployed API** (`evaluations/live_schedules.py`): 37 of 37 checks passed on 19 Dec 2026 against the AWS deployment.
- **Docker Compose** is built and started in CI on every push; it books a meeting over REST, checks the mail arrives, and runs the evaluations inside the network.

## 6. Code reviews

| Review | What it found | Result |
|---|---|---|
| Review of the Google sign-in and voice branch | Login CSRF in OAuth; unbounded upload buffering in `/agent/transcribe`; weak callback error handling; unbounded voice log | **Fixed**, with a regression test for the CSRF case |
| Review of the Calendar-only change | Adding guests did not bump the meeting version, so Google would not see new guests | **Fixed** (`add_members` bumps the version); 5 tests with a fake Google Calendar |
| Hardening review of the public deployment | Container reachable around the gateway; open CORS; unlimited demo AI use | **Fixed:** origin secret, CORS limit, daily demo cap |
| Live testing on AWS | Assistant requests of about 27 s hit API Gateway's 30 s limit and showed "Failed to fetch" | **Fixed:** background chat plus polling (`background: true`); test added |
| Pipeline review | CI deploys only `main`; our Calendar work sat on another branch, so the site was stale | **Fixed:** merged to `main`, deployed, verified live |

Open items, stated plainly: the shared demo tokens are public by design (switch off with `DEMO_ENABLED=false` when review ends); the agent books without asking for confirmation; first names go to the speech model; one secret is used for both HMAC and Fernet; the AI model occasionally answers in prose instead of acting (the live evals retry behaviour scenarios up to 3 times, never the security ones). Log: [docs/code-review-log.md](docs/code-review-log.md).

## 7. How it is deployed

**Hosting (AWS, region ap-southeast-2)**

| Piece | Service |
|---|---|
| App (REST + MCP + agent + outbox worker) | ECS Fargate, `python:3.12-slim`, code pulled from S3 at start |
| Database | RDS PostgreSQL 16 |
| Public HTTPS API | API Gateway (HTTP API) in front of the container |
| Web console | AWS Amplify (static site) |
| Secrets | AWS Secrets Manager (DB passwords, NVIDIA key, Google client, encryption key, origin secret) |
| Email fallback | Amazon SES (sandbox) |
| Logs | CloudWatch |

**CI/CD (GitHub Actions)**
1. **`ci`** on every push: unit and integration tests, deterministic evaluations, and a Docker Compose job that starts the full stack.
2. **`deploy`** after `ci` passes on `main`: GitHub assumes an AWS role over short-lived OIDC credentials (no stored keys; the role trusts only this repo's `main`).
   - *Backend:* zip the commit to S3, force a new ECS deployment, wait until stable, point API Gateway at the new task, health-check `/ready`.
   - *Front end:* build the static site with the API address and publish it to Amplify.
3. **`live-evals`** (manual): the evaluation scenarios against the real NVIDIA model.

**Run it locally:** `cp .env.example .env`, add `NVIDIA_API_KEY`, then `docker compose up --build`. REST at `:8000/docs`, MCP at `:8001/mcp`, console at `:8002`, mail inbox at `:8025`.

Details and the shutdown/cleanup list: [docs/DEPLOYMENT_AND_STATUS.md](docs/DEPLOYMENT_AND_STATUS.md), [DEPLOY.md](DEPLOY.md).

## 8. Public use

**For reviewers (no setup)**
1. Open https://meetops-console.amplify.app and click **Try a demo user instead**, or call the API with a demo token.
2. Type "Book a 30 minute call with Rahul tomorrow at 10 AM", then "Cancel it".
3. Try booking the same slot again: it is refused and free slots are suggested.
4. Open **Agent traces** to see the step-by-step reasoning and the audit trail.
5. MCP: in MCP Inspector choose *Streamable HTTP*, URL `https://j1dois3q5m.execute-api.ap-southeast-2.amazonaws.com/mcp`, header `Authorization: Bearer demo-alice-token`.

```bash
curl -X POST https://j1dois3q5m.execute-api.ap-southeast-2.amazonaws.com/appointments \
  -H 'Authorization: Bearer demo-alice-token' -H 'Content-Type: application/json' \
  -d '{"title":"Sync","start_at":"2026-12-28T10:00:00","end_at":"2026-12-28T10:30:00","member_emails":["rahul@example.com"]}'
```

**For anyone with a Google account**
1. Open the console and click **Sign in with Google**.
2. Read the permissions on the sign-in panel, then approve on Google's screen: name and email, free/busy, and creating, moving and deleting the meetings MeetOps books. MeetOps never reads email or other calendar events.
3. Ask the assistant to book, move or cancel. Events appear on your own Google Calendar and your guests receive Google's invitation.
4. Disconnect any time from the calendar card in the console (this also revokes MeetOps' token at Google).

Nothing else is required of end users. The Google Cloud and AWS setup is a one-time owner task.

**Current limits (honest list)**
- Google shows an "unverified app" warning for the sensitive Calendar scope, and the app is capped at 100 users until Google verification is completed (Advanced, then Go to MeetOps).
- Amazon SES is in sandbox mode, so fallback email reaches verified addresses only; Google Calendar invitations are not affected.
- Free/busy covers meetings made in MeetOps plus the signed-in user's Google Calendar free/busy.
- The stack costs about USD 35 a month and is intended to run for the evaluation period only.
