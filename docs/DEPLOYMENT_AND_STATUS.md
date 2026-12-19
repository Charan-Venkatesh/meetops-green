# MeetOps - what we built, what is hosted, status and next steps

_Last updated: 19 December 2026_

MeetOps is an autonomous scheduling service with two interfaces over one service layer: a **REST API** and an **MCP server** (19 tools). An AI agent (NVIDIA `nemotron-3-ultra`) books, reschedules and cancels meetings, manages contacts and groups, and emails invitations.

## 1. What we built (in order)

1. **Core service** - FastAPI REST + FastMCP, shared service layer, PostgreSQL with an exclusion constraint against double-booking, transactional outbox for email, idempotency keys, audit log, sqlglot SQL guard with a read-only DB role.
2. **Agent loop** - NVIDIA LLM tool calling with memory, voice input (browser mic -> transcribe -> agent).
3. **UI** - single-page console (chat, calendar, people, audit) with voice.
4. **Contacts and groups** - up to 20 contacts per person, bulk import ("Name, email" lines), named groups, one shared meeting or separate back-to-back meetings.
5. **Google sign-in ("Continue with Gmail")** - the permissions are shown and approved first: identity, free/busy (`calendar.freebusy`) and creating/moving/deleting the meetings MeetOps books (`calendar.events`). Calendar only: no Gmail access.
6. **Email** - three back ends: SMTP, Amazon SES, Resend. Invites are sent from the organizer's Gmail when connected, otherwise through the configured back end.
7. **Tests** - 168 tests (REST, MCP, agent, groups, Google login), plus evaluation scripts in `evaluations/`.

## 2. What is hosted on AWS (region ap-southeast-2)

| Piece | Service | Purpose |
|---|---|---|
| App container | ECS Fargate (cluster/service `meetops`), image `python:3.12-slim`, code pulled from S3 `src.zip` at start | Runs REST + MCP + agent + outbox worker on port 8080 |
| Database | RDS PostgreSQL 16 (`meetops-db`) | All data |
| Secrets | Secrets Manager `meetops/app` | DB passwords, NVIDIA key, Google client ID/secret, token-encryption key |
| Email | Amazon SES (sandbox) | Fallback sender; reaches only verified addresses |
| HTTPS API | API Gateway HTTP API `j1dois3q5m` -> ECS public DNS | Public `https://j1dois3q5m.execute-api.ap-southeast-2.amazonaws.com` |
| Front end | Amplify Gen 3 static site `meetops-console` | Public site **https://meetops-console.amplify.app** (+ `/privacy.html`, `/terms.html`) |
| Build artifact | S3 `meetops-build-...-apse2` | Holds `src.zip` |
| Logs | CloudWatch `/ecs/meetops` | Debugging |
| IAM | `meetops-task-execution`, `meetops-task` | Task permissions (SES send, secrets read) |

Why API Gateway and not CloudFront or a load balancer: CloudFront is blocked until the AWS project is verified, and a load balancer costs extra.

**Google Cloud project:** OAuth client "MeetOps web", consent screen published to **Production**, Calendar API and Gmail API enabled, scopes `openid email profile calendar.freebusy calendar.events` (add `calendar.events` under Data access if it is missing).

## 3. How a request flows

Browser (Amplify) -> API Gateway -> ECS container (REST / MCP / agent) -> RDS. Booking, rescheduling and cancelling are mirrored by the outbox worker onto the organizer's own Google Calendar (one event per meeting; Google emails the guests). If the organizer has no Calendar permission (e.g. demo users), invites go out by email through SES/SMTP instead.

## 4. Balance and cost (checked 19 Dec 2026)

- AWS plan: **Free**, status active. Remaining credits: **about USD 139.42**, expiring **18 June 2027**.
- Cost this month so far: effectively USD 0 (covered by credits). Estimated run rate if left on: about **USD 35 per month** (Fargate task, RDS, public IPv4 and API Gateway).
- Google Cloud: no billing set up (free trial not started); APIs used are free.
- NVIDIA API: free catalog key, rate limited.
- Resend: not used (needs a domain we do not own).

## 4b. Hardening in place (19 Dec 2026)

