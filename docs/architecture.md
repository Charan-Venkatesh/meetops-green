# Architecture

```mermaid
flowchart LR
  U[User / browser console] -->|text, voice| AG[Agent runtime :8002]
  C[curl / apps] --> API[REST API :8000]
  X[MCP Inspector / Claude Desktop] --> MCP[MCP server :8001 /mcp]
  AG -->|MCP client, user's own bearer token| MCP
  AG -->|chat completions + tools| LLM[(NVIDIA API Catalog)]
  API --> SVC[AppointmentService / ReportService]
  MCP --> SVC
  SVC -->|app_rw: parameterized SQL| PG[(PostgreSQL)]
  SVC -->|app_ro: views, READ ONLY tx| PG
  AG -->|conversations, runs, steps| PG
  W[Outbox worker] --> PG
  W -->|SMTP + .ics| MAIL[(Mailpit / SMTP provider)]
```

## Layers
1. **Adapters** (`api/`, `mcp_server/`): authentication, input validation, error mapping. No rules.
2. **Services** (`services/`): all business rules, authorization (scopes + organizer-only), audit.
3. **Persistence**: PostgreSQL. Invariants live in the database, not in Python.
4. **Agent** (`agent/`): provider-agnostic LLM interface, MCP client, loop, memory, step logging.

## Booking transaction (one commit)
`idempotency key` → `meeting` → `members` → `member_slots` (GiST exclusion constraint = double-booking guard)
→ `notification_outbox` rows → `COMMIT`. A conflict rolls back everything; no email is ever queued for a failed booking.
Slot insertion first takes per-user advisory locks in sorted order (serializing bookings that touch the same people, deadlock-free); the exclusion constraint remains the authoritative guard.

## Agent loop
```
open conversation (ownership checked) → persist user message → create run
connect to MCP with the user's token → list_tools (dynamic discovery)
repeat ≤ MAX_STEPS within a DEADLINE:
    llm(system prompt + last N messages + state, tools)
    no tool calls → final answer
    else for each call: validate → (inject idempotency key for bookings) → MCP call_tool → log → feed back
        tool errors are returned to the model (<tool_result untrusted>) so it can self-correct
persist answer, conversation state (last_meeting, resolved people), run status
```
Each run stores `decision / tool_call / tool_result / error / final` steps with redacted arguments and durations
(`GET /agent/runs/{id}`). Step `summary` is a one-line decision summary, not raw chain-of-thought.
