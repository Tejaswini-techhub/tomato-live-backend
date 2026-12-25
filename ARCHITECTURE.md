# Architecture

```mermaid
flowchart TD
  C[Customer / Restaurant / Rider] --> API[FastAPI REST API]
  API --> DB[(PostgreSQL)]
  API --> R[(Redis)]
  API --> Q[Celery Queue]
  Q --> W[Dispatch Worker]
  W --> DB
  W --> R
  C --> SSE[SSE Tracking Gateway]
  SSE --> DB
```

## Data model
- User: identity, role, password hash and rider capacity.
- Order: customer, restaurant, status, total, payment state and assigned rider.
- Idempotency: unique request key mapped to one order.
- RiderLocation: latest rider coordinates and last-seen timestamp.
- Offer: order/rider pair, state and expiry.
- PaymentEvent: unique provider event ID for webhook idempotency.
- TrackEvent: append-only order tracking events.

## Concurrency and trade-offs
Dispatch runs in a Celery worker. PostgreSQL row locks are used for order/offer acceptance, and the assigned rider is stored on the order row. Capacity is checked before assignment. For production PostgreSQL, use a serializable transaction or an explicit rider lock/advisory lock for all assignments to the same rider; a unique partial index can additionally enforce one active assignment per order. SQLite does not provide equivalent row-lock guarantees and is for local smoke tests only.

Redis GEO is updated on each rider ping, while PostgreSQL stores the latest point and timestamp. Production nearest-neighbour selection should use `GEOSEARCH` to avoid scanning all database locations. Offline status is derived from the 60-second heartbeat age.

SSE sends status events and periodic tracking snapshots. ETA is currently a transparent placeholder and must be replaced with a road-routing provider for real-world ETA accuracy.

## MVP limitations to address before production
1. Persist restaurant coordinates separately; current MVP expects a location record for the restaurant.
2. Add scheduled Celery beat task for offer expiry. The worker helper exists, but scheduling is not yet wired.
3. Add a rider-level advisory lock to make capacity enforcement race-proof under high parallel load.
4. Add real routing ETA, rate limits, structured audit logging, migrations, and broader integration/race tests.
5. AI support currently uses a deterministic order-lookup tool, not an external LLM. This keeps answers grounded and avoids fabricated statuses.
