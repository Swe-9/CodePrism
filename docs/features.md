# Using the dashboard

The dashboard opens in a simple everyday mode with two panes side by side. Ask questions on the left; the code viewer is on the right.

- **Ask:** type a plain-English question and press **Ask** (or ⌘/Ctrl+Enter). **Focus on** can stay at *Automatic*, or you can pick *What it does*, *What can go wrong*, or *What it connects to*. Example questions and a **Recent** list are one click away.
- **Ask needs a matching index.** Each project is indexed with one AI profile (Gemini, OpenAI or offline demo). If the running server uses a different one, for example a Gemini-indexed project opened on an offline server, **Ask** is disabled and a yellow box offers **Re-index now**. Browse code, Map, Playbooks, X-ray and Impact analysis still work, because they read stored code and need no AI call.
- **Answers that cite code:** each sentence links (C1, C2…) to the function it came from. When the evidence is weak, the dashboard says it couldn't find a clear answer rather than guessing.
- **Code viewer:** shows the exact indexed code with line numbers, plus the three stored summaries. Click a line number to copy `file:line`. **Copy location** and **Copy code** are in the header.
- **Browse code:** starts with the project's **code summary card**, then lists every indexed function grouped by file with per-file counts, plus a search box.
- **Map:** an interactive dependency and architecture graph (see below). Click **Redis**, a table like **payments**, or any function to highlight everything connected to it, then **Analyze impact** (static) of an outage, slowdown, breaking change or bad data to see the cascading error chain, an impact level, a confidence level and what the analysis can't see. On a phone the page scrolls to the result automatically.
- **Playbooks:** failure and incident playbooks generated automatically for every dependency and error signal (see below).
- **X-ray and Compare views tabs:** appear in the code viewer for every function (see below).
- **Add code:** index a folder on this computer (try `sample_repo`), upload a folder, or paste a **public GitHub URL**. Every supported language is indexed (see [Languages](architecture.md#languages)).
- **Copy link / Share:** deep links you can paste into Slack, a PR or a doc (see below).
- **Day / Night switch:** in the title bar. Your choice is remembered, and the first visit follows the OS setting. Both themes use a neutral palette; every text colour passes WCAG AA contrast (4.5:1 or better) on the backgrounds it sits on.
- **Look and feel:**
  - **One-row title bar** on wide screens. Secondary actions turn into icons on mid-width screens so the bar stays on one row; on phones it becomes a compact two-row bar with full-width view tabs.
  - **Cards** use soft shadows and coloured top accents (answer, summary card) or side accents (playbook severity, impact level).
  - **Motion is subtle:** answers, playbooks and dialogs fade in, the tab underline slides, buttons press, and list rows show a chevron on hover. All of it is switched off when the OS asks for reduced motion.
  - **Controls:** custom select chevrons, thin themed scrollbars, sticky file headers in Browse code, filter chips that light up when on, a joined zoom control on the map, and a centred, illustrated empty state in the code viewer.
- **Type scale:** follows standard UI sizes: 16 px body, 17 px answers/summaries and question box, 15 px buttons/tabs/inputs and code, 18 px section titles, 22 px question heading, and nothing smaller than 13 px for body text and captions (the status bar and labels are 13 px; uppercase eyebrow labels such as severity badges are 11 px). Buttons and inputs are 38 px tall. All sizes are rem-based, so the text-size setting and browser zoom scale everything together.
- **Settings (sliders icon):** text size (14–20 px, default 16 px), side-by-side or stacked layout, line wrap, line numbers, reset pane sizes. Drag the divider between the panes to resize them (double-click it, or use the arrow keys, to reset or adjust).
- **Developer mode (in Settings, off by default):** adds `top_k`, **Copy cURL**, routing details (searched vector column, routing signal, timing), similarity scores, **Vectors** (norm/min/max/preview and copy), **JSON** (selection or last API response), a request **Log**, profile/schema info in the status bar, the API docs link and keyboard shortcuts (`j`/`k` results, `1`–`9` tabs, `/` focus, ⌘/Ctrl+\ layout).
- **Responsive:** below 900 px the panes stack. Checked at 1440 px and 390 px. No external fonts, CDN, analytics or third-party requests.

Preferences and recent questions are stored only in this browser's `localStorage` and are never sent to the server.

Previews: [home](images/codeprism/home-dark.png) · [cited answer](images/codeprism/answer-dark.png) · [map with impact analysis](images/codeprism/map-dark.png) · [X-ray](images/codeprism/xray-dark.png) · [playbooks](images/codeprism/playbooks-dark.png) · [sign-in](images/codeprism/signin-dark.png).

## Map: dependency and architecture graph

**Map** draws every function, service/datastore and SQL table in the project. The graph is built from two sources: the stored **architecture annotations** (the *What it connects to* text) and a static AST read of each function's exact source.

- **Click a service or table** (for example *Redis* or *payments*) and every function that uses it directly is highlighted. Functions that reach it only through resolved calls are highlighted more faintly. The side panel lists each function with its line numbers, SQL operations and the annotation sentence that names the dependency. Click a name to open its X-ray. **Incident playbook** opens that service's outage runbook.
- **Counts are code only.** "N functions use Redis" counts functions. README, compose and config sections that merely *name* a service are linked on the map but not counted. A service named only in docs shows as **docs only** on the summary card.
- **Click a function** to see the services and tables it touches, what it calls, what calls it, and what reaches it.
- **Edge styles show provenance.** Green means the code and the AI annotation agree. Grey means code only. Dashed orange means the AI annotation names a link the code does not show; turn these off with **AI-only links**. A red edge marks a contradiction (the annotation says a service is *not* used, but the code uses it). Negated mentions ("no Redis operations are visible") and context-only mentions ("the module context mentions Redis") never create edges.
- **Controls:** search box (with suggestions), Calls/Tables filters, zoom, Fit, Expand. Drag to pan, scroll to zoom, drag a node to move it, Esc to clear. Function colour shows the module.
- **Layout:** deterministic force layout in SVG (`app/static/graph.js`), with no external libraries or CDN.

Dependency detection uses import resolution, parameter type annotations, `self.x` initialiser bindings, module-level clients (for example `celery_app = Celery(...)`), SQL statements in strings and a documented lexicon (PostgreSQL, Redis, SQLite, MongoDB, Elasticsearch, Kafka, Celery/RQ/Dramatiq, S3, SMTP and mail libraries, HTTP and named service clients). ORM code (SQLAlchemy, SQLModel, Django ORM, Tortoise, Peewee and others) appears as one database node named after its real engine, for example **PostgreSQL (via ORM)**, and ORM models appear as tables. Call edges resolve local, imported, `self.method`, type-annotated `obj.method`, module-instance (`user_crud.create`), `Depends(fn)` and `task.delay()` calls. This is **best-effort static evidence**, not a runtime trace. Dynamic dispatch, dependency injection by string, and code outside the index are not followed.

## Impact analysis (static): what breaks if this fails or changes

Click any **service** (Redis, PostgreSQL, the payment gateway, S3...), **database table** or **function** on the map, pick a scenario, and press **Analyze impact**. This is **static analysis of the indexed code: nothing is executed or injected**, so read it as "where to look first, with evidence", not as a test result.

| Scenario | Service | Table | Function |
| --- | --- | --- | --- |
| Outage | Down / unreachable | Unavailable / locked | Throws an error |
| Slowdown | Very slow | Slow / blocked queries | Very slow |
| Breaking change | API contract changes | Column renamed / dropped | Signature / return changes |
| Bad data | Returns bad data | Rows have bad values | Returns wrong data |

**How it works:** `POST /api/repos/{repo}/simulate` makes no AI call and is instant.

1. **Finds the direct dependents:**
   - functions whose stored **architecture text** names the target (negated or context-only mentions don't count)
   - functions whose **raw source** really uses it: calls, SQL strings and identifiers count; comments, imports and type hints don't
   - the static graph edges (a datastore outage also breaks every table stored in it)
2. **Walks callers outward** through resolved calls, up to 6 hops. Each caller's own code decides the outcome:
   - **Propagates:** no handler around the call
   - **Converted:** turned into an HTTP error, which then travels up the chain
   - **Contained:** a fallback stops it
   - **Queued:** the caller only enqueues a background job (`task.delay()`), so it returns success and the job fails later. The task's retry policy is read from its decorator (`autoretry_for`, `max_retries`, `retry_backoff`, tenacity `@retry`), and the result says whether a short outage can recover.
   - **After response:** the work is handed to FastAPI/Starlette `BackgroundTasks.add_task`, `asyncio.create_task`, `run_in_executor` or `executor.submit`. The request still returns success and the failure happens afterwards. Routes that call a helper which only schedules the work are marked the same way.
   - **Gate only:** for breaking-change and bad-data scenarios, a handler that injects the dependency (`user = Depends(get_current_user)`) but never reads the value. It fails only if the dependency raises; changed fields never reach its code. For outages it still propagates, because the framework resolves the dependency on every request.
   - **Partly guarded:** a nearby check (breaking-change and bad-data scenarios)
3. **Pulls each affected function's stored *What can go wrong* and *What it does* annotations**, plus its safeguards (idempotency keys, locks, retries, fallbacks).

**What you get:**
- **Impact: low / medium / high / unknown.** Deliberately coarse: the factors behind it (entry points reached, share of code hit, unhandled sites, payments/auth/orders/data-write paths, cascade depth, missing timeouts, minus fallbacks and safeguards) use **uncalibrated weights**, so no 0-100 number is shown. The internal sum is still returned by the API as `risk.heuristic_score`, for anyone who wants to calibrate it against real incidents; the factors are listed as raising or lowering the level.
- **Confidence: low / medium / high, with a reason.** This says how much of the picture the code actually revealed:
  - **High:** every step is backed by code and the call chain is fully visible
  - **Medium:** some chains stop at functions with no visible callers, or part of the chain is less precisely analysed (non-Python, or not analysable)
  - **Low:** no callers are visible at all, docs/config say the target is used but no code using it was recognised, or several gaps combine (a cut-off traversal, many annotation-only matches, dynamic dispatch)
- **What this analysis can't see**, listed with the functions involved:
  - **No visible callers:** the impact becomes **unknown**, never "low". Example: `charge_order` and `TaxTable.tax_cents` in the sample.
  - **Used per docs/config, but not recognised in code:** also **unknown**, never "low". This is what a library the lexicon does not know looks like.
  - **Chains that dead-end** at functions nothing visibly calls
  - **Matches backed only by the AI annotation**, which should be verified
  - **Dynamic dispatch** (registries, `getattr`, reflection)
  - **Lighter analysis** for non-Python steps
  - **Framework error handlers** that may still catch "unhandled" errors
  - **The traversal depth limit**
  - **Generic targets** such as "HTTP client"
- **What users will notice**, the **cascading error chains** as a timeline, every affected function with its annotations and safeguards, **recommended hardening** with exact locations, and **docs and config** that mention the target (listed separately).
- **Framework wiring it follows:** SQLAlchemy/SQLModel/Django-style ORM sessions (the database), ORM models as tables (`__tablename__`, `Table("x")`, including `crud = CRUDBase(User)` helpers), FastAPI `Depends(...)` / `Security(...)` injection as call edges, Celery/RQ/Dramatiq `.delay()` / `.apply_async()` enqueues (and the broker from `broker_url = "redis://..."`), mail libraries such as `fastapi_mail`, and `FastAPI(lifespan=...)` startup hooks ("the app will not start").
- **Work that runs later is not a 500:** queued jobs and background tasks are counted as **Silent** (hover the tile for the explanation), because the user gets a success response and is never told about the failure. Writes committed before a failing call are reported as **partial writes**.
- **`Depends(...)` only counts where the framework resolves it:** in a route, or in a dependency of one. A function that has a `Depends(get_db)` default but is called directly with an argument (`grant_role(email, role, db)`) does not run `get_db`, so it is not listed.
- **On the map:** everything outside the blast radius is dimmed, and the failure animates outward hop by hop (red = propagates, amber = converted, green = contained, dashed amber = queued or after response; all of them are in the legend).
- **Copy report** (Markdown via `/simulate.md`, including confidence and blind spots), **Copy link** (`#...&simulate=res:redis&scenario=outage` re-runs it), and a scenario switcher. You can also start it from **Analyze impact** in any X-ray tab or dependency playbook.

**Example on the sample (Gemini index):**
- **Redis outage:** impact **high**, confidence **medium** (many matches rely only on AI annotations). It hits 19 functions directly and 6 more through calls and reaches 10 entry points. A typical chain is `Redis → get_current_user (converted to 503) → delete_order / place_order → HTTP DELETE /orders/{order_id}, HTTP POST /orders`.
- **`get_current_user` outage:** confidence **high**, because the whole chain is visible.
- **`charge_order` outage:** **unknown / low confidence**, because nothing in the index calls it.

**Checked once on a real repository, against an answer key written first.** On [shiningflash/fastapi-backend-starter-kit](https://github.com/shiningflash/fastapi-backend-starter-kit), a FastAPI + SQLAlchemy + Celery/Redis + SMTP service the tool had never seen, the first run found 4 of 34 expected affected functions. For PostgreSQL, Redis and SMTP outages it said **"low impact, high confidence" while finding nothing.** After fixing the general causes (listed above), the second run found 34 of 34, with 1 false positive and 1 wrong verdict. After handling background tasks, unused `Depends(...)` and retry policies, the [third run](evaluation/fastapi-backend-starter-kit/run-3-scorecard.md) found **34 of 34 with no false positives and no wrong verdicts**. The answer key, raw output and all three scorecards are in [`docs/evaluation/fastapi-backend-starter-kit/`](evaluation/fastapi-backend-starter-kit/). This is one repository; the weights are still uncalibrated. Run it on code you know before trusting the levels. Weights and rules are in [`app/simulation.py`](../app/simulation.py).

## Code summary card

Every successful ingestion (local folder, upload, GitHub or re-index) returns a `code_summary`. It appears in the Add code dialog and at the top of **Browse code**. The card lists:

- size and the share of async code
- the services the project talks to (click one to open it on the map)
- tables with their SQL operations
- entry points (HTTP routes, CLI, Celery tasks, event handlers)
- the HTTP error statuses it raises (click one for its playbook)
- the most complex and most-called functions
- risks: external calls with no handler, network calls without a timeout, swallowed or broad exception handlers, and annotation/code contradictions

**Copy summary** produces a Slack-ready text block. The card needs **no AI call**: it reads the stored source and annotations, so it is instant and free and works in demo mode.

## Failure and incident playbooks

**Playbooks** generates two kinds of runbook from the indexed code. You can copy any playbook as Markdown or download all of them as one `.md` file.

- **Dependency outages** (one per service, for example *Redis unavailable or slow*). Each one covers:
  - a heuristic severity
  - the entry points affected
  - how you'll notice: the HTTP statuses the code maps failures to, unguarded call sites, log lines
  - what each function does when the dependency fails, with line numbers (converts to 503, swallows and falls back, re-raises, or has no handler)
  - existing safeguards (idempotency keys, locks, retries, graceful degradation)
  - a standard runbook for that kind of dependency, plus follow-up hardening (missing timeouts, broad handlers)
  - directly affected functions and those reached through calls
  - sentences from the stored *What can go wrong* annotations, labelled as AI-written
- **Error signals** (one per HTTP status or exception type). Each lists every place it is raised and the branch condition that triggers it (for example ``when `response.status_code == 402` ``), first checks, and the callers that can surface it.

Severity is a heuristic based on affected share, reachable entry points and unhandled call sites. Playbooks are generated from static analysis, so review them before relying on one in a real incident.

## X-ray inspector and side-by-side perspective diff

Click any function, from search results, Browse code, the map or a playbook, and the code viewer gains two tabs:

- **X-ray:**
  - the signature, complexity, entry points and decorators
  - an **AI annotation vs. code** table: each dependency, table, HTTP status and exception is marked *Agrees*, *Code only*, *AI only* or *Contradiction*, with the evidence lines
  - External I/O, with whether each call has a handler and a timeout
  - SQL, raises (with their trigger condition), handlers, guards, and timeouts/retries
  - resolved callers and callees
  - the **annotated source**, with per-line markers (I/O, SQL, Raise, Handles, Guard, Return, Timeout, Retry, Log). Click any `L42` tag to jump to that line.
- **Compare views:** the three stored perspectives side by side. Words unique to one view are highlighted, words shared by all three are underlined, and each pair shows its percentage of shared terms. A *What the code itself shows* panel flags annotation claims the code doesn't back up.

## Shareable deep links

The URL hash always reflects what you're looking at: project, view, the search question and focus, the selected function and tab, the focused map node, or the open playbook.

- **Copy link** (title bar) copies the current view.
- **Share search** (on an answer) re-runs that question when opened.
- **Share** (code viewer) copies a Slack-friendly label plus the link, for example `` `charge_order` (payments.py:16) ``.
- Map nodes and playbooks each have their own **Copy link**.

Functions are addressed by `repo + file + qualname` (resolved through `/api/resolve-unit`), not internal UUIDs, so links survive re-indexing. The hash is never sent to the server.

**Limitation:** links point at `127.0.0.1` on the machine that runs this app. They work for a teammate only if that person runs the same project indexed under the same name. There is still no hosted or authenticated deployment.

