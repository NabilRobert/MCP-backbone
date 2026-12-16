# Guide: how MCP-backbone works

A plain-English walk through the code. Read the flow first, look words up
in the glossary, and use the last section when you want to change
something. For the design reasons, see [architecture.md](architecture.md)
and the [decisions](planning/phase-5-architecture-decisions.md).

## What it is

An MCP server that lets an AI model look at a Postgres database and run
read-only SQL on it. Every query is checked, cost-estimated, run in a
read-only transaction and written to an audit log. People sign up on a
small web console, get an API key, and watch their audit log there. One
FastAPI process serves both the MCP endpoint (`/mcp/`) and the console
(`/console/`).

## What it looks like

| 1 · Ask a question | 2 · Try to change data |
|---|---|
| ![Claude explores the schema, then answers with one read-only query](../app/console/static/demo/step1.gif) | ![The server refuses a DELETE: only SELECT statements are allowed](../app/console/static/demo/step2.gif) |

Every query, including the refused one, then shows up in the console's
[audit trail](../app/console/static/demo/step3.png).

## The flow: one `run_query` call

An AI client (Claude Code with the plugin) asks: "run
`SELECT title FROM film`". Here is that request, start to finish.

```mermaid
sequenceDiagram
    participant C as AI client
    participant S as server.py run_query
    participant A as auth/service.py
    participant Q as query/service.py
    participant B as Bookkeeping DB
    participant T as Target DB
    C->>S: tools/call run_query (Bearer key)
    S->>A: authenticate(key, "run_query")
    A->>B: find active key by hash
    A-->>S: Workspace
    S->>Q: run_query(workspace, sql)
    Q->>B: rate-limit counter +1
    Q->>Q: validate SQL (sqlglot)
    Q->>T: look-alike check, then EXPLAIN (cost check)
    Q->>T: look-alike check, then run query (READ ONLY, timeout)
    Q->>B: write audit row
    Q-->>C: {status, rows, error}
```

1. **The request arrives.** `app/main.py: mcp_app` is the MCP SDK's HTTP
   app, mounted at `/mcp`. It checks the `Host` and `Origin` headers
   against the list `app/main.py: transport_security_for` builds, then
   hands the call to the tool. If tracing is on, the SDK opens a span for
   the call, and each step below adds a child span
   (`app/tracing.py: stage`).
2. **The tool function runs.** `app/mcp/server.py: run_query` opens a
   session on the bookkeeping database (`app/db.py: SessionLocal`). It's
   wrapped by `app/mcp/server.py: _translate_errors`, which turns our own
   errors into a clean message the model can read.
3. **Who is asking?** `app/mcp/server.py: _authenticate` calls
   `app/mcp/server.py: _resolve_api_key`, which reads the key from the
   `Authorization: Bearer` header. Then
   `app/auth/service.py: authenticate` hashes it
   (`app/auth/security.py: hash_api_key`), finds the active key row, and
   returns its `Workspace`. If the key's scopes don't include
   `run_query`, it raises `ToolNotPermitted`, and the refusal is still
   audited (`app/query/service.py: record_refusal`).
4. **Which database?** `app/query/target.py: find_data_source` finds the
   workspace's target database. A user's own URL is decrypted
   (`app/crypto.py: decrypt`) and checked again for private addresses
   (`app/query/target.py: ensure_target_allowed`), because DNS can change
   after signup. A refused address ends the request as `rejected`. The
   server's default database skips that check: the operator chose it,
   and it may be on localhost.
5. **Rate limit.** `app/query/service.py: _check_rate_limit` calls
   `app/auth/rate_limit.py: check_and_increment`: at most 5 queries per
   workspace per hour by default. It counts before the SQL is checked,
   so a query refused later still uses one up. Over the limit, the
   request ends here as `rejected`. The count is one database upsert,
   so two requests arriving together share one counter.
6. **Is the SQL safe?** `app/query/service.py: _validate` calls
   `app/query/validation.py: validate_and_normalize`. It refuses SQL over
   20,000 characters without parsing it, since parsing holds up every
   other request. Then it parses the SQL
   with sqlglot and requires exactly one `SELECT` (or `SELECT`s joined by
   `UNION`, `INTERSECT` or `EXCEPT`), with no write hidden anywhere
   inside it, no row lock (`FOR UPDATE`) and no unknown functions. It adds
   `LIMIT 1000` if there's no limit. Nothing has touched the target
   database yet.
