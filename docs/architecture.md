# Architecture

## 1. Multi-angle ingestion

```text
Repository folder (any supported language)
 → Python AST / tree-sitter parsing (never import/execute the repository)
 → exact source + locations + source/context hashes
 → three separate English annotations
      Behavior | Errors & edge cases | Architecture & dependencies
 → embed each annotation separately
 → validate every result
 → atomic PostgreSQL snapshot update
```

The parser supports functions, async functions, methods, nested functions and decorators. It preserves exact decoded source lines, including comments, indentation and newline style. Imports, constants and enclosing-class initializer context help explain visible dependencies. This is static analysis, not a whole-program dependency graph.

Unchanged functions are skipped; changed records retain their identities; removed functions are pruned after a successful full parse. Source/context/model or line-location changes invalidate annotations. Generation happens outside the database write transaction. A per-repository advisory lock is acquired **before parsing** to prevent overlapping reads/ingestions of the same name. Parse/provider/vector/write failures preserve the previous code snapshot. Re-ingestion also repairs stored source/context that no longer matches the original, even if its recorded checksum was not changed.

## 2. Vector annotation storage

The versioned schema is in [`app/db.py`](../app/db.py), under `assistant`:

```text
annotation_profiles    provider/model/dimensions/prompt/parser provenance
repositories           folder identity and active annotation profile
ingestion_runs         status, timings, counts and errors
code_units             exact function source + three text/vector annotations
```

Core columns:

```sql
source_code              text NOT NULL,  -- authoritative; never rewritten by the LLM
source_sha256            text NOT NULL,
context_text             text NOT NULL,
context_sha256           text NOT NULL,
behavior_text            text NOT NULL,
errors_text              text NOT NULL,
architecture_text        text NOT NULL,
behavior_vector          vector NOT NULL,
errors_vector            vector NOT NULL,
architecture_vector      vector NOT NULL,
embedding_dimensions     integer NOT NULL, -- 768 or 1536; matches all three vectors
annotation_profile_id    text NOT NULL
```

Schema v2 supports **768-dimensional Gemini** and **1536-dimensional OpenAI/offline** records without deleting/padding/truncating old vectors. Each vector column has dimension-specific partial cosine HNSW indexes (six total). Search casts only its chosen column to the profile dimension and applies the matching dimension filter. A composite foreign key ties each record's dimension to its annotation profile, and CHECK constraints enforce all three vector sizes, nonzero vectors and nonblank texts. Function identity is unique on `(repository_id, unit_key)`. Startup applies the versioned migration transactionally; back up existing installations first with `./run.sh backup-db`.

Offline/OpenAI/Gemini profiles are never silently mixed, even at the same dimension. Switching providers replaces all annotations for a repository in one transaction only after successful generation. Search requires the indexed profile to match the configured one; a mismatch returns HTTP 409 and offers reindexing.

## 3. Intent-routed retrieval and explanation

```text
Question + repository
 → verify annotation profile (before spending model calls)
 → choose ONE perspective (or honor explicit override)
 → embed question with the matching provider/model
 → cosine search ONLY that perspective's allowlisted vector column
 → verify returned raw source hashes
 → select evidence above similarity / context-budget limits
 → cited explanation, or abstention
```

SQL column names come only from a hardcoded allowlist, not user or LLM text. Repository/profile filters apply to retrieval. `hnsw.iterative_scan = strict_order` supports filtered ANN search; small datasets may use exact scans instead. All three texts may be returned for inspection, but only the selected vector column ranks results.

LLM explanations receive actual retrieved source, not just generated descriptions. Each claim must cite a supplied evidence ID. Unknown citation IDs are rejected. Code/comments/docstrings are treated as untrusted data, not instructions, and the browser renders all dynamic content as text rather than HTML.

**Scores are not probabilities.** Routing confidence is heuristic; cosine similarity is a ranking score, not answer confidence. Defaults `SEARCH_MIN_SIMILARITY=0.20` and `OFFLINE_MIN_SIMILARITY=0.035` are starting heuristics, not calibrated quality thresholds. Tune them with a real-key evaluation set. Valid citation IDs do not by themselves prove that every model claim is correct; developers must still review source.

Complete source is returned even when a function is too large for `MAX_ANSWER_CONTEXT_CHARS` (default 36,000). Such functions are excluded from explanation context rather than silently truncated. Results not cited in an answer remain available for inspection.


## Languages

Each function or method becomes one searchable unit with its exact source lines, in every supported language. Docs and config are indexed as sections.

