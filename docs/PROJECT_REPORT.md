# Project Report: Supply-Chain MCP Server and Self-Correcting SQL Agent

## 1. Problem

Planners and buyers ask data questions all day: "which supplier is chronically late?", "what is on pending
orders that we can't cover?". Today an analyst writes the SQL. LLMs can write SQL, but three things make it
unsafe or wrong in practice:

1. **Safety**: giving a model a database connection means it could change or leak data, or run a query that
   never ends.
2. **Hidden conventions**: money in paise, status codes such as `CX`, NULL meaning "in transit", and business
   definitions ("net revenue excludes returns") that are not visible in column names.
3. **Dirty data**: the same carrier is spelled three ways. A query that is correct for the schema is wrong for
   the data.

The project addresses (1) with an MCP server that is read-only by construction, and (2) and (3) with an agent
that explores the data and checks its own answer before replying.

## 2. Why MCP

The Model Context Protocol separates **tools** from **agents**. The database is wrapped once, as a server, and
any MCP client can use it: this repository's agent, Claude Desktop, Gemini CLI or VS Code. Safety lives in the
server, so it holds whatever client connects. The agent does not hard-code its tools; it discovers them with
`list_tools` and converts their JSON schemas into Gemini function declarations.

## 3. Data

`scagent/data.py` generates a seeded SQLite database (10 tables, about 20,000 rows) shaped like an ERP extract:

| Table | Rows | Notes |
|---|---|---|
| suppliers | 12 | Contract lead time; some ratings NULL; hidden lateness bias per supplier |
| warehouses | 5 | Chennai, Bengaluru, Mumbai, Delhi, Kolkata |
| products | 92 | 6 categories; cost and price in paise; some discontinued |
| inventory | 382 | on_hand, reserved, reorder_point |
| purchase_orders / po_lines | 720 / 1,773 | Status codes OP, PR, RC, CX |
| shipments | 664 | Dirty carrier spellings; NULL delivered_date when in transit or lost |
| customers | 160 | Segments RETAIL, B2B, ECOM |
| sales_orders / lines | 4,200 / 12,707 | Diwali-season peak; discounts; returns and cancellations |

The DDL keeps comments that explain units and codes, and a **business glossary** defines net revenue, spend,
on-time delivery, actual lead time, available stock and receipt fill rate.

## 4. MCP server design

Tools: `list_tables`, `describe_table`, `sample_rows`, `distinct_values`, `run_sql`, `get_glossary`.
Resources: `schema://ddl`, `docs://glossary`. Transports: stdio for local clients and agents, and streamable
HTTP for Docker.

### Safety: defence in depth

| Layer | Stops | Why it is needed even with the others |
|---|---|---|
| sqlglot AST check | Non-SELECT statements, multiple statements, write nodes inside CTEs | Gives the model a clear message to act on |
| `mode=ro` connection | Any write at file level | Simple and absolute |
| SQLite authorizer | Every action except SELECT, READ, FUNCTION, RECURSIVE; also `load_extension` | Enforced by the engine itself; covers anything the parser misses (a test bypasses layer 1 to prove it) |
| Progress-handler timeout, row cap | Runaway recursive CTEs, cartesian joins, huge dumps | Availability and token cost |

Errors are returned as data, not exceptions: `{"ok": false, "error": "no such column: supplier_nam", "hint":
"Did you mean: supplier_id (in suppliers, purchase_orders) ..."}`. The hint uses fuzzy matching over the real
schema, so the model can repair itself in one step.

## 5. Agent design

LangGraph `StateGraph` with two nodes and a conditional edge:

1. **solve**: a Gemini function-calling loop over the MCP tools plus `submit_answer`. The schema and glossary
   are prefetched into the system prompt, so `list_tables` and `get_glossary` are not offered; this saves one
   turn per question. The prompt asks the model to check text values with `distinct_values`, test queries with
   `run_sql`, follow glossary definitions, and return exactly the requested columns. There are at most 10 turns,
   with a "turns left" warning in the last two.
2. **verify**: deterministic, with no LLM. The submitted SQL is re-run through MCP. It is rejected if it
   errors, returns zero rows (unless the model set `confirm_empty`), has a column that is NULL in every row, or
   returns more than 1000 rows.
3. **repair**: the problems are returned to the model as the result of its `submit_answer` call. This is the
   protocol-correct way to answer a function call, and it keeps the whole conversation context. At most 2
   repairs.

