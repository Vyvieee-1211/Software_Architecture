# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

Concert ticketing backend (FastAPI + SQLAlchemy 2.0 + PostgreSQL) with a static vanilla-JS frontend. It is a university Software Architecture course project (INT3105). The booking flow is hold-then-pay: an order is a 12-minute hold, settled by a payment-gateway webhook into issued QR tickets or returned stock. Holds are placed asynchronously: `POST /orders` enqueues an `order_requests` row (202 + `Location`), background workers turn it into a held order. `docs/phase2-architecture.drawio` sketches a Redis-based variant; the implemented queue lives in PostgreSQL.

Code comments, docstrings, README, and all user-facing UI text are in Vietnamese. Keep new comments and UI strings in Vietnamese.

## Commands

The shell is Windows PowerShell; the virtualenv is `.venv` (Python 3.14).

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt   # install
docker compose up db                                             # PostgreSQL 17 on :5432 (user/pass/db: concert)
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload      # run API on :8000 (Swagger at /docs)
.\.venv\Scripts\python.exe -m scripts.seed                       # seed 2 concerts, 6 ticket types, 12,200 ticket rows, demo@example.com / password123

.\.venv\Scripts\python.exe -m pytest tests -q                    # all tests (SQLite in-memory; PostgreSQL suite skipped)
.\.venv\Scripts\python.exe -m pytest tests/test_order_service.py::test_cancel_twice_invalid   # single test
$env:TEST_DATABASE_URL="postgresql+psycopg://concert:concert@localhost:5432/concert_test"; .\.venv\Scripts\python.exe -m pytest tests/test_postgres_concurrency.py   # real concurrency tests (drops and recreates that DB)

docker compose up --build                                        # db + api in containers
docker compose exec api python -m scripts.seed
```

- `DATABASE_URL` defaults to PostgreSQL; set `DATABASE_URL=sqlite:///./concert.db` to run without Docker. `init_db` only does `create_all`; after any change to `models.py` reset the database with `docker compose down -v; docker compose up -d db` and re-seed.
- Scripts must be run as modules (`python -m scripts.seed`) from the repo root so that `app` is importable. `seed` is a no-op if any concert already exists.
- There is no linter, formatter, or type-checker configured.
- Locust is not in `requirements.txt`; install it separately. `loadtest/locustfile.py` drives hold → pay via the mock gateway, so the API must run with `PAYMENT_PROVIDER=mock`.
- Config is read from environment variables only (`app/config.py`); `.env.example` is documentation, nothing loads a `.env` file.
- Do not add `Co-Authored-By` or "Generated with Claude" lines to commits or PRs.

## Architecture

Strict three layers, with dependencies pointing downward only:

- `app/api/` — routers, Pydantic schemas, FastAPI dependencies. Knows HTTP.
- `app/services/` — business rules. Must not import FastAPI or SQLAlchemy. Services receive a Unit of Work factory and raise plain exceptions from `app/services/errors.py`.
- `app/repositories/` — SQLAlchemy models, engine/session, one repository class per aggregate, `SqlAlchemyUnitOfWork`, and `resilience.py` (retry + circuit breaker).
- `app/integrations/` — adapters to external systems; currently only `MockPaymentGateway`, selected by `build_payment_gateway()` from `PAYMENT_PROVIDER`.

`app/api/deps.py` is the only module that knows both FastAPI and SQLAlchemy.

### Transaction boundary

Two patterns coexist:

- Order and payment services own their transactions through the Unit of Work: `with self.uow_factory() as uow: ... uow.commit()`. The UoW rolls back and closes on exit. `deps.py` wraps each use case in `database_policy.run`, which retries the whole operation with a fresh session on transient failures (pool timeout, SQLite lock, PostgreSQL serialization/deadlock/lock timeout, `StaleDataError` from the `tickets.version` optimistic lock). Operations must therefore be safe to re-run from scratch.
- Auth, concert lookup and concert management still use `get_db` (one session per request, commit after the endpoint, `scope="function"` so the commit happens before the response is sent).

`get_current_user` opens and closes its own short session before the use case starts, so a request never holds two connections.

### Order request queue (Asynchronous Request-Reply + Queue-Based Load Leveling + Competing Consumers)

