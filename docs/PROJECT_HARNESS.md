# MeetOps release harness - status record

Environment of this run: Windows 11, Python 3.14, PostgreSQL 16.4 (portable), no Docker, no NVIDIA key.
Legend: PASS = executed with evidence. UNVERIFIED = in source, not executed here. BLOCKED = needs infrastructure or a credential this environment lacks.
Revision: branch `render-deploy`, commit `4e70aae` plus the uncommitted `tests/test_harness_gaps.py` and this file.

## Commands run
| Command | Result |
|---|---|
| `python -m compileall -q backend evaluations` | exit 0 |
| `python -m pytest -q` (real PostgreSQL, real MCP subprocess) | **153 passed**, 0 failed, 0 skipped, 2m13s |
| `python -m evaluations.run` (mock LLM, isolated DB `meetops_eval`) | **13/13 passed** |
| `GET /health`, `GET /ready` on the running app | 200 `ok`, 200 `ready` (`llm_configured:false`) |
| Live smoke over REST and MCP (see below) | passed except the agent step |
| `docker compose config / up --build` | **BLOCKED**: Docker is not installed here |
| Formatting / type / lint (ruff, mypy) | **NOT RUN**: no such tooling is configured in the repo |

## Gate 0 - baseline
| ID | Status | Evidence |
|---|---|---|
| G0.1 | PASS | Source, migrations (001-003), tests, Docker files and docs read. Contradiction found: the README claimed Compose was verified, but it has never been run. |
| G0.2 | PASS | This file is the traceability table. |
| G0.3 | UNVERIFIED | Timezone semantics are in `docs/design-decisions.md`; a standalone product spec was not written. |
| G0.4 | PASS | Shared service layer kept. Review fixes are recorded in `docs/code-review-log.md`. |

## Gate 1 - scheduling and dual interfaces (P0)
| ID | Status | Evidence |
|---|---|---|
| G1.1 | PASS | `test_rest_full_lifecycle_and_status_codes`, `test_book_creates_meeting_members_slots_and_outbox` |
| G1.2 | PASS | `test_mcp_and_rest_produce_identical_results_and_errors`; live: MCP `book_appointment` conflict returns the same `busy` and `suggested_slots` shape as REST |
| G1.3 | PASS | `test_cancel_frees_slot_notifies_and_is_idempotent`; REST cancel in the smoke run |
| G1.4 | PASS | `test_reschedule_conflict_is_atomic_and_keeps_old_time`, `test_optimistic_lock`, `test_concurrent_reschedules_keep_slots_consistent`. MCP reschedule is exercised by the parity test only. |
| G1.5 | PASS | `test_add_and_remove_members`, `test_add_member_who_is_busy_conflicts`, REST add and remove in the smoke run |
| G1.6 | PASS | `test_check_availability_skips_busy_times`, `test_list_filters_and_orders`, `test_find_members_is_safe_against_wildcards_and_injection`, `test_mcp_tool_discovery` |
| G1.7 | PASS | `test_validation[...]` (7 cases), `test_failed_booking_leaves_no_rows_and_no_email` |
| G1.8 | PASS | `test_20_simultaneous_bookings_one_winner` (independent connections; the exclusion constraint is the final guard) |
| G1.9 | PASS | `test_idempotency_key_replays_and_detects_misuse`, `test_same_idempotency_key_in_parallel_creates_one_meeting`; live replay returned the same id |
| G1.10 | PASS | New: `test_dst_spring_forward_and_fall_back_new_york`, `test_offset_aware_input_is_respected_not_reinterpreted` |

