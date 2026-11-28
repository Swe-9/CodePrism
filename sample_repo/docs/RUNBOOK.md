# Shop platform runbook

This is the on-call guide for the illustrative shop platform: the Python services, the
TypeScript checkout BFF, the Go edge gateway and the Java ledger API.

## Redis outage

Sessions (auth), the price list cache (checkout), the fraud velocity counter and the gateway
rate limiter all use Redis. Login fails with HTTP 503 while Redis is down. The rate limiter and
fraud checks fail open, so traffic keeps flowing without limits: watch for abuse.

## Payment gateway errors

Charges are always sent with an idempotency key. Never retry a charge with a new key. A spike
in HTTP 402 means card declines (usually not an incident); HTTP 502 means the gateway is failing.
Reconcile the payments table against the gateway settlement report after any incident.

## Database maintenance

Run `pg_dump` backups nightly (see cli/backup.py). Long-running migrations must not hold
locks on the payments or orders tables during business hours.
