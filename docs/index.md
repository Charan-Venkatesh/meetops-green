# MeetOps knowledge map

Notes link with `[[wikilinks]]`, so this folder opens as an Obsidian vault.

- [[architecture]] - one service layer, three doors (REST, MCP, agent)
- [[design-decisions]] - why Postgres exclusion constraints, outbox, two DB roles
- [[threat-model]] - SQL guard, per-user views, audit, token handling
- [[eval-report]] and [[test-report]] - evidence, not claims
- [[code-review-log]] - findings and what was fixed

## Request path
client -> REST `/appointments` or MCP `/mcp` or agent `/agent/chat` -> `AppointmentService` -> Postgres (rw role) -> audit_log + notification_outbox -> email (Gmail connector or SMTP)
Reads for reports use the read-only role through the SQL guard (see [[threat-model]]).
