# Answer key: shiningflash/fastapi-backend-starter-kit

Written by hand from reading the source **before** running impact analysis. Scope: application code only
(`main.py`, `app/api`, `app/services`, `app/db`, `app/utils`, `app/worker`, `app/models`, `core/`).
Tests, migrations and schemas are not "affected functions". Entry points are the FastAPI route handlers.

Facts that matter for every target:
- PostgreSQL is used through **SQLAlchemy** sessions, not raw SQL. The session comes from the
  `get_db()` dependency (`app/db/base.py`), injected with `Depends(get_db)`: the routes never call
  `get_db()` themselves; FastAPI does.
- Auth for blog/invitation routes is `Depends(get_current_user)` / `Depends(get_current_user_authorization)`,
  also injected, not called.
- No route has a try/except around database work, except `login`, which only catches `ValueError`
  (a DB error is not a `ValueError`), and `get_current_active_user`, which is not used by any route.
- Celery uses Redis as broker/backend (`app/worker/celery.py`). Redis is not used for anything else.

## T1. PostgreSQL outage

**Directly affected (do DB work):**
- `get_db` (opens the session; the connection itself fails later, on first query)
- `CRUDBase.get`, `get_by_field`, `get_multi_by_field`, `get_multi`, `create`, `update`, `remove`
- `authenticate` (via `userCrud.get_by_field`)
- `verify_token` (`db.query(User)`)
- `get_current_active_user` (via `userCrud`), defined but not used by any route
- the `main.lifespan` startup (`Base.metadata.create_all(bind=engine)`): **the app will not start at all** if
  PostgreSQL is down at boot.

**User-facing endpoints that fail (HTTP 500, unhandled):** `POST /api/login`, `POST /api/oauth-login`,
`POST /api/user`, `GET /api/user`, `POST /api/blog`, `GET /api/invitation`, `POST /api/invitation/invite`,
`POST /api/invitation/accept/{token}`, `GET /api/invitation/resend/{email}`.
Blog and invitation routes fail even earlier, inside auth (`get_current_user` → `verify_token` → DB).

**Not affected:** `GET /api/`, `POST /api/logout`, `POST /api/token` (client credentials, no DB),
both `/send-email/*` routes.

**Handled anywhere?** No. Every path propagates to a 500.

## T2. Redis outage (Celery broker)

**Directly affected:** `invite` and `resend_invitation` (both call `send_email_task.delay`).

- `invite`: **converted.** `except Exception` around `.delay()` → **HTTP 500 "Failed to send email"**, *but*
  the invitation row was already committed before the call, so the DB keeps an invitation whose email never
  went out (a partial write).
- `resend_invitation`: **propagates** (no handler); the token and `resent_count` update was already committed.

**Not affected:** every other route, including the `/send-email/*` routes (those send SMTP directly and
do not use Celery).

## T3. SMTP / mail server outage

**Directly affected:** `send_email_async` and `send_email_background` (both `except:` → re-raise
`Exception("Email Service Down")`).

- `GET /api/send-email/send-email/asynchronous` → **500** (re-raised exception).
- `GET /api/send-email/backgroundtasks` → **returns 200 "Success"**: the actual send runs as a FastAPI
  background task after the response, so the failure is silent to the caller.
- `send_email_task` (Celery worker) fails; with no retry configured, the task errors in the worker.
  `invite`/`resend_invitation` still return success, because `.delay()` only enqueues (the failure is
  asynchronous, so the user is never told the email failed).

## T4. Breaking change to the `users` table (for example, renaming `email`)

**Affected:** `authenticate`, `verify_token`, `get_current_active_user`, `create_user` (reads by email +
creates), `get_users`, `oauth-login` `login` (queries `models.User.email`), `invite` and `resend_invitation`
(`User.email` lookups for `created_by`).

Everything behind `get_current_user` (blog and invitation routes) breaks through auth.
`users` is accessed through the SQLAlchemy model `User` (`__tablename__ = 'users'`), never through the
literal string `users` in a query.

## T5. Change to `CRUDBase.create` (signature or behavior)

**Direct callers:** `create_user` (`user_crud.create`), `create_blog` (`blog_crud.create`), `invite`
(`invitation_crud.create`). Entry points: `POST /api/user`, `POST /api/blog`, `POST /api/invitation/invite`.

## T6. Change to `verify_token`

**Direct caller:** `get_current_user`. **Through dependency injection (not direct calls):**
`get_current_user_authorization`, `create_blog`, `get_invitations`, `invite`, `resend_invitation`.
A static call graph will only see `get_current_user` (and `get_current_user_authorization`, which takes it as a
`Depends` default). The routes are wired through `Depends(...)` parameters, not calls.

## Expectations about the tool (predicted before running)

- T1 will be **under-reported**: PostgreSQL is used through SQLAlchemy ORM calls (`db.query`, `db.add`,
  `db.commit`), with no raw SQL and no `asyncpg`/`psycopg` import in the route files. Detection depends on
  `sqlalchemy` imports and `Session` type hints.
- T4 will likely find **no `users` table at all**: there is no SQL text; only an ORM model.
- T6 / FastAPI `Depends(...)` wiring is invisible to a call graph. Expect dead ends and "unknown" impact.
- T2 should work well: Redis is reached via `send_email_task.delay`, but it is in another module; the
  tool must connect `.delay` → the Celery task → Redis.
