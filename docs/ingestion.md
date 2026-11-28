# Adding code

## Public GitHub repository URL

There are several one-click ways in:

- the **From GitHub** button in the title bar
- the **Or import any public GitHub repository** box on the Ask page, and the **Add a public GitHub repository** box under Browse code
- **Add code → GitHub URL**
- pasting a GitHub link anywhere on the page (outside a text box), or dragging a link from the browser onto the dashboard
- a link such as `http://127.0.0.1:8000/#github=https://github.com/owner/repo` or `http://127.0.0.1:8000/?repo_url=https://github.com/owner/repo`, which opens the import with the preview already loaded. This makes it easy to wire up a bookmarklet or a link from a README.

A preview loads automatically as soon as a URL is pasted or submitted. You can paste the URL of **any open repository page**. These all import that repository:

- the code view, a README `?tab=…`/`#readme` link, or an issues, pull request, actions, wiki, releases or branches page
- a `/releases/tag/<tag>` or `/commit/<sha>` URL, which imports that exact tag or commit
- an SSH clone URL (`git@github.com:owner/repo.git`, read over public HTTPS)
- a `/tree/<branch>/<folder>` or `/blob/<branch>/<file>` URL, which imports that folder

The accepted formats are:

- `https://github.com/owner/repo`
- `owner/repo`
- a `.git` URL
- a `/tree/<branch>/<folder>` URL, to import part of a large repository

Pasting a GitHub URL into the local-folder field also switches to this tab. **Check repository** first downloads the archive and shows the file and function counts, the commit and an estimated annotation time. Nothing is sent to the AI provider until you click **Import N functions**, and the import is pinned to the commit you previewed.