| Kind | Languages | How it is split |
| --- | --- | --- |
| Code, precise | Python | Python's own `ast` parser (unchanged) |
| Code, precise | JavaScript, TypeScript/TSX, Go, Java, Kotlin, C#, Rust, Ruby, PHP, C, C++ | A [tree-sitter](https://tree-sitter.github.io/) grammar finds every function, method, constructor, named arrow function/closure and route handler (for example `app.get("/x", ...)` becomes `GET /x`). Names include the class, impl or receiver (`Limiter.Allow`, `TaxTable.tax_cents`, `LedgerService.orderTotal`) |
| Code, sections | Swift, Scala, Dart, Lua, R, Elixir, Shell, SQL | Line-aligned sections of up to about 80 lines (no bundled grammar yet) |
| Docs and config | Markdown (one section per heading), reStructuredText, text, HTML, CSS, YAML, TOML, JSON, INI/.env-style config, Terraform, GraphQL, Protocol Buffers, Dockerfile, Makefile | Line-aligned sections. Top-level code outside functions (imports, module setup, route tables) also becomes sections, so nothing is lost |

- **Grammars are bundled.** They are pinned in `uv.lock` (`tree-sitter-*` wheels). Nothing is downloaded at runtime, and no repository code is executed or imported. If a grammar ever failed to load, that language would fall back to sections instead of failing.
- **Every feature works across languages.** The map, X-ray, compare view, playbooks, summary card and share links all cover every language. Non-Python X-ray finds:
  - service clients from each language's imports and typed fields/parameters, for example `pg`, `ioredis`, `stripe`, `@aws-sdk/client-s3`, `github.com/redis/go-redis`, `*sql.DB`, `DataSource`, `RedisTemplate`
  - SQL statements inside strings
  - try/catch/rescue handlers, and whether each external call is wrapped in one
  - HTTP errors such as `throw new HttpError(402)`, `res.status(503)`, `http.Error(w, ..., http.StatusTooManyRequests)` and Spring `HttpStatus.NOT_FOUND`
  - route annotations such as `@GetMapping` and `@Get()`
  - Go `errors.New`/`fmt.Errorf` and Rust `?` error propagation
- **The map links across languages.** Imports between files are resolved: relative JS/TS imports, Go packages in the same directory, and `this`/`self` method calls. In the sample, clicking **Redis** highlights TypeScript (`loadPriceList`), Go (`Limiter.Allow`, `Health`), Python (`authenticate_user`, ...) and the runbook section that mentions Redis.
- **Docs and config are linked only to what they actually name.** A runbook or compose-file section is linked to a service only when its own text names that service; AI annotation guesses are not added for documents.
- **Safety filters.** These are never indexed or sent to a provider:
  - files that conventionally hold secrets (`.env*`, `*secret*`, `*credential*`, `id_rsa`, `*.pem`/`*.key`/`*.p12`, `*.tfvars`, service-account JSON)
  - any file whose content looks like a private key or API token (AWS, Google, GitHub, Slack and Stripe formats). These are listed in the ingestion result under `skipped_files`.
  - lock files, minified bundles, source maps, licence text, and binary files
  - docs/config files over 256 KB
  - dependency and build folders (`node_modules`, `vendor`, `target`, `bin`, `obj`, `dist`, ...)

  GitHub imports skip tests and fixtures in every language (`*.test.ts`, `_test.go`, `*Test.java`, `_spec.rb`, `__tests__/`, `testdata/`, ...) unless **Include tests** is ticked.
- **Results show the language.** Every result and library row has a language badge, code is highlighted per language, and the summary card has a **Languages** row (for example *Python · 22, TypeScript · 2, Go · 1 ...*).
- **Verified with Gemini on the sample.** These questions returned cited answers from the new languages: *Where is the gateway rate limiter that returns HTTP 429?* (Go `Limiter.Middleware`), *How is tax calculated for an invoice?* (Python `invoice_totals` and Rust `TaxTable.tax_cents`), *What should on-call do when Redis is down?* (`RUNBOOK.md § Redis outage`), and *Which code reads payment totals for finance?* (Java `LedgerService.orderTotal`).

Limits: tree-sitter splitting and the X-ray are static and best effort. Macros, metaprogramming, dependency injection by string and dynamic dispatch are not followed; generated code may produce unusual names; non-Python facts are lighter than Python's AST facts. Adding a language is one `Spec` entry in [`app/languages.py`](../app/languages.py) plus a grammar wheel.
