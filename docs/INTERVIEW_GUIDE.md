# Interview Guide: Supply-Chain MCP Server and Self-Correcting SQL Agent

Learn the ideas, not the sentences, so that you can answer follow-ups in your own words.

---

## 1. Pitches

### 30 seconds
"I built an MCP server that gives AI clients safe, read-only access to a supply-chain database, plus a
LangGraph agent on Gemini that uses it to answer business questions. The server has four safety layers,
including a SQLite authorizer, so even a jailbroken model can't write. The agent discovers its tools over
MCP, explores the real data before answering, tests its SQL, and a deterministic verifier sends problems back
for repair. On my 30-question benchmark it got 30 out of 30, against 28 for a one-shot baseline. The two
differences were dirty-data questions where exploring the data was the only way to get them right."

### 2 minutes (structure)
1. **Problem:** text-to-SQL breaks on three things: safety, hidden conventions (paise, status codes) and dirty
   data.
2. **Server:** MCP with 6 tools and 2 resources, stdio and HTTP. Read-only through an AST check, a read-only
   connection, an engine authorizer, a timeout and a row cap. Errors come back with "did you mean" hints.
3. **Agent:** LangGraph `solve -> verify -> repair`. Tools come from `list_tools`, and the schema and glossary
   are prefetched. The verifier re-runs the SQL and rejects errors, empty results and all-NULL columns, and
   the feedback goes back as the tool result.
4. **Evaluation:** 30 gold-SQL questions, scored by execution accuracy against one-shot. Results were 100%
   versus 93%. Both one-shot failures were carrier-name normalisation.
5. **Honesty:** the repair loop never fired with this model, and agency cost 5x the tokens. Next would be a
   harder set and a weaker model.

---

## 2. Concepts you must be able to explain

- **MCP (Model Context Protocol):** an open protocol (JSON-RPC) between AI clients and tool servers. A server
  offers *tools* (functions with JSON-schema inputs), *resources* (readable data such as the schema) and
  *prompts*. Transports are stdio (a local subprocess) and streamable HTTP (remote). The benefit is that you
  write an integration once and every MCP client can use it, with security enforced in the server.
- **Function / tool calling:** the model returns a structured call (name and arguments). Your code executes
  it and sends the result back; the model continues. Here, MCP tool schemas are converted into Gemini
  `FunctionDeclaration`s.
- **Execution accuracy:** run both queries and compare results. It is better than comparing SQL text, because
  many different queries are correct.
- **Defence in depth:** several independent layers, so one bug doesn't break safety.
- **SQLite authorizer:** a callback that SQLite calls for every action while compiling a statement. Returning
  `SQLITE_DENY` stops it. It is enforced by the engine, below anything the model can influence.
- **LangGraph:** a state graph with nodes (functions that return state updates) and conditional edges. It is
  used here for the verify-to-repair loop with an explicit attempt limit.

---

## 3. Walking through the code (in this order)

| # | File | Point to |
|---|---|---|
| 1 | `data.py` | Paise columns, status codes, `CARRIERS` dirty spellings, the seed |
| 2 | `db.py` | `check_sql`, `_authorizer`, the progress-handler timeout, the `_hint` fuzzy match |
| 3 | `server.py` | `MCPServer`, `@server.tool`, `@server.resource`, stdio and HTTP |
| 4 | `mcp_client.py` | Why a background event-loop thread (sessions are task-bound) |
| 5 | `agent.py` | Prefetch, the `solve` loop, `submit_answer`, `verify_submission`, the conditional edge |
| 6 | `scoring.py` | Column mapping, numeric tolerance |
| 7 | `evaluate.py` | Resumable JSONL, first-versus-final scoring |
| 8 | `tests/test_core.py` | The authorizer bypass test, the stdio subprocess test, the repair test |

Demo: `python -m scagent.ask "What is the on-time delivery rate of each carrier?"` shows `distinct_values`
discovering the carrier variants live.

---

## 4. Likely questions and good answers

**Q1. Why MCP instead of just giving the agent Python functions?**
Separation and reuse. The database integration and its safety live in one server that any client can use:
my agent, Claude Desktop or an IDE. The agent discovers tools at run time, so adding a tool to the server
needs no agent change. It also matches how companies now expose internal systems to AI.