- **Public repositories only.** Only `https://codeload.github.com` tarballs are fetched. Redirects are not followed, no credentials are used, and nothing is cloned or executed.
- **Safe extraction.** The archive is size-capped while streaming (`GITHUB_MAX_ARCHIVE_BYTES`, default 60 MB) and read member by member. Only regular files in a [supported language](architecture.md#languages) (code, docs and config) under safe relative paths are written. Links, devices, traversal paths, hidden folders, dependency folders, binaries and secret-looking files are skipped. Tests, docs and examples are skipped unless you tick **Include tests**. Python 2 or otherwise unparsable files are skipped and reported, so they don't abort the import. Total accepted source is capped by `GITHUB_MAX_PYTHON_BYTES` (12 MB, all languages despite the name), and repository function/file limits still apply.
- **Snapshots.** Each project lives under `.data/uploads/github/<name>/current`, with the commit recorded in a hidden `.source.json`. Importing again updates the same project, so only changed functions are re-annotated; a failed import restores the previous files. The summary card shows the GitHub link and commit, plus **Re-import latest**.
- **Quota.** Large repositories can exhaust free-tier quota (about 6 s per function at 10 RPM). Prefer a `/tree/...` sub-folder URL. Set `GITHUB_IMPORT_ENABLED=false` to turn the feature off.

## Local folder

```sh
./run.sh ingest "/absolute/path/to/repo" --name my-service
./run.sh ingest "/absolute/path/to/repo" --name my-service --force
```

The CLI can index another local folder directly. HTTP local-path ingestion and reindexing are restricted to `INGEST_ROOT` or the private upload directory. `INGEST_ROOT=.` defaults to this project; change it deliberately if the UI must index another folder. Relative configuration/HTTP paths resolve from this project.

## Browser folder upload

Choose **Add code → Upload a folder**, then **drag and drop** a folder or source files onto the drop zone, or use **Choose folder…** / **Choose files…**. The selection line shows how many source/doc files are ready and how many binary, secret, lock, hidden or dependency files were skipped. Nothing is sent until you click **Add code** (and confirm sending source to the provider). The browser rejects non-UTF-8 source and sends validated relative paths with source text. Use local-path ingestion for other encodings.

- Up to 500 files and 8 MB of source/request data; individual source size and function/repository limits also apply.
- Server validates paths, file types, duplicates, byte limits and Python syntax. Traversal, absolute paths, hidden/build/dependency entries and archives are rejected. Case/Unicode aliases and file-vs-directory collisions are rejected **before any files are written**, including on case-insensitive macOS volumes.
- Each upload creates a **new isolated repository snapshot** with a unique suffix, stored privately under `.data/uploads/`; it never overwrites an arbitrary local folder.
- Selected upload source is retained locally, including after a failed ingestion, for retry/inspection. It is never served under `/static/`.
- Existing uploaded snapshots can be reindexed with `/api/reindex` after changing providers; uploading again creates another snapshot.

Ingestion is synchronous in this MVP. Progress is intentionally indeterminate, not a fake percentage. A disconnected/timed-out browser request does not cancel a server-side ingestion already running. Large deployments need durable jobs/progress/cancellation next.

## The sample repository and CLI

[`sample_repo/`](../sample_repo/) has **29 files and 132 indexed units**: 107 Python functions, plus a polyglot slice that talks to the same Redis/PostgreSQL/payments infrastructure:

- a TypeScript checkout BFF: `web/checkout.ts` and `web/pricing.ts`
- a Go edge gateway with rate limiting and health checks: `gateway/ratelimit.go`
- a Java/Spring ledger API: `ledger/.../LedgerService.java`
- a Rust tax engine: `pricing/src/tax.rs`
- an on-call runbook (`docs/RUNBOOK.md`) and a compose file (`deploy/docker-compose.yml`)

The Python modules mix:

- async and sync code, classes, dataclasses, enums and `match` state machines
- decorators, contextvars and nested closures
- FastAPI routes, Celery tasks and a Kafka consumer
- many backends: PostgreSQL (asyncpg and psycopg 3), Redis, SQLite, MongoDB, Elasticsearch, S3, SMTP, and HTTP gateways (httpx, requests, aiohttp)

The modules call each other, so the map has real cross-module call chains, for example `place_order → assess_order / create_order` and `reconcile_payments_task → reconcile_day`.

| Module | What it covers |
| --- | --- |
| `auth.py` | PostgreSQL accounts, PBKDF2 passwords, Redis sessions |
| `payments.py` | Payment ledger, HTTP gateway, refunds, idempotency |
| `orders.py` | Inventory/payment orchestration with compensation |
| `inventory.py` | Transactional reservations, Redis read cache |
| `notifications.py` | SMTP email and SMS gateway classes, retry-with-backoff decorator |
| `shipping.py` | Volumetric-weight pricing (Decimal), address validation, carrier label API |
| `analytics.py` | Streaming CSV import, aggregation, anomaly detection, SQLite report store |
| `webhooks.py` | HMAC signature checks, replay tolerance, dedup, event-handler registry |
| `utils/cache.py` | Thread-safe TTL/LRU cache, memoising decorator, token-bucket rate limiter |
| `cli/backup.py` | argparse CLI, `pg_dump` subprocess, retention pruning, S3 upload |
| `api/routes.py` | FastAPI routes composing auth, fraud, orders and refunds; health check for PostgreSQL and Redis |
| `billing/invoices.py` | Decimal tax totals, invoice transaction, S3 archive, email delivery |
| `billing/subscriptions.py` | Proration, `match` state machine, Redis renewal lock, gateway charge |
| `events/order_events.py` | Kafka consumer, Redis dedup, retries, dead-letter topic |
| `fraud/risk.py` | Rule signals, Redis velocity counter (fails open), PostgreSQL review queue |
| `search/indexer.py` | Elasticsearch bulk reindex from PostgreSQL, degraded search |
| `storage/documents.py` | S3 presigned POST, MongoDB metadata |
| `workers/tasks.py` | Celery tasks with autoretry/backoff, nightly beat schedule |
| `geo/geocoding.py` | aiohttp geocoder with TTL cache and token bucket, haversine distance |
| `admin/audit.py` | Audit log with contextvars and an `@audited` decorator |
| `reconciliation.py` | Sync psycopg 3 and httpx ledger-vs-settlement reconciliation |

They contain realistic validation, HTTP statuses, timeouts, retries, idempotency and compensation branches.

These are **illustrative indexing fixtures**, not production microservices. Their external dependencies need not be installed: ingestion never imports them, and no payment service is deployed.

```sh
./run.sh ask "Where is HTTP 402 Payment declined handled?" --repo sample_repo
./run.sh ask "Which functions use Redis cache?" --repo sample_repo --perspective architecture
./run.sh inspect --repo sample_repo --qualname charge_order
./run.sh inspect --repo sample_repo --qualname charge_order --include-vectors
./run.sh stats
```

[`scripts/inspect_annotations.sql`](../scripts/inspect_annotations.sql) contains read-only SQL inspection queries. The API returns previews by default and full vectors on request. Offline hash vectors are sparse, so the first-five-component preview may be zeros; the ingestion report includes norms and nonzero previews instead.
