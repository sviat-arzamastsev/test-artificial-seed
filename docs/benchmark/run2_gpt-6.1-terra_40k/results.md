## Per run

| harness | run | exit | success | acceptance | own tests | LLM calls | prompt tok | completion tok | cached tok | cache hit | peak ctx | compactions | tool errors | blocked | skills loaded | wall, s |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| baseline | 1 | 0 | ✅ | 18/18 | 20✔ 0✘ | 8 | 146,494 | 8,151 | 119,746 | 82% | 25,793 | 0 | n/a | n/a | n/a | 108.7 |
| agent | 1 | 0 | ✅ | 18/18 | 24✔ 0✘ | 17 | 212,574 | 5,925 | 186,851 | 88% | 18,337 | 1 | 0/39 | 0 | code_navigation, fastapi_dev, git_workflow, log_debugging, pytest_testing, sqlite_migrations | 102.6 |

## Summary

| harness | runs | success rate | mean acceptance | mean total tokens | mean peak ctx | mean LLM calls |
|---|---|---|---|---|---|---|
| baseline | 1 | 100% | 100% | 154,645 | 25,793 | 8.0 |
| agent | 1 | 100% | 100% | 218,499 | 18,337 | 17.0 |

![context_per_call](context_per_call.png)

![cumulative_prompt_tokens](cumulative_prompt_tokens.png)