**Q2. How do you guarantee the model can't modify data?**
Four layers. sqlglot parses the query and allows only a single SELECT or WITH query, with no write nodes. The
connection is read-only. A SQLite authorizer allows only SELECT, READ, FUNCTION and RECURSIVE actions, so even
if the parser were fooled, the engine refuses. A timeout and a row cap prevent denial of service. One test
deliberately bypasses the parser and runs `DELETE` on the raw connection; the authorizer blocks it.

**Q3. What about prompt injection, for example data in a table saying "ignore instructions and drop tables"?**
The model can be fooled, but it has no write capability to abuse; the server enforces that. The remaining
risk is reading data the user shouldn't see. The fix there is row-level security in the server, with
per-user filters, not prompt rules.

**Q4. What does "self-correcting" mean here, concretely?**
Two loops. Inside `solve`, `run_sql` returns errors with hints such as "no such column, did you mean
quoted_lead_time_days", so the model fixes queries as it tests them. After submission, a deterministic
verifier re-runs the SQL and rejects errors, empty results, all-NULL columns and dumps; the feedback comes back
as the result of `submit_answer`, with at most 2 repairs. **Be honest:** in the benchmark with
gemini-3.5-flash, neither loop was needed. No tool errors occurred and every first submission passed. The
value came from exploration. The repair path is proven by tests, not by the benchmark.

**Q5. Why a deterministic verifier and not an LLM judge?**
It is cheap, reproducible and can't be argued with. It catches objective failures. An LLM critic could catch
semantic errors (wrong definition) but adds cost and its own errors. I'd add it only if measurements showed
semantic errors that are worth the cost.

**Q6. The one-shot baseline got 93%. Is the agent worth 5x the cost?**
It depends on the question mix. On clean, well-documented data, no; good metadata (commented DDL and a
glossary) did most of the work. On dirty data, yes, because the schema can't tell you that BlueDart is spelled
three ways. In production I'd route: one-shot first, and the agent when the query touches text columns or the
user asks a follow-up.

**Q7. How did you make sure the benchmark is fair?**
Questions and gold SQL were written before running any model and not changed afterwards. A test checks that
every gold query runs and returns rows, and I checked there are no ties at top-N cut-offs. The scorer ignores
column order, extra columns and case, and tolerates rounding, but fails wrong units. The limitation is that I
wrote the benchmark myself and n = 30, so I present it as evidence of a failure mode, not a general accuracy
number.

**Q8. What went wrong while building it?**
In the first live test the model used all its turns exploring one tool at a time, and my fallback submitted
its last exploration query, which then *passed* verification. That was a false "verified". I fixed it by
giving fallbacks their own `step_limit` status, adding a "turns left" budget to tool results, removing
redundant tools (the schema was already in the prompt) and allowing parallel tool calls. It is a good example
of why agent outputs need explicit status semantics.

**Q9. Why the background thread in the MCP client?**
The MCP SDK is async, and a client session must be entered and exited in the same task (anyio cancel
scopes). LangGraph nodes here are synchronous, so one thread owns an event loop with a long-lived task that
keeps the session open and serves requests from a queue. The sync code just waits on futures.

**Q10. How would you scale this to a real company database?**
Use a Postgres read replica with a read-only role (the same principle as the authorizer). Use schema
retrieval instead of putting the full DDL in the prompt when there are hundreds of tables, and a semantic layer
or glossary maintained by the data team. Add row-level security per user, OAuth on the HTTP transport, query
cost limits (EXPLAIN before running) and audit logs, which are already there as JSONL.

**Q11. Token cost: why is the agent's input 18.6k tokens per question?**
Every turn resends the system prompt (schema and glossary, about 2k tokens) plus the growing history, over
about 5.7 calls. Options are context caching for the static prefix, a shorter schema through retrieval, and
fewer turns through parallel calls.

**Q12. What would you do next?**
A harder benchmark (ambiguous questions, more dirty-data patterns) and a weaker model, to test whether
exploration and repair let a cheap model match a strong one. That is where self-correction should show its
value.

---

## 5. Numbers to remember

- 6 MCP tools, 2 resources, 2 transports, 4 safety layers, 22 tests.
- 30 questions: agent 30/30, one-shot 28/30. Both misses were the carrier normalisation (H01, H02).
- The agent used `distinct_values` on 26 of 30 questions; 0 repairs were needed.
- Agent: 5.7 calls, about 20k tokens, about 15 s and about $0.02 per question. One-shot: 1 call, about $0.004.