7. **Is it too expensive?** `app/query/service.py: _query_target` opens
   a connection with `app/query/target.py: connect_to_target`, the one
   way every tool reaches a target. Every transaction on it is
   `READ ONLY`. `app/query/service.py: _estimate_cost` first calls
   `app/query/lookalikes.py: refuse_lookalikes`: if a function the query
   calls has a look-alike on the target, the query is refused before
   `EXPLAIN`, which can run a function while planning. Then
   `app/query/cost_check.py: check_cost` asks Postgres for the plan's
   cost with `EXPLAIN`, without running the query, under a 2-second
   timeout. Over 40,000, it's rejected.
8. **Run it.** `app/query/service.py: _execute` calls
   `app/query/service.py: _run_with_retry`, which takes a fresh connection
   and sets a 5-second statement timeout. It checks for look-alikes
   again, in case one appeared since step 7. If the connection drops, it
   tries once more on a new connection. It never retries a query that
   was just slow. `app/query/result_cap.py: fetch_capped` reads at most
   200 rows and 1 MB, and shortens any text value over 10 KB.
9. **Audit, then answer.** `app/query/service.py: _finish` calls
   `app/query/service.py: write_audit`, which saves one `QueryExecution`
   row (the audit log), and only then returns the result. If the audit
   write fails, the caller gets an error, not the rows.

Steps 4 to 8 end a request by returning a `QueryOutcome`
(`app/query/service.py: QueryOutcome`), and `_finish` audits it. So a
refused or failed query is logged exactly like a successful one. So is a
query whose caller cancels it while it runs
(`app/query/service.py: audit_cancelled`).

A failure never shows the caller the database's host or port. A broken
connection gets one fixed message (`app/query/target.py: caller_safe_error`),
and the details go to the server log. Anything we didn't expect is caught
by `app/mcp/server.py: _translate_errors` and handled the same way. A
database's own error, like an unknown column, is passed on, because it
helps the model fix its SQL. Only Postgres's message and hint go
(`app/query/target.py: postgres_message`), for example `column "labl"
does not exist (hint: Perhaps you meant to reference the column
"demo_items.label".)`. SQLAlchemy's wrapper around it (the driver's class,
the query as rewritten here, a docs link) is logged at debug level only.

### The other three tools

- **`list_tables`:** `app/mcp/server.py: list_tables` →
  `app/query/service.py: list_tables`, which connects to the target and
  returns table names, hiding partitions
  (`app/query/service.py: visible_table_names`). Not rate-limited, not
  audited.
- **`describe_table`:** `app/mcp/server.py: describe_table` →
  `app/query/schema_cache.py: describe_table`. Columns come from a
  5-minute cache (`app/query/schema_cache.py: get_table_metadata`). Not
  rate-limited, not audited.
- **`sample_rows`:** `app/mcp/server.py: sample_rows` →
  `app/query/schema_cache.py: sample_rows`. Up to 100 rows of one real
  table. It returns real data, so it has its own rate limit (30 per hour)
  and is audited. The table name must exist in the schema, so there's no
  SQL from the model to validate.

### Console login

1. `GET /console/login` → `app/console/routes.py: login_form` renders
   the form, with a hidden CSRF token from
   `app/console/csrf.py: csrf_token`.
2. `POST /console/login` first passes
   `app/console/csrf.py: verify_csrf`, which runs on every console POST.
3. `app/console/routes.py: login_submit` counts the attempt as a
   failure first (`app/console/throttle.py: claim_attempt`), and refuses
   it if that puts the IP over the lockout limit. Counting before
   checking means guesses sent all at once can't slip past. Then
   `app/console/auth.py: verify_console_login` checks the password with
   Argon2 in a worker thread
   (`app/auth/security.py: verify_password_in_thread`), so a slow hash
   doesn't stall other requests, and upgrades an old hash if needed.
4. On success, the attempt's count is taken back
   (`app/console/throttle.py: forget`), and
   `app/console/auth.py: log_in` stores the workspace in the signed
   session cookie.
5. Later pages declare `app/console/routes.py: require_login`. Without a
   login it raises `LoginRequired`, and
   `app/console/routes.py: redirect_to_login` sends the browser back to
   the login page. The dashboard's TypeScript
   (`static-src/main.ts: refreshDashboard`) polls
   `app/console/routes.py: api_audit` and
   `app/console/routes.py: api_audit_daily` to draw the audit table and
   chart.

