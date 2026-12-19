# Deployment: AWS only (Amplify front end + API Gateway + ECS Fargate + RDS)
MeetOps is hosted on AWS (region ap-southeast-2). Render is no longer used. Everything about the live stack, how to
redeploy after a code change, costs and cleanup is in `docs/DEPLOYMENT_AND_STATUS.md` and `docs/AWS_DEPLOYMENT.md`.

- Public site: https://meetops-console.amplify.app  (static front end in `deploy/amplify-site/`)
- API: API Gateway -> ECS Fargate task (`deploy/aws-start.sh` migrates, then runs `python -m backend.main`) -> RDS PostgreSQL 16
- Google sign-in redirect URI to register in Google Cloud: `<API base URL>/auth/google/callback`
- Scopes requested (Calendar only): `openid email profile calendar.freebusy calendar.events`
- Demo users have public tokens (`SEED_DEMO=true`). Set `SEED_DEMO=false` once the review is over.

---
# Public deployment checklist (Deliverable 4)

Goal: one public HTTPS URL serving REST (`/docs`), MCP (`/mcp`) and the agent (`/agent/chat`), as in `backend/main.py`.
The production stack is AWS (above). The checklist below is generic for any host that runs a Dockerfile with managed Postgres.

## 0. Before you deploy (local, 10 min)
- [ ] `docker compose up --build` runs clean; open http://localhost:8000/docs, http://localhost:8002, http://localhost:8025.
- [ ] `docker compose run --rm evals` passes 13/13.
- [ ] `python -m evaluations.run --live` with a real `NVIDIA_API_KEY`; save the output to `docs/eval-report-live.md`.
- [ ] Commit and push to a public GitHub repo (check `.env` is not committed; only `.env.example`).

## 1. Create the services
- [ ] New project from the GitHub repo; builder = Dockerfile (default `CMD` is `python -m backend.main`).
- [ ] Add a PostgreSQL 16 database.
- [ ] Note: `migrate.py` creates the `app_rw` and `app_ro` roles, so it needs a superuser-capable URL.
      If your host's Postgres user cannot `CREATE ROLE`, use a host that allows it (RDS does: use the master user) or run migrate from your machine against the public DB URL.

## 2. Environment variables
| Variable | Value |
|---|---|
| `DATABASE_URL_ADMIN` | the provider's admin/owner connection string |
| `DATABASE_URL_RW` | same host/db, user `app_rw`, password = `APP_RW_PASSWORD` |
| `DATABASE_URL_RO` | same host/db, user `app_ro`, password = `APP_RO_PASSWORD` |
| `APP_RW_PASSWORD`, `APP_RO_PASSWORD` | long random strings (not the `.env.example` defaults) |
| `NVIDIA_API_KEY`, `NVIDIA_MODEL` | your key; a model with solid tool calling |
| `MCP_URL` | `https://<your-host>/mcp` (the agent calls the MCP server over HTTP) |
| `RUN_OUTBOX_WORKER` | `true` |
| `SMTP_HOST/PORT/USER/PASS`, `SMTP_STARTTLS`, `SENDER_EMAIL` | a real relay (Brevo/Resend/Gmail app password), or leave unset and accept that emails won't send |
| `SEED_DEMO` | `true` only for the reviewer demo window |
| `PORT` | usually injected by the host |

## 3. Run migrations (release command)
- [ ] Release/pre-deploy command: `python -m backend.migrate` (schema, roles, views, demo seed if enabled).
- [ ] Confirm it succeeded in the logs before the app starts.

## 4. Smoke-test the live URL (replace `$H`)
```powershell
$H = "https://<your-host>"
curl "$H/health"
curl "$H/ready"                       # expect {"status":"ready"}
curl "$H/docs"                        # Swagger loads
curl -X POST "$H/appointments" -H "Authorization: Bearer demo-alice-token" -H "Content-Type: application/json" -d '{\"title\":\"Sync\",\"start_at\":\"2026-12-18T10:00:00\",\"end_at\":\"2026-12-18T10:30:00\",\"member_emails\":[\"rahul@example.com\"]}'
curl -X POST "$H/agent/chat" -H "Authorization: Bearer demo-alice-token" -H "Content-Type: application/json" -d '{\"message\":\"List my appointments\"}'
curl "$H/mcp"                         # expect 401 without a token (auth works)
```
- [ ] MCP Inspector (`npx @modelcontextprotocol/inspector`): Streamable HTTP, URL `$H/mcp`, header `Authorization: Bearer demo-alice-token`; confirm 10 tools listed and `book_appointment` works.
- [ ] Try `query_database_readonly` with `DROP TABLE x`; expect a guardrail rejection.
- [ ] Double-book the same slot; expect a `conflict` error with `suggested_slots`.
- [ ] `GET /agent/runs/<run_id>` shows the step-by-step trace.

## 5. Finish
- [ ] Put the live URLs in the README top section: REST/Swagger, `/mcp`, agent console.
- [ ] Note the demo tokens and that data is seeded demo data.
- [ ] After review, set `SEED_DEMO=false` and rotate the DB passwords.
- [ ] Free tiers sleep: hit `/health` a few minutes before reviewers test, or use a plan that stays awake.

## Common failure points
- `/ready` returns 503: the RW/RO URLs are wrong or migration did not run.
- Agent says "scheduling tool server is unavailable": `MCP_URL` is wrong. It must be the public or internal URL of `/mcp`.
- 421/403 on `/mcp` behind a proxy: the server disables DNS-rebinding protection already, so check the path (`/mcp`, no extra prefix).
- Emails missing: check SMTP vars and the outbox worker flag; failed sends retry then dead-letter.
