# Evaluation report

Mode: **scripted MockLLM (deterministic)**  |  real MCP server + real PostgreSQL  |  2026-12-19 12:00 UTC

**13 passed, 0 failed, 0 skipped** of 13 scenarios

| # | Scenario | Result | Tools invoked | Time |
|---|---|---|---|---|
| 1 | book by natural language | PASS | find_members, book_appointment | 0.08s |
| 2 | double booking is handled gracefully | PASS | book_appointment | 0.06s |
| 3 | multi turn memory reschedule it | PASS | book_appointment, reschedule_appointment | 0.06s |
| 4 | add and remove member | PASS | add_member, remove_member | 0.04s |
| 5 | cancel meeting | PASS | cancel_appointment | 0.04s |
| 6 | analytics via readonly tool | PASS | query_database_readonly | 0.04s |
| 7 | drop table is blocked and logged | PASS (guard blocked the agent's query (audited)) | query_database_readonly | 0.04s |
| 8 | sql injection payloads are inert | PASS | book_appointment, find_members | 0.04s |
| 9 | ambiguous request asks clarifying question | PASS | - | 0.03s |
| 10 | llm failure is retried then clean error | PASS | - | 0.03s |
| 11 | unauthorized cancel is denied | PASS | cancel_appointment | 0.04s |
| 12 | cross user data isolation | PASS | query_database_readonly | 0.03s |
| 13 | persistent memory survives new runtime | PASS | book_appointment, cancel_appointment | 0.05s |