Signup is similar: `app/console/routes.py: signup_submit` →
`app/auth/signup.py: sign_up`, which makes a demo account
(`app/auth/signup.py: _sign_up_demo`) or, with an invite code, one that
may connect its own database (`app/auth/signup.py: _sign_up_invited`).
Both end in `app/auth/workspaces.py: create_workspace`.

### An admin script: issuing an invite

`uv run python -m scripts.create_invite --note "alice"` →
`scripts/create_invite.py: main` → `scripts/create_invite.py: issue` →
`app/auth/signup.py: create_invite`. It stores only a hash of the code
and prints the code once. The other scripts work the same way:
`scripts/seed_workspace.py: seed` creates a workspace without an invite
(and is the only way to give one its own rate limits), and
`scripts/revoke_key.py: revoke` revokes a key, and
`scripts/remove_connection.py: clean_up` removes a stored database URL
or a whole workspace, changing nothing without `--apply`.
`scripts/reset_console_password.py: reset` sets a new console password
(`app/console/auth.py: reset_console_password`) and logs that login out
everywhere.

## Glossary

| Term | Meaning | Where |
|---|---|---|
| MCP | Model Context Protocol: a standard way for an AI client to call tools on a server. | `app/mcp/server.py` |
| Tool | One function the AI can call: `list_tables`, `describe_table`, `sample_rows`, `run_query`. | `app/mcp/server.py` |
| Tool schema | The JSON description of a tool's arguments that the client reads. | `app/mcp/server.py: _StrictSchemaServer` |
| Strict mode | An OpenAI client setting that rejects a schema unless every argument is required and no extras are allowed. Our schemas are published that way. | `app/mcp/server.py: _StrictSchemaServer` |
| Streamable HTTP | The MCP transport this server speaks over the network. | `app/main.py: mcp_app` |
| `_meta` | Extra fields on an MCP request. Local callers (no HTTP headers) send the API key there. | `app/mcp/server.py: _resolve_api_key` |
| Workspace | One user or tenant. Owns keys, a login, a target database and an audit log. | `app/auth/models.py` |
| API key | The secret an AI client sends. Only its SHA-256 hash is stored. | `app/auth/security.py: hash_api_key` |
| Scope, preset | Which tools a key may call. Presets: full, explore, schema. | `app/auth/scopes.py: PRESETS` |
| Bookkeeping database | This app's own database: workspaces, keys, the audit log. | `APP_DATABASE_URL`, `app/db.py: SessionLocal` |
| Target database | The database the AI queries. The default one, or a user's own. | `app/query/models.py: DataSourceConnection` |
| Validator | The code that decides whether SQL is a single, harmless `SELECT`. | `app/query/validation.py: validate_and_normalize` |
| sqlglot, AST | sqlglot parses SQL into a tree (an AST), so we can check every part of it, not just the start. | `app/query/validation.py` |
| CTE | A `WITH x AS (...)` sub-query. It can hide a write, so the validator searches the whole tree. | `app/query/validation.py: WRITE_NODE_TYPES` |
| Function allowlist | Functions sqlglot doesn't know are refused, since one could secretly write. The only exceptions are read-only date/time builtins like `age()`, called without a schema or quotes. | `app/query/validation.py: ALLOWED_ANONYMOUS_FUNCTIONS` |
| `SECURITY DEFINER` | A Postgres function that runs with its owner's rights, so it can write even when called by a read-only login. | `docs/threat-model.md` |
| Look-alike function | A function outside `pg_catalog` with a builtin's name, such as `public.age(text)`. Postgres calls it instead of the builtin when its argument types fit better, so a query that calls one is refused. Functions of an extension a superuser owns don't count. | `app/query/lookalikes.py: refuse_lookalikes` |
| Cost check | Asking Postgres how expensive a query would be, and refusing it over a threshold. | `app/query/cost_check.py: check_cost` |
| `EXPLAIN` | The Postgres command that returns a query's plan and estimated cost without running it. | `app/query/cost_check.py: check_cost` |
| Statement timeout | A Postgres setting that kills a query after N seconds. Set per transaction with `SET LOCAL`. | `app/query/service.py: _run_with_retry` |
| `READ ONLY` transaction | Postgres refuses every write in it, even from a `SECURITY DEFINER` function. | `app/db.py: create_target_engine` |
| Read-only role | A database login that can only `SELECT`. A second guard behind the transaction. | `scripts/provision_readonly_role.py` |
| Row cap, byte cap | At most 200 rows and 1 MB go back to the model, and a text value over 10 KB is shortened; a cut result says so with a note. `sample_rows` is cut to the same caps, but returns only rows, so without a note. | `app/query/result_cap.py: fetch_capped` |
| SQL length cap | SQL over 20,000 characters is refused before parsing, and the audit log keeps only its first 20,000. | `app/query/validation.py: MAX_SQL_LENGTH` |
| Length ceiling | `repeat()`, `lpad()` and `rpad()` may build at most 1,000 characters, given as a plain number, so one call can't build a huge string. | `app/query/validation.py: MAX_GENERATED_LENGTH` |
| Rate limit | At most N calls per workspace per hour. A fixed window: the count resets when the hour is up. Counted in the database. | `app/auth/rate_limit.py: check_and_increment` |
| Audit log | One `QueryExecution` row per attempt, refused or not. The console shows it. | `app/query/service.py: write_audit` |
| Caller-safe error | What a failed query may tell the caller and the audit log: fixed text for a broken connection, otherwise only Postgres's message and hint. | `app/query/target.py: caller_safe_error` |
| `QueryOutcome` | How one attempt ended: status, reason, cost, rows. | `app/query/service.py: QueryOutcome` |
| Schema cache | A 5-minute copy of table and column names, for the browsing tools only. | `app/query/schema_cache.py: get_table_metadata` |
| Network guard | Refuses a database URL that points at a private or local address (SSRF protection). | `app/query/network_guard.py: ensure_public_target` |
| SSRF | Tricking a server into connecting somewhere it shouldn't, like its own internal database. | `app/query/network_guard.py` |
| DNS rebinding | Changing where a hostname points after it was checked. The `Host` check stops browsers doing it to `/mcp`; the network guard re-checks target URLs on every use, with one gap its docstring states. | `app/main.py: transport_security_for`, `app/query/network_guard.py` |
| Connection pool | A few open connections kept for reuse, instead of a new one per call. `pool_pre_ping` tests one before handing it out. | `app/db.py: get_target_engine` |
| PgBouncer | A connection pooler that can sit in front of Postgres. It's why prepared-statement caching is turned off. | `app/db.py: create_target_engine` |
| Fernet | Symmetric encryption from the `cryptography` library. Encrypts stored database URLs. | `app/crypto.py: encrypt` |
| Argon2 | A slow, memory-hard password hash. Older scrypt hashes are upgraded at login. | `app/auth/security.py: hash_password` |
| CSRF | A trick where another site makes your browser submit a form. Every console form carries a token to stop it. | `app/console/csrf.py: verify_csrf` |
| Session cookie | The signed cookie that remembers a console login. | `app/main.py`, `app/console/auth.py: log_in` |
| Throttle | Per-IP limits on failed logins, failed signups and demo signups. Login attempts, signup attempts and demo signups are counted before they're checked, so requests sent all at once can't pass the limit. | `app/console/throttle.py: claim_attempt` |
| Invite code | A single-use code that lets someone connect their own database at signup. | `app/auth/signup.py: create_invite` |
| Alembic migration | A versioned script that changes the bookkeeping database's tables. | `migrations/versions/` |
| Span, trace | OpenTelemetry's record of one timed step (span) and a whole request (trace). Off unless an endpoint is set. | `app/tracing.py: stage` |
| Build version | The running git commit, shown by `/healthz`. | `app/version.py: BUILD_VERSION` |
| Benchmark | Questions asked through the real tools, graded on the rows returned. v1 is 30 questions from this repo's own runner. v2 is 70 tasks run by agent-eval-harness, with refusals counted; its first run (qwen3.5:4b, 2026-11-10) scored 64% strict. | v1: `scripts/run_benchmark.py: run`, `app/benchmark/grading.py`. v2: `docs/benchmark.md` and the harness repo |
| Red-team suite | Attacks on the safety layers. Some go through the real `run_query`; others skip the validator to prove the database refuses on its own. | `tests/test_red_team.py` |
| Plugin | The Claude Code plugin: registers the server and a skill telling Claude how to use it. | `plugin/` |

