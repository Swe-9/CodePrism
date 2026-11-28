# Impact analysis evaluation: fastapi-backend-starter-kit

A test of the static impact analysis on a real repository the tool had not seen before: [shiningflash/fastapi-backend-starter-kit](https://github.com/shiningflash/fastapi-backend-starter-kit) at commit `6120623569`. It is a FastAPI service using SQLAlchemy on PostgreSQL, Celery with a Redis broker, and SMTP mail.

## Method

1. An [answer key](answer-key.md) was written by hand from the source **before** running the tool. It covers six targets: PostgreSQL, Redis and SMTP outages, a `users` table change, a `CRUDBase.create` change, and a `verify_token` change.
2. The tool was run on the same snapshot and scored against the key. The key was not edited between runs.
3. General causes of misses were fixed, not repo-specific ones, and the run was repeated.

## Results

| Run | Expected functions found | False positives | Wrong verdicts | Scorecard | Raw output |
| --- | --- | --- | --- | --- | --- |
| 1 | 4 / 34 | 0 | 3 targets reported "low, high confidence" with nothing found | [run-1-scorecard.md](run-1-scorecard.md) | [run-1-raw.txt](run-1-raw.txt) |
| 2 | 34 / 34 | 1 | 1 | [run-2-scorecard.md](run-2-scorecard.md) | [run-2-raw.txt](run-2-raw.txt) |
| 3 | **34 / 34** | **0** | **0** | [run-3-scorecard.md](run-3-scorecard.md) | [run-3-raw.txt](run-3-raw.txt) |

Each scorecard lists the root causes found and the fixes made. These results cover one repository; the impact-level weights are still uncalibrated.
