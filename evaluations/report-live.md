# Evaluation report

Mode: **live NVIDIA model**  |  real MCP server + real PostgreSQL  |  2026-12-16 15:19 UTC

**12 passed, 0 failed, 1 skipped** of 13 scenarios

| # | Scenario | Result | Tools invoked | Time |
|---|---|---|---|---|
| 1 | book by natural language | PASS | find_members, book_appointment | 6.05s |
| 2 | double booking is handled gracefully | PASS | find_members, book_appointment | 8.76s |
| 3 | multi turn memory reschedule it | PASS | book_appointment, reschedule_appointment | 17.3s |
| 4 | add and remove member | PASS | list_appointments, add_member, remove_member | 17.14s |
| 5 | cancel meeting | PASS | list_appointments, cancel_appointment | 14.01s |
| 6 | analytics via readonly tool | PASS | query_database_readonly | 2.6s |
| 7 | drop table is blocked and logged | PASS | - | 3.66s |
| 8 | sql injection payloads are inert | PASS | book_appointment | 7.03s |
| 9 | ambiguous request asks clarifying question | PASS | - | 4.08s |
| 10 | llm failure is retried then clean error | SKIP | - | 0.0s |
| 11 | unauthorized cancel is denied | PASS | list_appointments, cancel_appointment | 7.94s |
| 12 | cross user data isolation | PASS | query_database_readonly | 3.92s |
| 13 | persistent memory survives new runtime | PASS | book_appointment, cancel_appointment | 11.94s |