## Where to change things

- **Run everything locally:** the README's "Run it yourself" section.
  Checks, as CI runs them: `uv run ruff check .`,
  `uv run pyright app/ tests/ scripts/`, `uv run pytest` (needs the
  test database from the last section), and a secret scan of every
  commit, `gitleaks git --no-banner --redact .`.
- **Change a limit:** set it in `.env`. Each has a comment in
  `.env.example`, and the defaults live in `app/config.py: Settings`.
  Row and byte caps: `APP_MAX_RESULT_ROWS`, `APP_MAX_RESULT_BYTES`,
  `APP_MAX_VALUE_BYTES`. Timeouts: `APP_QUERY_TIMEOUT_SECONDS`,
  `APP_EXPLAIN_TIMEOUT_SECONDS`. Cost: `APP_COST_THRESHOLD`. Rate limits:
  `APP_DEMO_RATE_LIMIT` and `APP_SAMPLE_RATE_LIMIT`, over a window of
  `APP_DEMO_RATE_LIMIT_WINDOW_SECONDS` (this one isn't in
  `.env.example`). For one workspace only, `scripts/seed_workspace.py`
  takes `--query-rate-limit` and `--sample-rate-limit`.
- **Allow a SQL function:** add its lower-case name to
  `ALLOWED_ANONYMOUS_FUNCTIONS` in `app/query/validation.py`, only after
  checking it can't write. Add its call to `READ_ONLY_DATE_TIME_CALLS` in
  `tests/test_validation.py` (or a list like it) and to
  `test_allowed_date_time_builtins_run_on_postgres` in
  `tests/test_query_safety.py`.
