# Supply-Chain MCP Server + Self-Correcting SQL Agent

An **MCP server** that gives any AI client safe, read-only access to a supply-chain database (suppliers,
inventory, purchase orders, shipments, sales). A **LangGraph SQL agent** (Gemini) uses it to answer business
questions: it explores the real data, tests its queries, and repairs them when a verifier rejects the result.
A 30-question benchmark with hand-written gold SQL measures execution accuracy against a one-shot baseline.

```mermaid
flowchart LR
    U[Business question] --> A
    subgraph Agent [LangGraph agent]
      A[solve: Gemini tool loop] --> V[verify: deterministic checks]
      V -- problems as tool result --> A
    end
    A <-- MCP: describe_table / sample_rows / distinct_values / run_sql --> S
    V -- MCP: run_sql --> S
    subgraph Server [MCP server: stdio or HTTP]
      S[6 tools + 2 resources] --> G[sqlglot check -> read-only connection -> SQLite authorizer -> timeout / row cap]
    end
    G --> D[(SQLite supply-chain DB)]
    C[Claude Desktop / Gemini CLI / VS Code] -. same server .-> S
```

## Results

30 questions (10 easy, 12 medium, 8 hard), `gemini-3.5-flash`, agent connected over **stdio MCP**. A question
counts as correct only if the predicted query returns the same rows as the gold query
([scoring rules](src/scagent/scoring.py)).

| Questions | One-shot (schema in prompt, no tools) | Agent (MCP tools + verifier) |
|---|---|---|
| Easy | 10/10 | 10/10 |
| Medium | 12/12 | 12/12 |
| Hard | 6/8 (75%) | **8/8 (100%)** |
| **All** | 28/30 (93%) | **30/30 (100%)** |
| LLM calls / question | 1.0 | 5.7 |
| Tokens / question (in + out) | 1.3k + 0.9k | 18.6k + 1.8k |
| Model latency / question | 5.1 s | 14.8 s |
| Cost for all 30 questions | $0.13 | $0.62 |

What the numbers say:
- **The two questions one-shot got wrong are both about dirty data.** Carrier names are stored as
  `BlueDart`, `BLUEDART` and `Bluedart `. From the schema alone the model writes `GROUP BY carrier` and returns
  13 "carriers" instead of 5. The agent calls `distinct_values` first, sees the variants and groups by
  `UPPER(TRIM(carrier))`. Exploring the data before answering is what the agent adds.
- **The verify-and-repair loop was never triggered on this run.** Every first submission passed, and no tool
  call failed inside the loop. The repair path is covered by unit tests (wrong status code to 0 rows to
  feedback to fixed query) but this benchmark did not exercise it with a strong model.
- **The benchmark is close to its ceiling.** With 30 questions and one-shot already at 93%, the gap is two
  questions. A harder question set and a weaker model are the next experiments (see the project report).
- **Cost of agency:** 5.7x the calls, 14x the input tokens and about 3x the latency of one-shot.

Full output: [`results/summary.md`](results/summary.md), per-question traces in `results/runs/*.jsonl`,
failures in [`results/failures.md`](results/failures.md).

## The MCP server

| Tool | Purpose |
|---|---|
| `list_tables` | Tables, row counts, one-line descriptions |
| `describe_table(table)` | Columns, keys, foreign keys and the commented DDL (units, status codes) |
| `sample_rows(table, n)` | First rows, to see real formats |
| `distinct_values(table, column)` | Exact values with counts, for filters and spotting dirty data |
| `run_sql(sql, max_rows)` | One read-only query; errors come back with "did you mean" hints |
| `get_glossary()` | Business definitions: net revenue, on-time, lead time, paise to rupees |

Resources: `schema://ddl`, `docs://glossary`.

**Read-only by construction**, with four independent layers:
1. `sqlglot` parses the query: exactly one statement, a SELECT or WITH query, no write or DDL nodes.
2. The SQLite connection is opened with `mode=ro`.
3. A SQLite **authorizer** allows only SELECT, READ, FUNCTION and RECURSIVE actions, so the engine itself
   refuses INSERT, PRAGMA and ATTACH even if layer 1 were bypassed.
4. A progress-handler **timeout** (5 s) and a **row cap** (1000).

Every query can be logged to a JSONL audit file (`SCAGENT_AUDIT_LOG`).

### Use it from any MCP client

```json
{ "mcpServers": { "supplychain-db": { "command": "python", "args": ["-m", "scagent.server"] } } }
```

The same server runs over HTTP: `python -m scagent.server --http --port 8765`, or `docker build -t scagent . && docker run -p 8765:8765 scagent`.

## The agent

- **prepare**: the schema and glossary are read once from the MCP server and put in the system prompt.
  This costs no LLM call.
- **solve**: Gemini function calling. The tools are **discovered from the MCP server** (`list_tools`), not
  hard-coded, plus a local `submit_answer` tool. The model checks values, tests its SQL, and submits. Near the
  step limit, tool results carry a "turns left" warning.
- **verify** (deterministic): the submitted SQL is re-run through MCP and must execute, return rows (unless
  the model confirms an empty answer), have no all-NULL column, and not be an unaggregated dump. Problems go
  back to the model as the result of its `submit_answer` call, up to 2 repairs.
- A step-limit fallback is reported as `step_limit`, never as verified. This was a bug caught in the first
  live test, where an exploration query had been passed off as the answer.

## Setup

```bash
git clone https://github.com/sankerdevp99/supplychain-mcp-sql-agent
cd supplychain-mcp-sql-agent
pip install -e ".[dev]"
python -m scagent.data          # build data/supplychain.db (seeded, deterministic)
pytest -q                       # 22 tests, no API key needed
```

Set a Gemini key (https://aistudio.google.com, Get API key), then:

```bash
python -m scagent.ask "Which carrier has the worst on-time delivery rate?"
python -m scagent.evaluate      # full benchmark; results/runs/*.jsonl makes it resumable
```

## Repository layout

| File | What it does |
|---|---|
| `src/scagent/data.py` | Seeded generator: 10 tables, about 20k rows, paise money, status codes, dirty carrier names |
| `src/scagent/db.py` | Read-only engine: checks, authorizer, timeout, hints, metadata |
| `src/scagent/server.py` | MCP server (`MCPServer`, stdio or streamable HTTP) |
| `src/scagent/mcp_client.py` | Sync wrapper over the async MCP client (background event loop) |
| `src/scagent/agent.py` | LangGraph `solve -> verify -> (repair)` graph |
| `src/scagent/baseline.py` | One-shot baseline |
| `src/scagent/scoring.py` | Execution-accuracy comparison |
| `src/scagent/evaluate.py` | Benchmark runner and summary |
| `benchmark/questions.json` | 30 questions with gold SQL |
| `docs/PROJECT_REPORT.md` | Full design and evaluation report |
| `docs/INTERVIEW_GUIDE.md` | How to explain and defend the project |

MIT licence.