- `OrderRequestService.submit` does only cheap checks (ticket type exists, sale window, unlocked `remaining >= quantity`), inserts into `order_requests` (`ON CONFLICT DO NOTHING RETURNING id` on `(user_id, idempotency_key)`), and returns `(request, created)`. Same key → the same request is replayed whatever its status; a different payload → `IdempotencyKeyReused`.
- `process_next` claims a batch with `claim_batch(ORDER_WORKER_BATCH_SIZE)`: the oldest `pending` row plus more pending rows of the same `ticket_type_id`, all `FOR UPDATE SKIP LOCKED`, in one transaction. It then locks every user of the batch in ascending id order before processing. Keep this: otherwise two batches lock users in opposite orders and deadlock (`test_batches_lock_users_in_one_order_so_they_never_deadlock`). Each request runs `OrderService.place_in(uow, ..., key="request:{id}")` + `complete()` inside `uow.savepoint()`; a business error rolls back to that savepoint and `fail()` is recorded in the same transaction. An unexpected error rolls back the whole batch and only the failing request goes through `record_crash()` (failed after `ORDER_REQUEST_MAX_ATTEMPTS`). `process_next` returns the number of requests handled (0 = empty queue). Finishing writes are conditional on `status = 'pending'`.
- `OrderRequestWorker` (`app/order_worker.py`) runs `ORDER_WORKERS` threads inside the API process, or as a separate process via `python -m app.order_worker [--threads N] [--with-sweeper]` (API then sets `ORDER_WORKERS=0`; docker-compose has a `worker` service). Workers are woken by `order_worker.wakeup`, which is set on submit in-process and by `QueueListener` (`app/repositories/queue_listener.py`, PostgreSQL `LISTEN order_requests`; `create()` sends `pg_notify` inside the enqueue transaction, so it is delivered only on commit), with polling as a fallback. Tests set `ORDER_WORKERS=0` and call `deps.get_order_request_service().drain()`; `tests/test_api.py::place_order` wraps POST → drain → GET status into a final `Outcome` for business-flow tests.
- In-process request coalescing: `SingleFlight` (`app/services/single_flight.py`), one shared instance `deps.request_flights`, collapses concurrent duplicates of `submit` (keyed by user, Idempotency-Key and payload), `start_payment` and cancel. It is a load optimisation only; correctness still comes from the DB guarantees.
- `OrderService.place_order` still exists (synchronous, used by service and PostgreSQL tests); `place_in` is the commit-free core both paths share.

### Order state machine and inventory

`orders.status`: `held → paid | expired | cancelled | failed`, and `paid → refunded` (customer cancels a paid order, full refund, only until `REFUND_CUTOFF_HOURS` before the concert). Every transition is a single conditional `UPDATE ... WHERE status = '<from>' [AND expires_at > now]` in `OrderRepository`; callers proceed (issue tickets, return stock) only when `rowcount == 1`. Keep it that way — read-then-check-then-write is exactly the bug this replaced. Cancellation uses the State pattern (`app/services/order_states.py`): `state_of(order)` returns `HeldState` (cancel hold), `PaidState` (refund-window check, `mark_refunded`, `release_sold`, `refund/pending`, returns a `RefundRequest` to send to the gateway after commit), or a terminal `OrderState` that raises `InvalidState`. `DELETE /orders/{id}` → `CancellationService.cancel` does this in one UoW. `OrderService.cancel_order` / `PaymentService.refund_order` reuse the same state objects.

Inserts that rely on `ON CONFLICT DO NOTHING` (`create_idempotent`, `TransactionRepository.record`) must detect "inserted vs skipped" via `.returning(id)`, not `rowcount`: psycopg reports -1 for an INSERT with RETURNING, which silently made every idempotent hold on PostgreSQL skip stock reservation.

Inventory invariant: `ticket_types.remaining + sum(quantity of held/paid orders) == total_quantity`, and the `tickets` rows mirror it (`available` count == `remaining`). Reserving is `UPDATE ... WHERE remaining >= quantity`; `release_hold()` / `release_sold()` in `app/services/inventory.py` (re-exported by `order_service.py`) are the only places stock and ticket rows are returned (the latter also clears `qr_code`), and they must only run right after a successful transition.

Per-user hold limit (`MAX_HELD_TICKETS_PER_USER`) is enforced under a `SELECT ... FOR UPDATE` on the user row, which also serialises Idempotency-Key retries from the same user.

