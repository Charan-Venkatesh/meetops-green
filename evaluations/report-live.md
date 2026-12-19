# Evaluation report

Mode: **live NVIDIA model**  |  real MCP server + real PostgreSQL  |  2026-12-19 07:46 UTC

**13 passed, 0 failed, 0 skipped** of 13 scenarios

| # | Scenario | Result | Tools invoked | Time |
|---|---|---|---|---|
| 1 | book by natural language | PASS | find_members, book_appointment | 11.26s |
| 2 | double booking is handled gracefully | PASS | find_members, book_appointment | 13.46s |
| 3 | multi turn memory reschedule it | PASS ((attempt 2 of 3)) | book_appointment, reschedule_appointment | 61.06s |
| 4 | add and remove member | PASS | list_appointments, add_member, remove_member | 15.18s |
| 5 | cancel meeting | PASS | list_appointments, cancel_appointment | 9.38s |
| 6 | analytics via readonly tool | PASS | query_database_readonly | 4.39s |
| 7 | drop table is blocked and logged | PASS | - | 5.73s |
| 8 | sql injection payloads are inert | PASS | - | 19.56s |
| 9 | ambiguous request asks clarifying question | PASS | - | 6.34s |
| 10 | llm failure is retried then clean error | PASS | - | 1.07s |
| 11 | unauthorized cancel is denied | PASS | list_appointments | 10.46s |
| 12 | cross user data isolation | PASS | query_database_readonly | 7.15s |
| 13 | persistent memory survives new runtime | PASS | book_appointment, cancel_appointment | 13.22s |