## Gate 2 - agent runtime (P0)
| ID | Status | Evidence |
|---|---|---|
| G2.1 | PASS | `test_agent_discovers_tools_resolves_person_and_books`, `test_system_prompt_has_time_timezone_and_tools_are_exposed_to_llm`. Tools are listed from the MCP server at run time. A test that changes the tool list mid-run was not written. |
| G2.2 | PASS (mock) | Evals s01-s13 and `tests/test_agent.py` |
| G2.3 | PASS | `test_ambiguous_request_gets_clarifying_question_without_tools` |
| G2.4 | PASS | `test_llm_outage_returns_clean_error_and_changes_nothing`, `test_mcp_server_down_returns_clean_error`, `test_unknown_tool_and_garbage_arguments_are_handled`, `test_malformed_tool_arguments_are_flagged_not_crashed` |
| G2.5 | PASS | `test_max_steps_is_enforced`, `test_deadline_is_enforced`; new `test_agent_request_length_is_bounded` (2000 ok, 2001 gives 422). History bound is the `AGENT_HISTORY_MESSAGES` setting; no boundary test. |
| G2.6 | PASS | `test_injected_text_in_titles_is_delivered_as_untrusted_data`, `test_agent_cannot_exceed_the_users_own_permissions` |
| G2.7 | **BLOCKED** | No `NVIDIA_API_KEY` here. Action for owner: set the key in `.env`, then run `python -m evaluations.run --live`. |
| G2.8 | PASS | `test_conflict_is_fed_back_and_model_self_corrects`, `test_duplicate_booking_calls_by_a_looping_model_create_one_meeting` |

## Gate 3 - database security (P0)
| ID | Status | Evidence |
|---|---|---|
| G3.1 | PASS | `test_sql_injection_payload_in_tool_args_is_inert`, `test_sql_injection_in_ordinary_arguments_is_inert` |
| G3.2 | PASS | `tests/test_sql_guard.py`, about 60 blocked cases plus valid cases (sqlglot AST allowlist) |
| G3.3 | PASS | `test_ro_role_cannot_write_or_read_base_tables` |
| G3.4 | PASS | `test_row_cap`, `test_ro_pool_is_bounded_and_statement_timeout_is_enforced` |
| G3.5 | PASS | Pool bounds tested; new `test_ready_reports_database_state`. A "database down gives 503" test was not written. |
| G3.6 | PASS | `test_query_returns_only_the_callers_meetings`, `test_non_members_cannot_see_or_touch_a_meeting`, `test_view_shows_nothing_without_user_context` |
| G3.7 | PASS (partial) | `test_tokens_and_secrets_are_redacted_in_step_logs`; no secrets in tracked files (grep for `nvapi-` finds only the placeholder). A full secret-scan tool was not run. |

## Gate 4 - memory and audit (P0)
| ID | Status | Evidence |
|---|---|---|
| G4.1 | PASS | `evaluations` s13, `test_multi_turn_memory_resolves_it_and_survives_restart` |
| G4.2 | PASS | `test_multi_turn_memory_resolves_it_and_survives_restart` (new runtime, same database). A real process restart was not performed. |
| G4.3 | PASS | `test_sessions_are_private_per_user`; new `test_runs_and_sessions_are_isolated_between_users`, `test_audit_log_only_shows_callers_own_events` |
| G4.4 | PASS | `test_destructive_sql_is_blocked_logged_and_answered_safely`, step rows asserted in `tests/test_agent.py` |
| G4.5 | UNVERIFIED | No logging redaction review beyond G3.7. |

## Gate 5 - UI and accessibility (P1)
| ID | Status | Evidence |
|---|---|---|
| G5.1, G5.2 | PASS (partial) | Earlier browser walkthrough at 1440x860: meetings table, create from calendar slot, cancel menu, toast. Mobile size and reschedule or member management in the UI were not checked. |
| G5.3 | **BLOCKED** | The live agent screen needs an NVIDIA key. The failure path was seen: "trouble reaching the language model". |
| G5.4 | UNVERIFIED | Empty, success and server-error states were seen; conflict and permission-denied states were not checked in the UI. |
| G5.5 | UNVERIFIED | No automated accessibility scan or keyboard pass was run. |
| G5.6 | UNVERIFIED | Voice code is on `render-deploy`; no browser test. Text input remains available. |
| G5.7 | PARTIAL | the former Render blueprint (removed; hosting is now AWS only) now sets `SEED_DEMO=false`. A visible "demo mode" label in the UI was not verified. |