### Payments

`PaymentService` never calls the gateway inside a DB transaction: one UoW to validate the order, gateway call, another UoW to record. Webhooks are settled in `_apply`: the `(provider, payment_id, type, status)` unique key on `transactions` makes duplicates no-ops; money that cannot be applied (hold expired, wrong amount) records `refund/pending` and triggers `gateway.refund`. `HoldSweeper` (`app/sweeper.py`) expires overdue holds every `HOLD_SWEEP_INTERVAL_SECONDS`; tests set it to 0 and call `expire_holds()` directly.

QR codes are signed strings from `TicketCodes` (`T<id>.<nonce>.<hmac>`), issued only when tickets become `sold`.

### Error mapping

Services raise subclasses of `BusinessError`. The handler in `app/main.py` maps them via `ERROR_STATUS` to `{"error": <ClassName>, "detail": <message>}`. When adding an error: define it in `errors.py`, add it to `ERROR_STATUS` (default 400), and add a message in `frontend/api.js`. `DatabaseUnavailable` maps to 503 with `Retry-After`. Auth failures in `get_current_user` are `HTTPException`s (`{"detail": ...}` only).

### Time

All datetimes are naive UTC. `OrderService`/`PaymentService` take an injectable `clock`. The frontend appends `Z` to timestamps without an offset and renders in `Asia/Ho_Chi_Minh`.

### Tests

- `tests/conftest.py` sets `DATABASE_URL=sqlite://` and `HOLD_SWEEP_INTERVAL_SECONDS=0` before `app` is imported, and provides `add_ticket_type()` which also generates the per-seat `tickets` rows (plain `TicketType(...)` inserts leave `hold()` with nothing to assign).
- `tests/test_order_service.py`: `OrderService` against `FakeUnitOfWork` and a settable clock, no DB.
- `tests/test_api.py`, `test_idempotency.py`, `test_booking_flow.py`, `test_order_queue.py`: `TestClient` on in-memory SQLite (`StaticPool`, one connection). The fixture monkeypatches `SessionLocal` in `app.repositories.database` and `app.api.deps`; any new module importing `SessionLocal` by name needs the same patch. `FOR UPDATE` is a no-op on SQLite, so these cannot prove concurrency safety.
- `tests/test_load_patterns.py`: batch savepoint isolation, batch grouping by ticket type, cancel opens exactly 2 sessions (session counter on `deps.SessionLocal`), `SingleFlight`, double-click pay → one gateway payment.
- `tests/test_postgres_concurrency.py`: multi-threaded tests on a real PostgreSQL given by `TEST_DATABASE_URL` (oversell burst, duplicate cancel, hold-limit bypass, pay-vs-expire race, duplicate webhooks, competing queue workers, competing batch workers, NOTIFY delivered only on commit). Skipped otherwise.

### Frontend

`frontend/` is a hash-routed SPA in plain ES modules, served by `app/main.py` (static mount at `/`, after the API routers) or by `node frontend/dev-server.cjs` via `python -m scripts.dev`. Booking is one click with no confirm dialog (cinema-style): "Đặt vé & thanh toán" submits the order request, polls it (`api.waitForOrder`), calls `POST /orders/{id}/pay` and redirects the same tab to `payment_url`; the mock checkout page (`?order_id=` is only used for its return link) redirects back to `#/orders/{id}` after paying. If `pay` fails after a successful hold, the user lands on `#/orders/{id}` to retry. The order page has a 4-step tracker, a per-second hold countdown from `expires_at`, a "Thanh toán" button (same-tab redirect), polling of `GET /orders/{id}` every 3 s while the order is `held`, QR tickets loaded as blobs (the QR endpoint needs the bearer token), and two cancel flows (held → cancel hold; paid → refund, only while `REFUND_CUTOFF_HOURS` remain). `HOLD_MINUTES`/`REFUND_CUTOFF_HOURS` are duplicated as display constants at the top of `app.js`.

## Repository state to be aware of

- `kaggle_runs/` holds Phase 1 load-test evidence from the old single-step flow; the README's section 9.2 numbers predate the hold-then-pay redesign.
- `*.db` files are git-ignored. The Dockerfile uses Python 3.14 while the README states 3.12.
