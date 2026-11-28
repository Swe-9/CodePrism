# HTTP API

| Method | Endpoint | Purpose |
| --- | --- | --- |
| GET | `/` | Dashboard |
| GET | `/api/health` | Database versions, configured provider/model/profile; no OpenAI call |
| POST | `/api/ingest` | Local folder: `{"folder":"sample_repo","name":"sample_repo"}` |
| POST | `/api/ingest-upload` | Browser folder: `{"name":"service","files":[{"path":"x.py","content":"..."}]}` |
| POST | `/api/ingest-github` | Public GitHub URL: `{"url":"https://github.com/owner/repo","dry_run":true}` previews; then `{"url":…,"commit":"<sha from preview>"}` imports |
| POST | `/api/reindex` | Reindex an allowed stored folder: `{"repository":"sample_repo"}` |
| POST | `/api/ask` | Question, repository, optional perspective, `top_k` (1–8) |
| GET | `/api/stats` | Repositories, active profiles, record/vector counts |
| GET | `/api/code-units?repo=sample_repo` | Paginated functions (`limit` up to 200, `offset`) |
| GET | `/api/code-units/{id}` | Exact source and three annotations |
| GET | `/api/code-units/{id}?include_vectors=true` | Also return full vectors |
| GET | `/api/code-units/{id}/xray` | Static X-ray, annotation-vs-code grounding, perspective diff, callers/callees |
| GET | `/api/resolve-unit?repo=…&qualname=…&file=…` | Stable lookup used by share links |
| GET | `/api/repos/{repo}/graph` | Nodes (functions/services/tables) and edges with provenance |
| GET | `/api/repos/{repo}/summary` | Code summary card |
| GET | `/api/repos/{repo}/playbooks` · `/playbooks.md[?playbook=id]` | Failure/incident playbooks as JSON or Markdown |
| POST | `/api/repos/{repo}/simulate` · `/simulate.md` | `{"target":"res:redis"\|"table:payments"\|"<function id>","scenario":"outage"\|"latency"\|"schema_change"\|"bad_data"}`: static impact analysis (cascading chain, affected functions with errors/behavior annotations, impact level, confidence, blind spots, factors) |

```sh
curl -X POST http://127.0.0.1:8000/api/ask \
  -H 'Content-Type: application/json' \
  -d '{"question":"Which functions connect to Redis cache?","repository":"sample_repo"}'
```

OpenAPI docs: [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs). Application data is not HTTP-cached. The dashboard uses a self-only Content Security Policy; Swagger docs remain separate from that policy.

All POST/PUT/PATCH API requests require `Content-Type: application/json`. Browser requests with a foreign/opaque Origin or cross-origin Fetch Metadata are rejected before body processing. Same-origin dashboard/Swagger requests and JSON CLI clients without browser headers remain supported. These are localhost browser safeguards, **not authentication**; a local process can supply its own headers.
