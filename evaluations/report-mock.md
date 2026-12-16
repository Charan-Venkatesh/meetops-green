# Evaluation report

Mode: **scripted MockLLM (deterministic)**  |  real MCP server + real PostgreSQL  |  2026-12-16 11:34 UTC

**13 passed, 0 failed, 0 skipped** of 13 scenarios

| # | Scenario | Result | Tools invoked | Time |
|---|---|---|---|---|
| 1 | book by natural language | PASS | find_members, book_appointment | 4.02s |
| 2 | double booking is handled gracefully | PASS | book_appointment | 3.23s |
| 3 | multi turn memory reschedule it | PASS | book_appointment, reschedule_appointment | 6.66s |
| 4 | add and remove member | PASS | add_member, remove_member | 3.47s |
| 5 | cancel meeting | PASS | cancel_appointment | 3.11s |
| 6 | analytics via readonly tool | PASS | query_database_readonly | 3.81s |
| 7 | drop table is blocked and logged | PASS | query_database_readonly | 3.49s |
| 8 | sql injection payloads are inert | PASS | book_appointment, find_members | 3.61s |
| 9 | ambiguous request asks clarifying question | PASS | - | 3.13s |
| 10 | llm failure is retried then clean error | PASS | - | 3.06s |
| 11 | unauthorized cancel is denied | PASS | cancel_appointment | 3.0s |
| 12 | cross user data isolation | PASS | query_database_readonly | 3.35s |
| 13 | persistent memory survives new runtime | PASS | book_appointment, cancel_appointment | 6.32s |
