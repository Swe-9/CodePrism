# Run 2: after the fixes, scored against the same answer key

Same snapshot: shiningflash/fastapi-backend-starter-kit @ 6120623569, re-imported offline, 89 units.
Raw output: `run-2-raw.txt`. Run 1: `run-1-scorecard.md`. The answer key (`answer-key.md`) was not edited after run 1.

| Target | Run 1 said | Run 2 says | Found / expected | Wrong items | Verdict |
| --- | --- | --- | --- | --- | --- |
| T1 PostgreSQL outage | low, **high** confidence, 0 found | **high**, medium confidence | 11 / 11 functions, 9 / 9 endpoints, plus "app will not start" | 1 | Correct picture. `add_new_role_in_org` is a false positive (its body is `pass`; it only declares `Depends(get_db)`). `get_current_active_user` is shown as converting to 403: true in the code, but it is not on any route. |
| T1b same, picked from the config node "PostgreSQL" | n/a | same as T1 | same | same | The config node and the ORM node are now treated as one server. |
| T2 Redis outage | low, high, 0 found | low, high | 2 / 2 | 0 | `invite` → **HTTP 500 "Failed to send email"** (its `except Exception` around `.delay()` is seen); `resend_invitation` propagates. **Partial write** of `invitations` reported for both, matching the key. |
| T3 SMTP outage | low, high, 0 found | medium, high | 3 / 3 direct, plus 2 enqueuers | 1 | `invite` / `resend_invitation` are **Queued: silent failure**, matching the key. **Wrong:** `GET /backgroundtasks` is reported as a 500, but the send runs as a FastAPI `BackgroundTasks` job after the response, so the user gets 200. |
| T4 `users` table change | no tables at all | high, medium | 9 / 9, plus the auth chain to blog/invitation routes | 0 | Found through the `User` model; no SQL text in the repo. |
| T5 `CRUDBase.create` change | unknown/low (contradiction) | medium, high | 3 / 3 callers, 3 / 3 endpoints | 0 | The contradictory label is gone. |
| T6 `verify_token` change | low, medium, 1 found | high, high | 6 / 6 | 0 | `Depends(...)` wiring followed to every route. |

**Overall:** 34 of 34 expected affected functions found (run 1: 4 of 34). 1 false positive (`add_new_role_in_org`) and 1 wrong verdict (`/backgroundtasks` outcome).

**Did confidence match reality?**
- Run 1: no. It said "high" on 3 targets where it had found nothing.
- Run 2: mostly. Where it says "high", the lists are right, but T3 "high" still includes the one wrong `BackgroundTasks` verdict.
- The new rule ("docs/config say it is used, no code recognised → unknown, low confidence") would have caught every run-1 miss. It now covers any library the lexicon does not know.

## Fixes (general, not specific to this repo)

1. ORM libraries (SQLAlchemy, SQLModel, Django ORM, Tortoise, Peewee, ...) count as a database. The node is named after the engine found in connection URLs or compose files ("PostgreSQL (via ORM)").
2. ORM models are tables (`__tablename__`, `Table("x")`, Django models). Model uses inside string literals are ignored. `x_crud = CRUDBase(Model)` helpers attribute their calls to the model's table.
3. `.delay()` / `.apply_async()` / `.send()` are calls to the task. The enqueuing caller uses the broker (`broker_url = "redis://..."`). A downstream failure in the task is **deferred** for that caller, not a 500.
4. Mail libraries: fastapi_mail, flask_mail, django.core.mail, sendgrid, and others. Task queues: dramatiq, rq, huey, arq.
5. `Depends(fn)` / `Security(fn)` / `Provide[...]` are call edges.
6. Docs/config mention without recognised code usage → `unseen_usage` blind spot, impact **unknown**, confidence **low**.
7. `no_callers` no longer fires when dependents were found.
8. Exception guards are recorded for every call (so `try: task.delay() except Exception: raise HTTPException(500)` is seen). Writes committed before the failing call are reported as partial writes.
9. Startup hooks (`FastAPI(lifespan=...)`, `on_startup`, `add_event_handler("startup")`) are entry points. `metadata.create_all` is database use, giving "The app will not start".
10. Migration/tooling files (alembic, `migrations/`, `scripts/`) are listed as references, not affected functions. Generic words like "database" in code no longer count as usage.

## Remaining gaps (not fixed)

- **FastAPI `BackgroundTasks.add_task(...)`** runs after the response. The tool still treats it as synchronous (the T3 error).
- **A `Depends(...)` parameter does not prove use** (`add_new_role_in_org`). Injection of a dependency the body never touches is still an edge.
- **Celery retry policies** (`autoretry_for`, `retry_backoff`) are not read, so "no retry is visible" may be wrong when a retry is configured.
- **One repository.** The impact weights remain uncalibrated, and other frameworks (Django views, Flask blueprints, NestJS DI) have not been checked against an answer key.
