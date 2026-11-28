<div align="center">

<img src="app/static/favicon.svg" alt="CodePrism logo" width="84" height="84">

# CodePrism

### One codebase. Every angle.

**Multi-perspective vector annotations for intent-routed code search and impact analysis.**<br>
Ask plain-English questions about a codebase and jump straight to the exact lines that answer them,<br>
then trace what breaks when a service, table or function fails.

**[Live demo → codeprism-drab.vercel.app](https://codeprism-drab.vercel.app)** &nbsp;·&nbsp; sign in with a one-click demo account, no sign-up needed

<br>

![Python](https://img.shields.io/badge/Python-3.12-3776ab?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.162-009688?logo=fastapi&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-18_+_pgvector_0.8-4169e1?logo=postgresql&logoColor=white)
![Gemini](https://img.shields.io/badge/Google_Gemini-structured_output-8e75b2?logo=googlegemini&logoColor=white)
![tree-sitter](https://img.shields.io/badge/tree--sitter-0.26-6b8e23)
![Tailwind CSS](https://img.shields.io/badge/Tailwind_CSS-4.3-06b6d4?logo=tailwindcss&logoColor=white)
![Tests](https://img.shields.io/badge/tests-278_passing-2ea44f?logo=pytest&logoColor=white)
![Browser checks](https://img.shields.io/badge/browser_checks-27_passing-2ead33?logo=googlechrome&logoColor=white)
[![Live on Vercel](https://img.shields.io/badge/live-codeprism--drab.vercel.app-000000?logo=vercel&logoColor=white)](https://codeprism-drab.vercel.app)

Designed and built by **Sweta Singh** &nbsp;·&nbsp; [![LinkedIn](https://img.shields.io/badge/LinkedIn-Sweta_Singh-0a66c2?logo=linkedin&logoColor=white)](https://www.linkedin.com/in/sweta-singh-2956b1168/)

</div>

![CodePrism: a question routed to the errors_vector lens, with a cited answer and the exact source in the code viewer](docs/images/codeprism/answer-dark.png)

---

## Contents

- [Live demo](#live-demo)
- [The idea: three lenses per function](#the-idea-three-lenses-per-function)
- [Features](#features)
- [Screenshots](#screenshots)
- [Tech stack](#tech-stack)
- [Architecture](#architecture)
- [Ingestion pipeline](#ingestion-pipeline)
- [How a question is answered](#how-a-question-is-answered)
- [Static analysis engine](#static-analysis-engine)
- [AI providers](#ai-providers)
- [Data model](#data-model)
- [Accounts and security](#accounts-and-security)
- [Local and public modes](#local-and-public-modes)
- [Testing and quality](#testing-and-quality)
- [Project structure](#project-structure)
- [Getting started](#getting-started)
- [Configuration](#configuration)
- [Commands](#commands)
- [Documentation](#documentation)
- [Status and limitations](#status-and-limitations)
- [Author](#author)

---

## Live demo

**[codeprism-drab.vercel.app](https://codeprism-drab.vercel.app)** runs in public mode on Vercel (Singapore, `sin1`) with a Neon PostgreSQL 18 + pgvector database in the same region.

1. Open the site and click **Demo User** or **Demo Reviewer** on the sign-in page, or create your own account.
2. Two shared projects are ready: the polyglot `sample_repo` (132 functions) and an import of [pallets/itsdangerous](https://github.com/pallets/itsdangerous) (85 functions).
3. Ask a question such as *"What happens when a payment is declined?"*, open the **Map** and run an impact analysis, or browse the **Playbooks**.
4. Import any public GitHub repository of up to 50 functions with **From GitHub**. Projects you add are private to your account.

Every feature works on the site's shared Gemini key; you can paste your own free key under **Settings → API key** for higher limits. On Gemini's free tier Google may use submitted content to improve its products, so do not import confidential code there.

---

## The idea: three lenses per function

A single embedding per function blurs together what the code does, how it fails and what it talks to. CodePrism splits every function into **three separate annotations**, each with its **own vector column and HNSW index**, and routes each question to the one lens that fits it.

| Lens | Vector column | Captures | Example question |
| :--- | :--- | :--- | :--- |
| **What it does** | `behavior_vector` | Inputs, outputs and business rules, in plain English | *How is shipping priced?* |
| **What can go wrong** | `errors_vector` | Exceptions, status codes, retries and edge cases | *What happens when a payment is declined?* |
| **What it connects to** | `architecture_vector` | Databases, caches, queues, APIs and services | *What uses the Redis cache?* |

Raw source is stored exactly as written and never rewritten by a model: only the three English annotations are embedded, and every answer cites the original lines.

---

## Features

| Feature | What it does |
| :--- | :--- |
| **Cited answers** | Each sentence links to the function it came from. When the evidence is weak, the answer says so instead of guessing. |
| **Intent routing** | A question is classified into one lens (with a confidence and a reason) and only that vector column is searched. A manual lens override is always available. |
| **Dependency map** | Functions, services and tables drawn from both the annotations and a static read of the code. Every edge is labelled *code*, *AI* or *both*. |
| **Impact analysis** | Pick an outage, slowdown, breaking change or bad data on any service, table or function and get the cascading error chain, affected endpoints, an impact level, a confidence level and the blind spots. |
| **Incident playbooks** | Runbooks for every dependency and error signal, generated from how the code actually handles failures, exportable as Markdown. |
| **X-ray** | Per-function I/O, SQL, raises, handlers and timeouts, with each AI claim checked against the parsed code. |
| **Compare lenses** | The three annotations of one function side by side. |
| **Multi-language** | Python plus 11 tree-sitter grammars (JavaScript, TypeScript/TSX, Go, Java, Kotlin, C#, Rust, Ruby, PHP, C, C++); 35 language and file types in total, including docs and config. |
| **Three ways to add code** | A local folder, a browser folder upload, or any public GitHub URL (including `/tree/<branch>/<folder>`). Code is parsed, never executed. |
| **Accounts** | Email/password sign-up, demo logins, private projects per account, shared projects for everyone, password reset by email, Google sign-in, and account and project deletion. |
| **Shareable deep links** | Questions, functions, map focus, impact scenarios and playbooks all encode into the URL hash. |
| **Works offline** | Without an API key the app runs in a clearly labelled offline mode; the map, X-ray, playbooks and impact analysis need no AI calls at all. |

---

## Screenshots

| Dependency map with impact analysis | X-ray: AI annotation checked against the code |
| :---: | :---: |
| ![Impact analysis of a payment gateway outage on the dependency map](docs/images/codeprism/map-dark.png) | ![X-ray of charge_order with per-claim verdicts](docs/images/codeprism/xray-dark.png) |
| **Incident playbooks** | **Sign-in** |
| ![Failure and incident playbooks](docs/images/codeprism/playbooks-dark.png) | ![Sign-in page with demo accounts](docs/images/codeprism/signin-dark.png) |

---

## Tech stack

| Layer | Technology |
| :--- | :--- |
| **Language** | Python 3.12 (backend), vanilla JavaScript (frontend), SQL |
| **Web framework** | FastAPI 0.162 on Starlette 1.10, served by Uvicorn 0.54; OpenAPI docs at `/docs` |
| **Validation and settings** | Pydantic 2.14 models for every API contract and model output; pydantic-settings 2.16 for typed `.env` configuration |
| **Database** | PostgreSQL 18.7 with pgvector 0.8.6: six partial HNSW cosine indexes, 768- and 1536-dimension vectors |
| **Database access** | psycopg 3.3 with hand-written, parameterised SQL and the `pgvector` adapter; no ORM |
| **Local database install** | micromamba pulls pinned PostgreSQL and pgvector builds from conda-forge into `.runtime/`; nothing is installed system-wide |
| **Code parsing** | Python's standard-library `ast`, plus tree-sitter 0.26 with bundled grammar wheels for 11 languages |
| **AI** | Google Gemini via `google-genai` 2.34 (default), OpenAI via `openai` 2.54, and a deterministic offline provider |
| **Numerics** | NumPy 2.5 for vector handling and read-back verification |
| **HTTP** | httpx 0.28 for GitHub archive downloads, Google OpenID Connect and the Resend email API |
| **Frontend** | Vanilla JavaScript with no framework, an SVG force-layout dependency graph with no libraries, Tailwind CSS 4.3 compiled by the standalone binary (no Node) |
| **Typography** | Self-hosted Inter, Space Grotesk and JetBrains Mono (SIL OFL 1.1) |
| **Email** | Any SMTP provider (stdlib `smtplib`) or the Resend API |
| **Testing** | pytest 9.2 (unit and PostgreSQL integration), Playwright real-Chrome browser checks |
| **Tooling** | uv with a locked dependency set, ruff 0.17 lint, hatchling build, GitHub Actions CI, `run.sh` task runner |
| **Deployment target** | Vercel (FastAPI preset, 300-second functions) with any hosted Postgres that has pgvector, such as Neon |

---

## Architecture

```mermaid
flowchart LR
  SRC["Local folder, browser upload<br/>or public GitHub URL"]

  subgraph Browser
    UI["Dashboard<br/>vanilla JS + Tailwind CSS 4"]
  end

  subgraph API["FastAPI app"]
    MW["Middleware<br/>same-origin guard, auth gate,<br/>CSP and security headers"]
    ING["Ingestion pipeline<br/>parse, annotate, embed"]
    QA["Question answering<br/>route, search, explain"]
    ANA["Static analysis<br/>X-ray, map, impact, playbooks"]
    AUTH["Accounts<br/>sessions, reset, Google OIDC"]
  end

  subgraph AI["AI providers"]
    GEM["Google Gemini"]
    OAI["OpenAI"]
    OFF["Offline mode"]
  end

  subgraph PG["PostgreSQL 18 + pgvector 0.8"]
    CU["code_units<br/>3 vectors per function"]
    HNSW["6 partial HNSW<br/>cosine indexes"]
    ACC["users, sessions,<br/>rate_limits"]
  end

  SRC --> ING
  UI --> MW
  MW --> QA & ING & ANA & AUTH
  ING --> AI
  QA --> AI
  ING --> CU
  QA --> HNSW
  ANA --> CU
  AUTH --> ACC
```

- **Explicit, testable pipelines.** Ingestion, intent routing and question answering are small single-purpose modules under `app/agents/`; no orchestration framework is involved.
- **The database is the source of truth.** Exact source, hashes, annotations, vectors, provenance and the files the map needs all live in Postgres, so the same code runs on a laptop and on a serverless host with no persistent disk.
- **Provenance everywhere.** Every annotation is tied to an annotation profile (provider, model, dimensions, prompt and parser version). Search refuses to mix profiles, even at the same dimension.

---

## Ingestion pipeline

```text
Repository (folder, upload or GitHub tarball)
 → safety filters: size caps, secret-file and secret-content filters, no archives, no symlinks
 → Python ast / tree-sitter parsing (the repository is never imported or executed)
 → exact source + line locations + SHA-256 of source and context
 → three English annotations per function (behavior, errors, architecture), 10 functions per model call
 → three embeddings per function, validated (dimensions, non-zero norm)
 → one atomic transaction: upsert code units, prune removed functions, switch the active profile
```

- Unchanged functions are skipped; changing source, context, model or line location invalidates only the affected annotations.
- Model calls happen **outside** the database transaction, and a Postgres advisory lock prevents two ingestions of the same project at once.
- If anything fails, the previous index is kept untouched. A supplied but invalid API key never silently falls back to mock vectors.

---

## How a question is answered

1. **Check the profile.** The project's index must match the configured provider and model before any model call is spent.
2. **Route.** The question is classified into one lens with a confidence and a reason, or the user's manual override is used.
3. **Embed** the question with the same provider and model that built the index.
4. **Search one column.** Cosine search runs only on that lens's allowlisted vector column, filtered by project and annotation profile (`1 - (vector <=> query)`, minimum similarity 0.20).
5. **Verify sources.** Returned raw source is checked against its stored SHA-256, so the code shown is exactly the code that was indexed.
6. **Explain.** The model writes a structured answer from at most 36,000 characters of retrieved context; every claim must cite one of the retrieved functions, and weak evidence produces an abstention instead of a guess.

---

## Static analysis engine

All of this runs on the stored snapshot with no model calls, so it is fast, free and repeatable.

- **X-ray** (`app/analysis.py`, `app/xray_multi.py`): signature, complexity, I/O, SQL statements, raised and handled errors, timeouts and dependencies, with each architecture claim marked *Agrees*, *Code only* or *AI only*.
- **Dependency detection:** a documented lexicon of common clients plus local dataflow (parameter annotations, local bindings, `self.<attr>` assignments) and per-ecosystem imports such as `pg`, `ioredis`, `go-redis` and `@aws-sdk/client-s3`.
- **Framework wiring** (`app/orm.py`): SQLAlchemy, SQLModel and Django models mapped to tables, Celery `.delay()` task brokers and FastAPI `Depends(...)` injection, which a plain call graph cannot see.
- **Impact analysis** (`app/simulation.py`): four scenarios (outage, slowdown, breaking change, bad data) traced outward through resolved callers. Each step gets a verdict: *propagates*, *converted* to an HTTP error, *contained* by a fallback, *queued* for later, *after response*, *gate only* or *partly guarded*. The result reports impact and confidence levels, user-facing endpoints, partial writes and blind spots.
- **Playbooks** (`app/insights.py`): runbooks for every dependency outage and error signal, cached per snapshot and downloadable as Markdown.
- **Measured accuracy:** on a real FastAPI + SQLAlchemy + Celery repository, scored against a hand-written answer key, the third run found **34 of 34** expected functions with **0 false positives** and **0 wrong verdicts**. See the [evaluation](docs/evaluation/fastapi-backend-starter-kit/).

---

## AI providers

| Provider | Annotation and answer model | Embedding model | Dimensions |
| :--- | :--- | :--- | :---: |
| **Google Gemini** (default) | `gemini-3.5-flash-lite`, with `gemini-3.1-flash-lite` as a question fallback | `gemini-embedding-001` | 768 or 1536 |
| **OpenAI** | `gpt-4o-mini` | `text-embedding-3-small` | 1536 |
| **Offline** | Static English summaries | Deterministic token-hash vectors | 1536 |

- Gemini is called with **structured JSON output**, and every response is validated again with Pydantic. A malformed batch falls back to one call per function; a quota error stops at once instead of burning more quota on retries.
- Request pacing uses rolling per-model windows (10 generation and 100 embedding requests per minute by default) with bounded parallelism.
- Provider priority: `GEMINI_API_KEY` (or `GOOGLE_API_KEY`), then `OPENAI_API_KEY`, then offline. The offline mode is always labelled in the UI.

---

## Data model

Everything lives in a dedicated `assistant` schema with **6 versioned migrations** and **11 tables**:

| Table | Purpose |
| :--- | :--- |
| `annotation_profiles` | Provider, model, dimensions, prompt and parser provenance |
| `repositories` | Project identity, owner (or shared), active annotation profile |
| `repository_files` | ORM models, config and source records the map needs |
| `code_units` | Exact source and hashes, three annotation texts and three vectors per function |
| `ingestion_runs` | Status, timings, counts and errors for every ingestion |
| `users`, `sessions` | Accounts and hashed session tokens |
| `password_resets`, `oauth_states` | Single-use reset tokens and Google sign-in state |
| `rate_limits` | Per-IP hourly counters for public mode (IPs stored hashed) |
| `schema_migrations` | Applied schema versions |

Each lens has two **partial HNSW indexes** (`vector_cosine_ops`), one for 768-dimension and one for 1536-dimension records. Gemini and OpenAI indexes therefore coexist without padding, truncating or deleting old vectors. The application connects as a role that is **not a superuser**.

---

## Accounts and security

**Accounts**
- Email/password sign-up and two shared demo accounts. Projects a user uploads or imports are private to that account; shared projects are visible to everyone.
- Passwords are hashed with **scrypt** (N = 2^14, r = 8, p = 1, 16-byte salt) and compared in constant time.
- Sessions are **256-bit random tokens** in an `HttpOnly`, `SameSite=Lax` cookie (`Secure` on HTTPS); only their SHA-256 is stored, so a database leak cannot be replayed as a login.
- **Password reset:** 256-bit single-use tokens that expire after 30 minutes, the same reply whether or not an account exists, per-IP rate limits, and every other session signed out on reset. Mail goes through any SMTP provider or Resend.
- **Google sign-in:** OpenID Connect authorization-code flow with a one-time `state` and `nonce` (10 minutes), checking audience, issuer, expiry, nonce and `email_verified`.
- **Deletion:** users can delete a project, or their whole account with every private project and its files.
- **Privacy Policy and Terms of Service** pages are rendered server-side from what the code actually collects and keeps.

**Application security**
- **Same-origin guard:** cross-origin browser requests are rejected before their bodies are read or any provider is called, and state-changing requests must be JSON.
- **Strict Content-Security-Policy** with `script-src 'self'` (no inline scripts), `frame-ancestors 'none'`, `object-src 'none'` and `base-uri 'none'`, plus `nosniff`, `Referrer-Policy: no-referrer`, HSTS on HTTPS and `no-store` on API responses.
- **No HTML injection:** code, model output, questions and paths are rendered with `textContent` and DOM nodes only.
- **Safe GitHub import:** only `codeload.github.com` tarballs are fetched, with no redirects (no SSRF), a streaming size cap and member-by-member reading (never `extractall`).
- **Secret filtering:** `.env`, key, credential and password files and secret-looking content are skipped during ingestion.
- API keys are server-side only and never returned by any endpoint.

---

## Local and public modes

| | Local (`DEPLOY_MODE=local`, default) | Public (`DEPLOY_MODE=public`) |
| :--- | :--- | :--- |
| Audience | One trusted user on `127.0.0.1` | Anyone on the internet |
| Sign-in | Off unless `REQUIRE_LOGIN=true` | On by default |
| Add code | Local folder, upload, GitHub URL | Upload and GitHub URL only; server folders blocked |
| Size limit | 2,000 functions per project | 50 functions per import or upload |
| Rate limits | None | Per IP per hour: 4 imports / 40 questions on the shared key, 20 / 200 with a visitor's own key |
| AI key | Server `.env` | Server key, or a visitor's own Gemini key kept in `sessionStorage` and sent per request in an `X-Gemini-Key` header, never stored or logged |
| Stored projects | Unlimited | Newest 40 projects per account kept; shared projects never removed |

Public mode is built for serverless hosting: Gemini annotates 10 functions per request so a 50-function import fits inside a 300-second function, and the files the map needs are stored in the database rather than on disk. See [Deploying to Vercel](docs/deployment.md).

---

## Testing and quality

- **278 pytest tests** across unit and PostgreSQL integration suites: parsing for every language, routing, retrieval, ingestion atomicity, the Gemini and OpenAI providers (with fakes), static analysis, impact analysis, uploads, security guards, public mode, accounts, password reset and Google sign-in.
- **27 real-Chrome browser checks** with Playwright: type scale, layout, themes, routing, citations, inspector tabs, keyboard use, deep links and more.
- **Impact analysis evaluation** against a hand-written answer key on a real repository (34 / 34 found, 0 false positives).
- **ruff** lint and **GitHub Actions CI** on every push and pull request.
- **Size:** about 8,900 lines of Python across 28 application modules, 3,100 lines of JavaScript and 3,300 lines of tests.

---

## Project structure

```text
app/
  main.py               FastAPI app: API, dashboard, middleware, security headers
  agents/               ingestion, intent routing and question answering pipelines
  parsing.py            Python ast extraction and repository walker
  languages.py          tree-sitter extraction for 11 languages, doc/config sections, secret filters
  llm.py                Gemini, OpenAI and offline providers: annotation, routing, embedding, answers
  retrieval.py          single-lens pgvector search with profile isolation
  analysis.py           static X-ray and dependency lexicon (Python)
  xray_multi.py         static X-ray for the other languages
  orm.py                ORM models, Celery tasks and Depends(...) wiring
  insights.py           dependency graph, summary card and playbooks
  simulation.py         static impact analysis
  github_import.py      safe public GitHub import
  uploads.py            bounded browser uploads
  auth.py               accounts and sessions
  account_recovery.py   password reset and Google sign-in
  mailer.py             SMTP and Resend email
  public.py             public mode: visitor keys, rate limits, caps
  legal.py              Privacy Policy and Terms pages
  db.py                 versioned schema, indexes and inspection
  static/               dashboard: HTML, vanilla JS, SVG graph, compiled CSS, fonts
assets/                 Tailwind CSS source
docs/                   guides, screenshots, verification records, evaluation
sample_repo/            polyglot demo shop used by the demo and the tests
scripts/                PostgreSQL install, CSS build, browser checks, verification
tests/                  unit and integration tests
run.sh                  single entry point for every task
```

---

## Getting started

The quickest way to try CodePrism is the [live demo](https://codeprism-drab.vercel.app). To run it on your own machine:

> **Requirements:** macOS or Linux, Python 3.12 and [uv](https://docs.astral.sh/uv/).

```sh
git clone https://github.com/Swe-9/CodePrism.git
cd CodePrism
cp .env.example .env    # optional: add GEMINI_API_KEY for live answers
./run.sh setup          # locked Python dependencies + local PostgreSQL 18 and pgvector, create the schema
./run.sh demo           # index the bundled sample_repo and verify the stored records
./run.sh start          # http://127.0.0.1:8000  (API docs at /docs)
```

`setup` downloads PostgreSQL and pgvector into `.runtime/` and keeps the database in `.data/`; both folders are git-ignored. Without a key, the app runs in offline mode.

To turn on accounts locally, start it with `REQUIRE_LOGIN=true ./run.sh start` and sign in with a demo account:

| Account | Email | Password |
| :--- | :--- | :--- |
| Demo User | `demo@codeprism.dev` | `codeprism-demo` |
| Demo Reviewer | `reviewer@codeprism.dev` | `codeprism-review` |

> A local install without sign-in is a single-user tool: keep it bound to `127.0.0.1`. Use public mode for anything reachable from the internet.

---

## Configuration

All settings are typed and validated by pydantic-settings; environment variables override `.env`. [`.env.example`](.env.example) documents every option with its default.

| Variable | Purpose |
| :--- | :--- |
| `GEMINI_API_KEY` / `OPENAI_API_KEY` | AI provider keys (both optional; offline mode without them) |
| `GEMINI_CHAT_MODEL`, `GEMINI_EMBEDDING_DIMENSIONS` | Model choice and 768 or 1536 dimensions |
| `DATABASE_URL` | External Postgres with pgvector; blank uses the bundled local server |
| `DEPLOY_MODE` | `local` or `public` |
| `REQUIRE_LOGIN` | `auto`, `true` or `false` |
| `EMAIL_FROM`, `SMTP_HOST` or `RESEND_API_KEY` | Enables password-reset email |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | Enables Google sign-in |
| `PUBLIC_BASE_URL` | Public address used in emails and the Google redirect |
| `LEGAL_ENTITY`, `LEGAL_CONTACT_EMAIL`, `LEGAL_ADDRESS`, `LEGAL_JURISDICTION` | Operator details on the legal pages |
| `MAX_REPOSITORY_UNITS`, `MAX_UPLOAD_BYTES`, `INGESTION_CONCURRENCY` | Ingestion limits |

---

## Commands

```text
./run.sh setup                 Install dependencies and PostgreSQL, create the schema
./run.sh start                 Run the dashboard on http://127.0.0.1:8000
./run.sh demo                  Index sample_repo and verify the stored records
./run.sh ingest PATH --name N  Index a local repository (--force to re-annotate)
./run.sh ask "QUESTION" --repo N [--perspective behavior|errors|architecture]
./run.sh inspect --repo N --qualname F   Show one stored function and its annotations
./run.sh stats                 Server, provider and project counts
./run.sh test -q               Unit and PostgreSQL integration tests
./run.sh browser-test --url U  Real-Chrome UI checks (needs an offline server)
./run.sh gemini-demo           Live Gemini check: re-index sample_repo and ask 3 questions
./run.sh build-css             Rebuild app/static/app.css from assets/input.css
./run.sh start-db | stop-db | status-db | backup-db
```

---

## Documentation

| Guide | Contents |
| :--- | :--- |
| [Using the dashboard](docs/features.md) | Ask, Code, Map, impact analysis, playbooks, X-ray, deep links, settings |
| [Adding code](docs/ingestion.md) | GitHub URLs, local folders, uploads, safety filters, the sample repository and CLI |
| [Configuration](docs/configuration.md) | Gemini and OpenAI keys, models, rate limits, offline mode, privacy |
| [Architecture](docs/architecture.md) | Ingestion pipeline, storage schema, retrieval, supported languages |
| [Accounts](docs/accounts.md) | Sign-in, password reset, Google sign-in, deletion, legal pages |
| [HTTP API](docs/api.md) | All endpoints, with examples |
| [Development](docs/development.md) | Tests, browser checks, CSS build, database operations |
| [Deploying to Vercel](docs/deployment.md) | Vercel + Postgres, public mode, visitor keys, limits |
| [Impact analysis evaluation](docs/evaluation/fastapi-backend-starter-kit/) | Scored against a hand-written answer key on a real FastAPI repository |

---

## Status and limitations

- **Static analysis is best effort.** Dynamic dispatch, dependency injection by string and code outside the index are not followed, and impact levels use uncalibrated weights.
- **Ingestion is synchronous.** Public mode caps imports at 50 functions to fit serverless time limits; larger repositories need a local install or durable background jobs.
- **Optional services need credentials.** Password-reset email and Google sign-in turn on once their settings are added; the legal pages need operator details and a legal review before a public launch.
- **Gemini's free tier** may use submitted content to improve Google's products, so use a paid key for confidential code.

The full list is in [Development → Roadmap](docs/development.md#roadmap).

---

## Author

<div align="center">

CodePrism is designed and built by **Sweta Singh**.

[![LinkedIn](https://img.shields.io/badge/Connect_on_LinkedIn-0a66c2?style=for-the-badge&logo=linkedin&logoColor=white)](https://www.linkedin.com/in/sweta-singh-2956b1168/)

</div>

---

## License

<sub>Copyright © 2026 Sweta Singh. All rights reserved. This repository is published for viewing only. No permission is granted to use, copy, modify or distribute the code without the author's written consent.</sub>