- **Origin secret:** API Gateway adds `x-origin-secret` (value in Secrets Manager `meetops/app` as `ORIGIN_SECRET`); the app answers 403 to any request without it, except `/health`, `/ready` and loopback calls (the agent calls its own MCP server). Unset `ORIGIN_SECRET` = open (local and Docker Compose).
- **CORS** limited to `https://meetops-console.amplify.app` (`CORS_ORIGINS`).
- **Demo accounts:** AI calls capped per UTC day (`DEMO_DAILY_AGENT_CALLS=300`); `DEMO_ENABLED=false` switches them off.
- **API Gateway 30 s limit:** a slow multi-step assistant request can return 503 at about 30 s even though the container finishes it. Ask a simpler question or retry.

## 5. Known limits

- **SES is in sandbox** and AWS denied production access: SES only reaches verified addresses. Hence sending from the organizer's Gmail.
- **`calendar.events` is a sensitive scope.** Users see Google's "unverified app" warning (Advanced -> Go to MeetOps) and the app is capped at 100 users until Google verifies it (needs a demo video).
- Invites from a user who does not approve the Calendar permission fall back to SES (verified recipients only).
- Google Calendar invitations are sent by Google (no Gmail sending quota is used).
- The ECS public DNS changes on every restart; the API Gateway integration must be repointed (see section 7).
- Demo users have `@example.com` addresses; invites to them can never be delivered.
- Docker Compose was written but never run on the dev PC (no Docker there).

## 6. What to do next

1. **Rotate the NVIDIA API key** (it was shared in chat) and update `meetops/app` in Secrets Manager, then redeploy.
2. **Decide the lifetime.** The stack was meant for two weeks. Delete it when finished (section 8) to stop spend.
3. **Optional, for production use:** buy a domain -> verify it in Resend or SES (then invites no longer depend on the organizer's Gmail), attach it to Amplify, and submit the Google app for verification to remove the warning and the 100-user cap.
4. **Optional hardening:** put an Application Load Balancer or a fixed IP in front of ECS so the gateway never needs repointing; restrict the app security group to API Gateway only.
5. Run the test suite where Postgres is available (`docker compose up db` or a local install) before further changes.

## 7. Automatic deploys (CI/CD)

Every push to `main` from any laptop runs `.github/workflows/ci.yml` (tests + evaluations). When it passes, `.github/workflows/deploy.yml` ships the code to AWS by itself:

1. **backend** - `deploy/deploy_backend.sh`: packages the commit to S3, redeploys the ECS service, waits for it, repoints API Gateway at the new task.
2. **frontend** - `deploy/build_amplify_site.py` builds the console page, then `aws amplifygen3 deploy -e production --prebuilt public` publishes it to Amplify.

AWS access uses GitHub OIDC: the IAM role `meetops-github-deploy` can be assumed only by this repo's `main` branch, with short-lived tokens and no stored keys. A failed test blocks the deploy. Run it manually from the repo's **Actions -> deploy -> Run workflow** button.

Typical flow on any machine: `git clone`, edit, `git push origin main`, then watch **Actions**; the site updates in about 5-8 minutes.

## 8. Redeploying by hand (fallback)

```
git archive -o src.zip HEAD
aws s3 cp src.zip s3://<build-bucket>/src.zip
aws ecs update-service --cluster meetops --service meetops --force-new-deployment
# wait for rollout, read the new task public DNS, then:
aws apigatewayv2 update-integration --api-id j1dois3q5m --integration-id th88mgs \
  --integration-uri "http://<task-dns>:8080/{proxy}"
# front end (after UI change; regenerate deploy/amplify-site/public/index.html):
cd deploy/amplify-site && aws amplifygen3 deploy -e production --prebuilt public
```

## 9. Cleanup (stops all cost)

Delete in this order: Amplify app `meetops-console`; API Gateway `j1dois3q5m`; ECS service `meetops` (scale to 0 first) and cluster; RDS `meetops-db` (take a final snapshot if you want the data); Secrets Manager `meetops/app`; the S3 build bucket; SES identities; CloudWatch log group `/ecs/meetops`; security groups and VPC; IAM roles `meetops-task*` and `meetops-github-deploy` (plus the GitHub OIDC provider). In Google Cloud, delete the OAuth client or the project.

## 10. Security notes

- Secrets live only in Secrets Manager and a git-ignored `.env`; nothing sensitive is committed (`.env*` and `CLAUDE.md` are ignored).
- Refresh tokens are stored Fernet-encrypted; session tokens are stored hashed.
- Public endpoints are rate limited per IP; the agent can only run guarded, read-only SQL.