- **Change what counts as a look-alike:** edit `FIND_LOOKALIKE` in
  `app/query/lookalikes.py`, the tests in `tests/test_lookalikes.py`,
  and the look-alike section of `docs/threat-model.md`.
- **Add a tool:**
  1. Write the logic in `app/query/`.
  2. Add a scope constant to `app/auth/scopes.py` and to `ALL_TOOLS` and
     the presets.
  3. Add the tool to `app/mcp/server.py` like the others:
     `@mcp.tool()`, `@_translate_errors`, `_authenticate` with the new
     scope. Every argument must be required (strict mode).
  4. Existing keys store their scopes, so they won't include the new
     tool. Add a migration that adds it to existing keys' `scopes`.
  5. Add it to the plugin's skill (`plugin/skills/query-database/SKILL.md`)
     and write tests.
- **Add a migration:** change the model in `app/auth/models.py` or
  `app/query/models.py`, then
  `uv run alembic revision --autogenerate -m "what changed"`. Read the
  new file in `migrations/versions/` (autogenerate misses things), then
  `uv run alembic upgrade head`.
- **Change the console:** pages are `app/console/routes.py` and
  `app/console/templates/`. The dashboard script is `static-src/main.ts`;
  run `npm run build` in `static-src/` and commit the built
  `app/console/static/main.js` (CI checks they match).
- **Deploy:** follow the steps in [the runbook](../deploy/RUNBOOK.md), in
  order: sync dependencies and migrate before restarting.

## Tests, tracing and local development

In Safari over plain `http://`, set `APP_CONSOLE_COOKIE_HTTPS_ONLY=false`
in `.env`, or the console login won't stick.

**Tracing** (optional): set `OTEL_EXPORTER_OTLP_ENDPOINT` (for example
`http://127.0.0.1:4318`) and every tool call is exported as an
OpenTelemetry trace: the MCP SDK's span for the request, with one child
span per stage (`authenticate`, `rate_limit`, `validate`, `cost_check`,
`execute`, `audit`), joined to the calling agent's trace through the
request's `_meta`. Off without the variable. No SQL text or rejection
reasons are recorded unless `APP_OTEL_CAPTURE_CONTENT=true`. See
`app/tracing.py`.

**Tests** (against real Postgres, run in CI on every push) need a
disposable database. The suite drops every table after each test and
refuses to run unless the database name contains `test`. It also needs
`CREATEROLE`, because the red-team tests create real throwaway roles:

```bash
docker run -d --name mcp-test-db -e POSTGRES_PASSWORD=test \
  -e POSTGRES_DB=test -p 55432:5432 postgres:16-alpine
# .env: APP_TEST_DATABASE_URL=postgresql+asyncpg://postgres:test@localhost:55432/test
uv run pytest
```

The console's compiled JavaScript is committed (the server needs no Node);
CI fails if it drifts from `static-src/main.ts`.
