# Development

## Tests

```sh
./run.sh test -q
.venv/bin/ruff check app scripts tests
./run.sh demo
./run.sh demo --restart-db   # Only while no other process is actively using this local database
```

**255 tests passed** (last run 2026-11-18). No real keys are inherited by this suite. They cover:

- **Public deployment:** batched annotation (order, partial or reordered batches falling back per unit, no retry storm on quota errors), analysis from stored files when the snapshot folder is gone, per-visitor keys, friendly 429 quota errors, per-IP rate limits with hashed IPs, the 50-function cap, blocked server folders and re-index, and the TLS-proxy same-origin check.

- **Impact analysis on ORM, dependency-injection and task-queue code:** SQLAlchemy models as tables, CRUD helpers bound to models, `Depends` wiring, `.delay()` enqueues hitting the broker in the caller and deferring mail failures, Celery retry policies on queued work, `BackgroundTasks` work running after the response (including through a helper), unused `Depends` gates, inert `Depends` defaults on directly called functions, partial writes, startup DDL, docs-only dependencies reported as unknown, the config-named engine and the ORM node agreeing, docs not counted as users, and one database playbook rather than two.
- **Impact analysis on the sample:** cross-language dependents, conversion to 503 and propagation up the chain, fallback containment, chains reaching entry points, coarse scenario-sensitive impact levels, confidence, blind spots (including unknown impact for functions with no visible callers, and annotation-only matches), table/function targets, the Markdown report and the HTTP API.
- **Multi-language:** extraction for all 11 tree-sitter languages (exact line ranges, qualified names, docs, facts), the per-language X-ray (dependencies, HTTP statuses, handlers, routes, SQL), doc/config sections, secret/lock/binary filters, and cross-language map links on the polyglot sample.
- **Map, X-ray, playbooks, summary:** static X-ray/dependency/negation heuristics, graph and call resolution over the full sample, playbook and summary generation, and the insights/X-ray/resolve-unit API.
- **GitHub import:** URL parsing, safe archive extraction (symlinks, traversal, hidden files, tests, Python 2), and an offline mocked preview → import → no-op re-import.
- **Providers and storage:** rolling-window pacing, parallel ordered ingestion, question-only chat-model failover, Gemini structured-output contracts, SDK wire serialization, query/document task separation, normalization, key precedence, `.env` string-to-integer dimension parsing, sanitized errors with no fallback, 768-dimension ingestion/search, dimension/profile constraints, and source/vector preservation through the v1→v2 migration.

One upstream Starlette/httpx deprecation warning remains. `./run.sh demo`, `browser-test` and `gemini-demo` write their reports and screenshots to `reports/` (git-ignored); curated copies live in [`docs/verification/`](verification/) and [`docs/images/`](images/).

Real Chrome checks (optional development tooling):

```sh
uv sync --locked --group browser
# Run a second, OFFLINE server so no billable model calls are made:
GEMINI_API_KEY= GOOGLE_API_KEY= OPENAI_API_KEY= .venv/bin/python -m uvicorn app.main:app --port 8001
./run.sh browser-test --url http://127.0.0.1:8001
```

The checks use the installed Google Chrome via Playwright with an isolated browser profile, and refuse to run against a live-provider server. **27 browser checks** (all passing on 2026-11-18) cover:

- impact analysis: Analyze impact on Redis shows the impact and confidence levels (no 0-100 number), blind spots, chains and an exact map overlay; switching scenario re-runs it; the link restores it in a fresh page; Close clears it

- 16 px base type, side-by-side panes by default, simple mode hiding developer controls, and a persisted Day/Night switch
- routing and results opening in the code viewer, annotation tabs, and citations jumping back to the original code
- Developer mode's Vectors/JSON/Log tabs, keyboard navigation, copying `file:line` and cURL, manual focus override, `top_k` and history
- clearing stale results on failure, resizing and persisting the split, the layout toggle, and persisted text size/theme
- library filtering, local and uploaded ingestion, HTML escaping, and project switching
- multi-language: Languages chips on the summary card, a Go function with its language badge, Go highlighting and X-ray, and Redis on the map highlighting TypeScript, Go and Python functions together
- the map (click Redis → every connected function highlighted; table focus and its deep link), X-ray and Compare views, a shared function link restoring the same function and tab in a fresh page, the playbooks and summary card, and a shared search link re-running the search
- 390 px mobile layout
- no browser errors and no third-party requests

The sample is indexed into a temporary `cba-browser-*` project, so an existing live index of `sample_repo` is never overwritten. Only `cba-browser-*` projects are cleaned up.

## Styles and the local database

The checked-in [`app/static/app.css`](../app/static/app.css) is generated from [`assets/input.css`](../assets/input.css). To edit styles:

```sh
./run.sh build-css
```

