# Tomato Live – Order Dispatch & Live Tracking Backend

FastAPI backend for order lifecycle, payment confirmation, rider offers, location pings and SSE tracking.

## Stack
Python 3.11, FastAPI, SQLAlchemy, PostgreSQL, Redis, Celery, JWT, SSE, Pytest.

## Run locally
1. Install Docker Desktop and Python 3.11.
2. Copy `.env.example` to `.env`.
3. Run `docker compose up --build`.
4. Open http://localhost:8000/docs.

API: http://localhost:8000  
Swagger: `/docs`  
Health: `/health`

## Test
```bash
python -m venv .venv
# Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
pytest -q
```

## Authentication
Register via `POST /api/auth/register` with `{"role":"customer|restaurant|rider","name":"...","password":"at-least-8-chars","capacity":2}`. Use returned token as `Authorization: Bearer TOKEN`. The login endpoint uses the returned user `id` and password.

## Required endpoints
- `POST /api/orders` – customer token + `Idempotency-Key`
- `POST /api/orders/{id}/status` – legal state transitions
- `POST /api/riders/{id}/location` – rider location ping
- `POST /api/riders/{id}/offers/{offerId}/accept` – accept offer
- `GET /api/riders/{id}/offers` – pending offers
- `GET /api/orders/{id}` – order state
- `GET /api/orders/{id}/track` – Server-Sent Events
- `POST /api/payments/webhook` – signed payment event
- `POST /api/support/ask` – grounded order support
- `POST /api/eval/actors` – test actors (enable with `ENABLE_EVAL_ACTORS=true`)

## Payment webhook signature
`X-Signature: t=<unix-seconds>,v1=<hex-hmac>`, where HMAC-SHA256 key is `WEBHOOK_SECRET` and signed bytes are `<t>.<raw request body>`. A five-minute timestamp tolerance is enforced. The event ID is persisted to prevent replay.

## Dispatch
When a restaurant changes an order to READY, the API enqueues a Celery task; the HTTP request does not perform dispatch. Worker selects the closest active rider with free capacity, creates a 30-second offer, and schedules expiry/re-dispatch. Redis GEO receives rider pings; database location records provide a durable fallback. A rider is considered offline after 60 seconds without a ping.

## Test logins
Create accounts using `/api/auth/register`, or enable the evaluation hook and call `/api/eval/actors`. The evaluation hook returns role tokens.

## AI usage log
AI assistance was used for initial project scaffolding, code drafting, documentation and test planning. Review and test all generated code before production use.

## Feature status
Implemented scaffold: REST contract, JWT roles, order state validation, idempotency, signed webhook, eval actors, Celery dispatch worker, rider offers, location ingestion, SSE endpoint, support lookup and smoke tests.
Known MVP limitations are listed in `ARCHITECTURE.md`.

## Verification status (2026-12-25)
- Python compilation: passed (`python -m compileall -q app tests`).
- Runtime/API tests: not executed in this build environment because required packages (Redis client, Celery, python-jose, passlib) are not installed and package-index network access is unavailable.
- Do not describe this build as production-verified until `pytest -q` and the concurrency/payment integration tests pass in an environment with Docker and the dependencies installed.