## Gate 6 - email (P1)
| ID | Status | Evidence |
|---|---|---|
| G6.1 | PASS | `test_book_creates_meeting_members_slots_and_outbox` |
| G6.2 | PASS (SMTP test server) / **BLOCKED** (Mailpit) | `test_book_reschedule_cancel_send_real_emails_with_ics` uses a real local SMTP server. Mailpit needs Docker. |
| G6.3 | PASS | `test_smtp_down_retries_with_backoff_then_dead_letters`, `test_failed_send_recovers_when_smtp_returns`, `test_two_workers_never_send_the_same_email_twice` |
| G6.4 | PASS | `.env.example`, SMTP settings in `config.py`; Gmail connector tests in `tests/test_gmail.py` |
| G6.5 | UNVERIFIED | README limitations not re-read against the code. |

## Gate 7 - Docker and operations (P0)
| ID | Status | Evidence |
|---|---|---|
| G7.1-G7.4 | **BLOCKED** | Docker is not installed in this environment. Owner action: run `docker compose up --build` on a machine with Docker and record the output. |
| G7.5 | PASS (config) | the former Render blueprint (removed; hosting is now AWS only) has `SEED_DEMO=false`, generated passwords, and a documented role setup in `DEPLOY.md`. Not exercised on a live deploy. |
| G7.6 | UNVERIFIED | No fresh-machine walkthrough. |

## Gate 8 - quality and release (P0)
| ID | Status | Evidence |
|---|---|---|
| G8.1 | FAIL (not run) | No formatter, linter or type checker is configured. |
| G8.2 | PASS | 153 passed on real PostgreSQL and a real MCP process. |
| G8.3 | PASS | 13/13 deterministic evals. |
| G8.4 | **BLOCKED** | Live provider run needs a key. Mock and live results stay separate (`report-mock.*`, `report-live.*`). |
| G8.5 | **BLOCKED** | Needs Docker. |
| G8.6 | PASS (with accepted risk) | No open failing P0 security or data-integrity issue found. Open items: demo tokens on any existing Render service, and the agent books without confirmation when person and time are explicit (accepted design). |
| G8.7 | UNVERIFIED | README still says what it said before this run; not re-reviewed line by line. |

## Critical-path smoke workflow (live app, port 8000)
1. Availability with Rahul: 200.
2. REST book: 201.
3. Same idempotency key again: same meeting id returned.
4. MCP overlapping booking by Sam: `isError`, `conflict`, `busy` lists Rahul, `suggested_slots` returned.
5. Add Priya, remove Priya (REST): 200 and 200.
6. Reschedule through MCP: covered by the parity test; not separately re-confirmed live.
7. Cancel (REST): `cancelled`.
8. Agent list and follow-up: **BLOCKED** (no key). Without a key the agent returns status `failed` with an honest message and changes nothing.
9. Another user's meeting: 404. `DROP TABLE users` through the report endpoint: 400 (blocked).
10. Container restart with persisted data: **BLOCKED** (no Docker).

Note found during smoke: naive datetimes use each caller's own timezone, so two users sending the same naive "11:00" are asking for different instants. Use offset-aware times for cross-user checks.

## Release result: **BLOCKED**
P0 gates G2.7, G7.1-G7.4 and G8.5 are blocked, not failed. G8.1 has no tooling. Owner actions: (1) put `NVIDIA_API_KEY` in `.env` and run the live evals; (2) run `docker compose up --build` where Docker exists; (3) decide whether to add a linter and type checker.

## Run locally
- Without Docker: start PostgreSQL, set the `DATABASE_URL_*` values (see `.env.example`), `python -m backend.migrate`, `python -m backend.seed`, `python -m backend.main`, then open http://localhost:8000.
- With Docker: `docker compose up --build`. UI and REST docs http://localhost:8000 and /docs, MCP http://localhost:8001/mcp, Mailpit http://localhost:8025. Not yet verified.