Design choices:
- A **deterministic verifier instead of an LLM critic**: it is cheap, predictable and cannot be
  sweet-talked. It checks objective failure signals only; semantic correctness is left to the model's own
  testing.
- **Fallbacks are never called verified.** In the first live test the model used all 8 turns exploring, and
  the fallback submitted its last exploration query, which then passed verification. The fix was to give it a
  `step_limit` status, add a "turns left" warning, offer fewer redundant tools, and allow parallel tool calls.
  The same question then succeeded in 7 calls.
- **A sync wrapper over async MCP.** The MCP SDK requires a session to be opened and closed in the same task,
  so one background thread owns the event loop and a long-lived task serves requests from a queue.

## 6. Evaluation

**Benchmark**: 30 questions (10 easy, 12 medium, 8 hard), each with hand-written gold SQL that was checked to
run and return rows, with no ties at top-N cut-offs. The hard questions involve dirty data, window functions,
CTEs, conditional aggregation and date arithmetic.

**Metric**: execution accuracy. The predicted and gold queries are both executed and their results compared.
Column order, extra columns, row order and text case are ignored. Numbers must match within a relative
tolerance of 1e-3 or an absolute 0.051, so rounding to one decimal passes but paise versus rupees fails.

**Conditions**:
- *One-shot*: the same schema and glossary, a single JSON call, no tools.
- *Agent*: the full graph over a real stdio MCP subprocess. Both its first submission and its final answer are
  scored.

### Results (gemini-3.5-flash)

| Questions | One-shot | Agent, first submission | Agent, final |
|---|---|---|---|
| Easy (10) | 100% | 100% | 100% |
| Medium (12) | 100% | 100% | 100% |
| Hard (8) | 75% | 100% | 100% |
| **All (30)** | **93%** | **100%** | **100%** |

| Cost and latency per question | One-shot | Agent |
|---|---|---|
| LLM calls | 1.0 | 5.7 |
| Input / output tokens | 1,338 / 855 | 18,648 / 1,782 |
| Model latency | 5.1 s | 14.8 s |
| Total cost, 30 questions | $0.13 | $0.62 |

Agent tool use over 30 questions: 139 `run_sql` (including 30 verifier re-runs), 39 `distinct_values` (used
on 26 of 30 questions) and 8 `sample_rows`.

### Analysis

1. **Where the agent wins: data the schema can't show.** One-shot failed H01 and H02, both carrier
   questions, by grouping on the raw `carrier` column (13 groups instead of 5). The agent checked
   `distinct_values` on 26 of 30 questions, found the spelling variants, and normalised with
   `UPPER(TRIM(carrier))`. This is the realistic failure mode of text-to-SQL in enterprises, and the main
   reason to give the model tools.
2. **Where the agent did not matter: everything else.** With a commented schema and a glossary in the prompt,
   a strong model writes correct SQL in one shot for all easy and medium questions. Status codes, paise and
   date arithmetic were all handled from the DDL comments alone. Good metadata does most of the work.
3. **The verifier and repair loop did not fire.** 30 of 30 first submissions passed all checks, and no tool
   call failed inside the loop. The self-correction machinery works (unit tests drive it through wrong code,
   empty result, feedback and fix), but this benchmark gives no evidence of its value with this model.
   Claiming otherwise would be overclaiming.
4. **Agency costs about 5x the money and 3x the latency.** At $0.02 per question that is fine for an analyst
   assistant. For high-volume use, a router could send simple questions to the one-shot path.
5. **The benchmark is near its ceiling.** With n = 30 and two differing questions, the 93% versus 100%
   difference is not statistically strong; it shows one failure mode, not a general accuracy gap.

## 7. Limitations

- Synthetic data and a self-written benchmark. The questions were written before any model was run and were
  not changed afterwards, but they reflect one author's view of "hard".
- One run per condition; LLM outputs vary between runs.
- Only one model was evaluated. Self-correction is expected to matter more for weaker or cheaper models.
- The verifier checks objective failures only; a query that runs but uses the wrong definition still passes.

## 8. Future work

- **Harder evaluation**: ambiguous questions, more dirty-data patterns (whitespace in codes, mixed date
  formats), and multi-step questions; plus a weaker model (for example flash-lite) to test whether
  exploration and repair let a cheap model match a strong one.
- **Semantic checks**: compare results against glossary-derived sanity checks (for example, revenue must not
  exceed gross sales).
- **Row-level security** in the MCP server (for example, restrict a user to their own warehouses) and
  OAuth for the HTTP transport.
- A **router** that picks one-shot or agent per question, based on cost.