The helper downloads Tailwind **v4.3.5** standalone into `.runtime/`, checks its pinned SHA-256 against the official release digest, and compiles/minifies only dashboard HTML/JS sources. No CDN compiler or frontend Node toolchain is used at runtime. Optional browser-test tooling is not required to host the app.

```sh
./run.sh start-db
./run.sh status-db
./run.sh backup-db      # pg_dump custom archive under .data/backups/
./run.sh stop-db
```

- Database release pins: [`environment.yml`](../environment.yml), PostgreSQL **18.7**, pgvector **0.8.6** from conda-forge.
- Binaries, micromamba, isolated installer HOME and cache: `.runtime/`. Exact platform URLs: `.runtime/postgres-explicit.txt`.
- Persistent data and generated SCRAM passwords: private `.data/`. App role `codeprism_app` is **not a superuser**. Admin is used only for provisioning the database/extensions.
- Loopback-only server: `127.0.0.1:54329`. No system service is installed. App Ctrl-C does not stop PostgreSQL; run `stop-db` when finished and `start-db` after reboot.
- Never delete `.data/` to troubleshoot. Back up and test restoration before deployment. Do not move an installed conda prefix; reinstall binaries if relocating the project.
- A nonblank `DATABASE_URL` selects an external database and skips local install/start. Its admin must provision pgvector >=0.8 and permit schema/table creation. Hosted extension search-path/permissions may need provider-specific setup; use TLS.

## Roadmap

1. Add a real Gemini or OpenAI key, reindex, and measure annotation faithfulness, routing accuracy, retrieval relevance and abstention against representative questions. The three-question Gemini smoke check is not a full quality benchmark. Include mixed-intent cases; a single-lens router can miss part of a question.
2. Add authentication, authorization and tenant isolation (the public demo has per-IP rate limits and caps but no accounts), plus secret scanning/redaction, upload retention/deletion, and deployment secrets/backup management. Current loopback browser safeguards, path limits and CSP are not a substitute for these controls.
3. Add durable background ingestion jobs, real progress/cancellation, bounded concurrency, retry/resume, connection pooling and token/cost estimates for larger repositories.
4. Deepen non-Python analysis (type-aware call resolution, framework-specific route discovery) and add bundled grammars for Swift, Scala, Dart, Lua and Elixir, which are currently indexed as sections.
5. Add repository-wide symbol/import/call resolution and optional lexical/hybrid retrieval if evaluation warrants it. Static function context cannot prove runtime dependencies.
6. Add repository deletion/version-history workflows. Current storage is the latest snapshot; syntax errors or an intentionally empty repo abort rather than deleting a good index. Custom `.gitignore` rules are not yet interpreted—review code for secrets before sending it to OpenAI.
7. Calibrate impact analysis on more repositories. The weights are uncalibrated and have been checked against one real repository. Retries configured outside the task decorator (`task_annotations`, a base `Task` class, retry loops in the body) are not read yet.

## Source map

```text
app/db.py                         Schema, indexes and database inspection
app/parsing.py                    Safe Python AST extraction + repository walker
app/languages.py                  Tree-sitter extraction (11 languages), doc/config sections, secret filters
app/xray_multi.py                 X-ray for non-Python units (same shape as the Python X-ray)
app/simulation.py                 Static impact analysis: dependents, cascade, containment, impact/confidence, blind spots
app/llm.py                        Gemini/OpenAI/offline annotation, routing, embedding, explanation
app/agents/ingestion.py           Transactional ingestion
app/agents/router.py              Explicit intent routing / manual override
app/agents/question_answering.py  Evidence and answer orchestration
app/retrieval.py                  Allowlisted single-column vector search
app/uploads.py                    Bounded source upload validation/storage
app/github_import.py              Public GitHub URL → safe snapshot of supported code/doc/config files
app/analysis.py                   Static per-function X-ray, dependency lexicon, annotation mention/negation heuristics
app/orm.py                        ORM models → tables, CRUD bindings, Depends(...) injection, task brokers, DB engine detection
app/insights.py                   Repository graph, call resolution, summary card, playbooks (cached per snapshot)
app/main.py                       FastAPI API + static dashboard
app/security.py                   Local browser-origin / JSON content-type guards
app/public.py                     Public deployment: visitor keys, shared rate limits, caps, pruning
app/static/index.html, app.js     Dashboard UI (no build toolchain)
app/static/graph.js               SVG force-layout dependency graph (no libraries)
app/static/features.js            Map, playbooks, summary card, GitHub import, X-ray, compare, deep links
assets/input.css                  Tailwind/custom style source
app/static/app.css                Precompiled stylesheet (generated; do not edit by hand)
scripts/                          Install, CSS build and verification utilities
tests/                            Unit and PostgreSQL/API integration tests
sample_repo/                      Polyglot illustrative shop: 21 Python modules + TS, Go, Java, Rust, Markdown, YAML
docs/                             Guides, screenshots (images/), verification records, impact-analysis evaluation
reports/                          Generated by demo/browser-test/gemini-demo (git-ignored)
```
