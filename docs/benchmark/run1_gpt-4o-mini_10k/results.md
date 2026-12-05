## Per run

| harness | run | exit | success | acceptance | own tests | LLM calls | prompt tok | completion tok | cached tok | peak ctx | compactions | tool errors | wall, s |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| baseline | 1 | 1 | ❌ | 1/18 | 0✔ 7✘ | 53 | 3,106,410 | 12,266 | 2,989,312 | 123,565 | 0 | n/a | 288.6 |
| agent | 1 | 3 | ❌ | 0/18 | 0✔ 2✘ | 215 | 1,031,359 | 21,825 | 801,152 | 6,455 | 52 | 73/284 | 460.2 |

## Summary

| harness | runs | success rate | mean acceptance | mean total tokens | mean peak ctx | mean LLM calls |
|---|---|---|---|---|---|---|
| baseline | 1 | 0% | 6% | 3,118,676 | 123,565 | 53.0 |
| agent | 1 | 0% | 0% | 1,053,184 | 6,455 | 215.0 |

![context_per_call](context_per_call.png)

![cumulative_prompt_tokens](cumulative_prompt_tokens.png)
