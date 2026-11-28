# Deploying to Vercel

The live site runs on **Vercel** (Python/FastAPI on Fluid compute) with a **Neon** Postgres database (pgvector) created through the Vercel Marketplace, both in Singapore.

Live: **https://codeprism-drab.vercel.app** (deploys automatically from `main` on GitHub)

## How the public site behaves

`DEPLOY_MODE=public` turns a single-user local app into a site anyone can use:

| | Local (`DEPLOY_MODE=local`, default) | Public (`DEPLOY_MODE=public`) |
| --- | --- | --- |
| AI key | `.env` | Server key by default. Visitors can paste their own key under **Settings → API key (optional)**. |
| Add code | Local folder, upload, GitHub URL | Upload and GitHub URL only. Server folders are blocked. |
| Size limit | `MAX_REPOSITORY_UNITS` (2000) | **50 functions** per import or upload (`PUBLIC_MAX_FUNCTIONS`) |
| Rate limits | None | Per visitor IP, per hour: 4 imports / 40 questions with the shared key, 20 / 200 with their own key |
| Re-index | Available | Disabled. Re-import from GitHub instead. |
| Stored projects | Unlimited | Newest 40 visitor projects kept; `sample_repo` is never removed |

### The optional visitor API key

- Kept in the browser's **sessionStorage** only: it is gone when the tab closes and is never written to `localStorage` or a cookie.
- Sent only to this site's own `/api` over HTTPS, in an `X-Gemini-Key` header. It is used for that request and never stored, logged or returned. The server caches one client per key **hash**.
- Validated before use (`AIza` + 35 characters). An invalid key returns a clear 400. A rejected key returns an error and never silently falls back to the server key.

### Quota handling

When Gemini returns 429, the API responds with HTTP 429 and a friendly message:

- **Shared key:** "wait a minute, or paste your own free Gemini key". The Settings panel opens automatically.
- **Visitor's own key:** "wait a minute and try again".

## Why it fits Vercel's limits

| Constraint | How the app handles it |
| --- | --- |
| No local PostgreSQL | `DATABASE_URL` points at Neon (pgvector 0.8.7). The schema migrates itself on start. |
| Read-only filesystem; `/tmp` does not persist | Uploads and GitHub snapshots are written under `DATA_DIR=/tmp/...` only while ingesting. ORM models, config files and the GitHub source record are stored in the database (`assistant.repository_files`, schema v4), so the map, summary and impact analysis work on any instance. |
| 300 s function limit (Hobby) | Gemini annotates **10 functions per request** (batched, validated per unit, falling back to one call per unit if a batch is malformed), plus the 50-function cap. A 19-function GitHub import took **15 s** on the live site. |
| Several instances | Rate limits live in PostgreSQL (`assistant.rate_limits`), not in memory. |
| TLS ends at Vercel's proxy | The same-origin check trusts `X-Forwarded-Proto` only in public mode. |

## Configuration

Set in **Vercel → Project → Settings → Environment Variables**, never in the repository:

| Variable | Value |
| --- | --- |
| `DATABASE_URL` | Added automatically by the Neon integration (pooled URL) |
| `GEMINI_API_KEY` | The server's shared key |
| `DEPLOY_MODE` | `public` |
| `PUBLIC_HOSTS` | `*.vercel.app` (add a custom domain here if you set one up) |
| `DATA_DIR` | `/tmp/codeprism` |
| `INGEST_ROOT` | `/tmp/codeprism/none` (server folders are disabled anyway) |
| `GEMINI_CHAT_MODEL` | `gemini-3.5-flash-lite` |
| `GEMINI_EMBEDDING_DIMENSIONS` | `768` |

Optional tuning: `PUBLIC_MAX_FUNCTIONS`, `PUBLIC_IMPORTS_PER_HOUR`, `PUBLIC_QUESTIONS_PER_HOUR`, `OWN_KEY_IMPORTS_PER_HOUR`, `OWN_KEY_QUESTIONS_PER_HOUR`, `PUBLIC_MAX_REPOSITORIES`.

[`vercel.json`](../vercel.json) sets the FastAPI preset, the `sin1` (Singapore) region next to the database, a 300 s duration, and excludes tests, docs and scripts from the function bundle. [`pyproject.toml`](../pyproject.toml) sets the entrypoint (`app.main:app`). Dependencies install from `uv.lock`.

## Deploying

The GitHub repository is connected to the Vercel project (**Project → Settings → Git**). **Every push to `main` deploys to production automatically**, and pull requests get preview deployments. To deploy manually from this folder instead:

```sh
vercel deploy --prod
```

### Seeding the demo project

Large projects are indexed from a local machine, which has no time limit, straight into the hosted database. `sample_repo` was seeded this way:

```sh
vercel env pull .env.neon --environment production    # git-ignored
DATABASE_URL="$(grep '^DATABASE_URL_UNPOOLED=' .env.neon | cut -d= -f2- | tr -d '\"')" \
GEMINI_EMBEDDING_DIMENSIONS=768 ./run.sh ingest sample_repo --name sample_repo
```

Use the **unpooled** URL for migrations and long ingestions, because they hold advisory locks. The app itself uses the pooled `DATABASE_URL`.

## Costs and limits

All on free tiers:

- **Vercel Hobby:** 300 s per request.
- **Neon Free:** 0.5 GB storage; compute pauses when idle, so the first request after a pause takes about a second longer.
- **Gemini free tier:** per-project request quotas, shared by every visitor who uses the server key. Google may use free-tier content to improve its products, so the site is not suitable for private code.

Sign-in is on in public mode. Projects a user imports or uploads are private to their account; the shared demo projects are visible to everyone, and the two demo accounts are shared, so anything imported while signed in as a demo user is visible to other demo visitors.
