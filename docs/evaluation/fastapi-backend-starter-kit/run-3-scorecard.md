# Run 3: after fixing the three gaps left by run 2

Same snapshot (shiningflash/fastapi-backend-starter-kit @ 6120623569), re-imported offline, and the same unedited answer key (`answer-key.md`). Raw output: `run-3-raw.txt`. Previous: `run-2-scorecard.md`.

| Target | Run 2 | Run 3 | Answer key |
| --- | --- | --- | --- |
| T1 PostgreSQL outage | 11/11 + 1 false positive (`add_new_role_in_org`) | 11/11, **no false positive** | 11 functions, 9 endpoints, app won't start |
| T2 Redis outage | correct | correct (unchanged) | `invite` 500 after commit, `resend_invitation` propagates |
| T3 SMTP outage | `GET /backgroundtasks` wrongly a 500 | **`GET /backgroundtasks` is "After response": still returns 200, failure is silent** | returns 200 "Success"; the send fails after the response |
| T4 `users` table change | 9/9 | 9/9; `create_blog` and `get_invitations` now marked **Gate only** | everything behind `get_current_user` breaks through auth |
| T5 `CRUDBase.create` change | correct | correct (unchanged) | 3 callers |
| T6 `verify_token` change | 6/6 | 6/6; the 2 routes that only use auth as a gate are listed separately | 6 |

**Overall: 34 of 34 expected functions found, 0 false positives, 0 wrong verdicts** (run 2: 1 false positive, 1 wrong verdict; run 1: 4 of 34).

## What changed

1. **Background tasks run after the response.** `background_tasks.add_task(fn, ...)`, `asyncio.create_task(...)`, `loop.run_in_executor(...)` and `executor.submit(...)` are recorded as *scheduled* work. A service used only inside scheduled work gets the verdict **After response**. Routes that call a helper which only schedules (route → helper → `add_task`) get it too, so they are listed as silent failures and not as 500s. Building a client or message object (`FastMail(conf)`, `MessageSchema(...)`) is not counted as I/O.
2. **Injected but unused dependencies.**
   - **Unused gates:** `user = Depends(get_current_user)` that the body never reads is marked as an unused injection. For breaking-change and bad-data scenarios the handler is a **Gate only**: it fails only if the dependency raises, because changed fields never reach its code. For outages it still propagates, because FastAPI resolves the dependency on every request; the text now says so.
   - **Direct calls:** a `Depends(...)` default only matters when FastAPI resolves the function, as a route or as a dependency of one. When the function is called directly, as `add_new_role_in_org(..., db)` is, the default does nothing, so that edge is dropped. This removes the run-2 false positive.
3. **Celery retry policies are read.**
   - **Decorator arguments:** `autoretry_for`, `max_retries`, `retry_backoff`, `retry_kwargs`, `retry_jitter`, `default_retry_delay` and tenacity-style `@retry` are captured from task decorators.
   - **Enqueuers:** callers that enqueue a retried task now say "retries automatically (autoretry_for=..., max_retries=5), so a short outage may recover". Callers of a task without a policy say "No retry policy is visible on the task, so the job is lost". `send_email_task` in this repo has none, which the answer key agrees with.
4. **CRUD helpers outside the index.** `userCrud = CRUDBase(model=models.User)` now maps `userCrud.get_by_field(...)` to the `users` table even when the call does not resolve to an indexed function. `authenticate` now shows ORM evidence for `users`.

## Remaining limits

- One repository. The impact weights are still uncalibrated.
- Retry detection reads decorators. It does not read retries configured elsewhere (`celery.conf.task_annotations`, a base `Task` class) or retry loops inside the task body.
- "Gate only" is decided by whether the parameter name is read in the body. Passing it to `locals()` or `**kwargs` would look like a read; never touching it but relying on side effects of the dependency is correctly treated as a gate.
