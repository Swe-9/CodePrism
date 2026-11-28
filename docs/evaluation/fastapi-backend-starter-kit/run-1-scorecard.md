# Run 1: impact analysis as shipped, scored against the answer key

Repo: shiningflash/fastapi-backend-starter-kit @ 6120623569, imported offline, 89 units. Raw output: `run-1-raw.txt`.
Recall = share of the answer key's affected functions the tool found. Precision = share of the tool's list that was right.

| Target | Tool said | Found / expected | Precision | Verdict |
| --- | --- | --- | --- | --- |
| T1 PostgreSQL outage | **low impact, high confidence** | 0 / 11 functions, 0 / 9 endpoints | n/a | **Confidently wrong.** Worst failure. |
| T2 Redis outage | low, high confidence | 0 / 2 | n/a | **Confidently wrong.** |
| T3 SMTP outage | low, high confidence | 0 / 3 | n/a | **Confidently wrong.** |
| T4 `users` table change | not runnable: no tables on the map | 0 / 9 | n/a | Missed entirely. |
| T5 `CRUDBase.create` change | **unknown, low confidence** | 3 / 3 callers, 3 / 3 endpoints | 3 / 3 | Right chains, **contradictory label** (says "no callers" while listing them). |
| T6 `verify_token` change | low, medium confidence | 1 / 6 | 1 / 1 | Missed everything wired via `Depends(...)`. Confidence medium was fair. |

Overall: 4 of 34 expected affected functions found (12% recall); 4 of 4 listed items correct (100% precision).
**Confidence was wrong in the dangerous direction for 3 of 5 runnable targets**: it said "high" while finding nothing.

## Root causes (all general, not specific to this repo)

1. **SQLAlchemy ORM not recognised as a database.** The datastore lexicon only knows raw drivers (asyncpg, psycopg).
   `db: Session` from `sqlalchemy.orm` and `db.query / add / commit` were invisible. SQLAlchemy/SQLModel/Django ORM
   is how most Python services talk to a database.
2. **ORM models are not tables.** `__tablename__ = 'users'` on a model class defines a table; queries go through
   `User` / `models.User`, never through SQL text. The map only knew tables from SQL strings.
3. **Celery `.delay()` / `.apply_async()` are not seen as calls** to the task, and the Celery app's Redis broker
   (`broker_url = "redis://..."`) is not linked to the callers that enqueue.
4. **`fastapi_mail` (and similar mail libraries) not in the lexicon**, so SMTP was invisible in code.
5. **FastAPI `Depends(fn)` is not treated as an edge.** In FastAPI the whole auth and DB wiring is `Depends`.
6. **Confidence ignored the strongest warning sign:** README/compose/requirements mention PostgreSQL, Redis and SMTP,
   but no code dependents were found. That gap should mean "the code reaches it through something not recognised",
   and confidence should be low, not high.
7. **`no_callers` contradiction:** checked only the call graph, not the dependents that raw-code matching had found.
