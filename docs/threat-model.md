# Threat model

Principle: **the model is never the authority.** Identity, permissions, SQL safety and data integrity are enforced
by the backend and the database, whatever the LLM outputs.

| Threat | Mitigation | Evidence (tests) |
|---|---|---|
| SQL injection via tool/REST args | Bound parameters only; no string-built SQL; title/queries stored as inert text | `test_sql_injection_in_ordinary_arguments_is_inert`, `test_find_members_is_safe...` |
| LLM-written destructive SQL | AST validator: single `SELECT`, view allowlist, function allowlist/denylist, introspection nodes blocked, no comments/CTE abuse, forced `LIMIT`; executed text is regenerated from the AST | `tests/test_sql_guard.py` (60+ cases) |
| Validator bypass | Defense in depth: `app_ro` role has `SELECT` on two views only, `default_transaction_read_only`, `BEGIN READ ONLY`, 3s `statement_timeout`, pool max 3 | `test_ro_role_cannot_write_or_read_base_tables`, `...statement_timeout_is_enforced` |
| Reading other users' data via analytics | Views filter on transaction-local `app.user_id`; unset ⇒ zero rows | `test_query_returns_only_the_callers_meetings` |
| Prompt injection / confused deputy | Agent forwards the **end user's** token; backend enforces scopes and organizer-only mutations; tool output wrapped as untrusted data | `test_agent_cannot_exceed_the_users_own_permissions`, `test_injected_text_in_titles...` |
| Double booking / races | `EXCLUDE USING gist (user_id WITH =, slot WITH &&)` plus per-user advisory locks in sorted order (exclusion-constraint inserts alone can deadlock under contention) | `test_20_simultaneous_bookings_one_winner`, deadlock test |
| Duplicate bookings (retries, looping LLM) | Persistent idempotency keys; agent injects a deterministic key for `book_appointment` | `test_idempotency...`, `test_duplicate_booking_calls_by_a_looping_model...` |
| Runaway agent | `MAX_STEPS`, global deadline, per-call timeouts | `test_max_steps_is_enforced`, `test_deadline_is_enforced` |
| Secret leakage | Env-only secrets; tokens stored as SHA-256; arguments redacted in step/audit logs | `test_tokens_and_secrets_are_redacted...` |
| Unauthenticated access | Bearer auth on REST, MCP (ASGI middleware) and agent; scopes per capability | `test_rest_auth`, `test_mcp_requires_token` |
| Email failure | Outbox + exponential backoff + dead-letter (`failed`); booking unaffected | `tests/test_outbox.py` |

Residual risks: demo tokens are public by design (disable `SEED_DEMO`); no rate limiting at the edge (use the host's
proxy/WAF); MCP DNS-rebinding protection is off because every request needs a bearer token.
