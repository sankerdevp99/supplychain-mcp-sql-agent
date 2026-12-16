# Benchmark results

30 questions (10 easy, 12 medium, 8 hard) over the supply-chain database. Execution accuracy: the predicted query must return the same rows as the hand-written gold query.

| Questions | One-shot (no tools) | Agent, first submission | Agent, after verify+repair |
|---|---|---|---|
| Easy | 10/10 (100%) | 10/10 (100%) | 10/10 (100%) |
| Medium | 12/12 (100%) | 12/12 (100%) | 12/12 (100%) |
| Hard | 6/8 (75%) | 8/8 (100%) | 8/8 (100%) |
| **All** | 28/30 (93%) | 30/30 (100%) | 30/30 (100%) |

- **one_shot** (gemini-3.5-flash): 1.0 LLM calls/question, 1,338 input + 855 output tokens/question, 5.1s model latency/question, about $0.13 for 30 questions
- **agent** (gemini-3.5-flash): 5.7 LLM calls/question, 18,648 input + 1,782 output tokens/question, 14.8s model latency/question, about $0.62 for 30 questions
- **agent verification**: 0 questions failed a check and were resubmitted; 0 went from wrong to right, 0 from right to wrong; 30/30 passed all checks; step cap hit 0 times
- **agent tool calls (total, including verifier re-runs)**: run_sql 139, distinct_values 39, sample_rows 8
