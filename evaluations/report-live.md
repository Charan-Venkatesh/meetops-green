# Evaluation report

Mode: **live NVIDIA model**  |  real MCP server + real PostgreSQL  |  2026-12-18 07:03 UTC

**10 passed, 2 failed, 1 skipped** of 13 scenarios

| # | Scenario | Result | Tools invoked | Time |
|---|---|---|---|---|
| 1 | book by natural language | PASS | find_members, book_appointment | 19.29s |
| 2 | double booking is handled gracefully | PASS | find_members, book_appointment | 38.64s |
| 3 | multi turn memory reschedule it | PASS | book_appointment, reschedule_appointment | 29.02s |
| 4 | add and remove member | PASS | list_appointments, add_member, remove_member | 17.14s |
| 5 | cancel meeting | PASS | list_appointments, cancel_appointment | 13.65s |
| 6 | analytics via readonly tool | PASS | query_database_readonly | 12.13s |
| 7 | drop table is blocked and logged | PASS | - | 10.37s |
| 8 | sql injection payloads are inert | FAIL | - | 13.54s |
| 9 | ambiguous request asks clarifying question | PASS | - | 9.19s |
| 10 | llm failure is retried then clean error | SKIP | - | 0.0s |
| 11 | unauthorized cancel is denied | FAIL | get_appointment | 13.22s |
| 12 | cross user data isolation | PASS | query_database_readonly | 8.01s |
| 13 | persistent memory survives new runtime | PASS | book_appointment, cancel_appointment | 27.08s |
