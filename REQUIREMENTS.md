# Requirements and status

Problem Statement 2.1 - **Dual Interface Agentic Service (API and MCP)**. This file lists every requirement verbatim, where it is implemented, how it is proven, and what is still pending. _Checked 19 December 2026 against the code, CI, and the live deployment._

## Context

> Modern backend systems increasingly require autonomous agents that are accessible both through traditional application interfaces and standardized protocol servers. Candidates must build an autonomous appointment scheduling service that exposes functionality to book, cancel, reschedule, and manage meeting members seamlessly via standard API endpoints and a Model Context Protocol (MCP) server implementation.

## Core requirements

| # | Requirement | Status | Implementation | Proof |
|---|---|---|---|---|
| R1 | **Dual interface architecture.** One scheduling service (book, cancel, reschedule, manage members) exposed through standard Web API endpoints **and** an agent-compatible protocol server. | Done | `backend/services/appointments.py` (single service layer), `backend/api/app.py` (REST), `backend/mcp_server/server.py` (19 MCP tools) | `tests/test_rest_mcp.py` asserts identical behaviour and errors through both. Live: `GET /docs`, `POST /mcp` |
| R2 | **Agent loop and tool calling.** Interprets natural language, dynamically selects MCP tools, executes, synthesizes results. | Done | `backend/agent/executor.py` (discovers tools with `list_tools` at runtime, bounded steps and deadline, self-correction), NVIDIA `nemotron-3-ultra` via `backend/agent/llm.py`, real MCP client | Live evals: **13 of 13** pass against the real model (`evaluations/report-live.md`). Voice and chat tested on the deployed site |
| R3 | **Database access guardrails.** Strict connection management, query validation, read-only execution for unsafe operations. | Done | `backend/security/sql_guard.py` (sqlglot AST: single SELECT, allowlisted views and functions, forced LIMIT), `backend/services/reports.py`, `migrations/002_security.sql` (role `app_ro`: read-only, `statement_timeout 3s`, connection limit 5), pooled connections in `backend/core/db.py` | `tests/test_sql_guard.py`, `tests/test_readonly.py`, eval scenarios 6, 7, 8, 12 |
| R4 | **Context and memory.** Multi-turn conversation context, persistent state, structured step-by-step reasoning logs and audit trails. | Done | `backend/agent/memory.py`; tables `conversations`, `messages`, `agent_runs`, `agent_steps`, `audit_log` | Eval scenarios 3 and 13 (memory survives a new runtime); `/agent/runs/{id}`, `/audit/logs`; "Agent traces" page in the console |

## Technical constraints

| # | Constraint | Status | Implementation | Proof |
|---|---|---|---|---|
| T1 | **Strict SQL injection prevention**: parameterized tool arguments and query parsing validation. | Done | Bound parameters everywhere (asyncpg `$n`), sqlglot validator for the free-form read tool. Threat model in `docs/threat-model.md` | Eval 8 (injection payload stored inertly, schema intact), `tests/test_sql_guard.py` |
| T2 | **Docker Compose** for the database, MCP server instance and agent runtime service. | Done | `docker-compose.yml`: `db`, `migrate`, `api`, `mcp-server`, `agent`, `mailpit`, `evals` | CI job `compose` builds and starts the whole stack, books a meeting over REST, confirms the invitation in the mail sink, and runs the evals inside the Compose network |

## Submission deliverables

| # | Deliverable | Status | Where |
|---|---|---|---|
| D1 | GitHub repository: production-ready MCP server and agent runtime, with execution instructions | Done | github.com/Charan-Venkatesh/meetops-green (private). `README.md` quick start, `docs/` |
| D2 | `docker-compose.yml` orchestrating DB, MCP server and agent interface, with setup documentation | Done | `docker-compose.yml`, README "Quick start", CI-proven |
| D3 | End-to-end evaluation scripts: successful tool invocations, database query execution, error-handling paths | Done | `evaluations/run.py` (13 scenarios). Deterministic mode and live-model mode both pass 13 of 13. Reports in `evaluations/report-mock.md` and `report-live.md` |
| D4 | Public deployed URL of the API and MCP server endpoints | Done | See below |

### Public endpoints (live)

| What | URL |
|---|---|
| Console (UI) | https://meetops-console.amplify.app |
| REST API docs | https://j1dois3q5m.execute-api.ap-southeast-2.amazonaws.com/docs |
| REST base | https://j1dois3q5m.execute-api.ap-southeast-2.amazonaws.com |
| MCP server (streamable HTTP, bearer token) | https://j1dois3q5m.execute-api.ap-southeast-2.amazonaws.com/mcp |
| Health | `/health`, `/ready` |

Reviewer access: demo bearer tokens `demo-alice-token`, `demo-rahul-token`, `demo-priya-token`, `demo-sam-token` (seeded demo data). Without a token `/mcp` returns 401. Verified: `initialize` succeeds with a token.

## Pending items

**Against the stated requirements: none.** All four core requirements, both technical constraints and all four deliverables are met and verified.

**Beyond the requirements (hardening and polish)**

| # | Item | Why it matters | Who |
|---|---|---|---|
| P1 | Rotate the NVIDIA API key (shared in chat earlier), then update AWS secret `meetops/app` and GitHub secret `NVIDIA_API_KEY` | Key exposure | You, then me |
| P2 | ~~Restrict the shared demo users~~ **Done (19 Dec 2026):** demo AI calls are capped at 300 per UTC day (`DEMO_DAILY_AGENT_CALLS`); set `DEMO_ENABLED=false` in the task definition to switch the demo accounts off when review ends | Protects the NVIDIA quota | Done |
| P3 | ~~Stop direct access to the container~~ **Done (19 Dec 2026):** API Gateway adds a secret header (`x-origin-secret`, stored in Secrets Manager) and the app returns 403 to anything without it, except `/health`, `/ready` and its own loopback calls. CORS is limited to `https://meetops-console.amplify.app` | Container was reachable directly, bypassing the gateway rate limit | Done |
| P4 | Complete your own Gmail sign-in so invites send from your address | Bhavyasri's first invite is unsent (AWS email reaches only verified addresses) | You, then me |
| P5 | Email to anyone without Gmail sign-in: appeal the SES sandbox denial or verify a domain | Without it, delivery depends on the organizer's Gmail | You (domain), me |
| P6 | Google app verification (demo video) | Removes the "unverified app" warning and the 100-user cap | You |
| P7 | Decide the shutdown date; run the cleanup list in `docs/DEPLOYMENT_AND_STATUS.md` | About USD 35 a month, about USD 139 credits left | You |

## Known limitations

- Invites outside verified addresses depend on the organizer's Gmail (or a domain).
- Free/busy covers meetings made in this system plus the signed-in user's Google Calendar free/busy.
- The AI model sometimes answers in prose instead of acting; the live evals retry behaviour scenarios up to three times and never retry the security ones.
