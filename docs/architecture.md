# System Architecture & Design

FairNest is structured as a **layered modular monolith** paired with **separate lifecycle and email workers**, a **React 18 Single Page Application (SPA)**, a **replicated MongoDB database (`rs0`)**, and a **pure-core-sharing simulation suite**. This architecture delivers strong ACID consistency, clean domain boundaries, and zero algorithmic drift between online allocation and offline fairness experiments without the distributed-transaction overhead of microservices.

---

## 1. High-Level Deployment & Runtime Topology

```mermaid
flowchart LR
    Browser["User Browser (React 18 SPA)"] -->|HTTP /api/v1/*| Nginx["Nginx Reverse Proxy (Port 5173 -> 80)"]
    Nginx -->|"Static Assets (1y immutable)"| SPA["Built Vite Bundle (/usr/share/nginx/html)"]
    Nginx -->|"Proxy /api/"| API["FastAPI Backend API (uvicorn :8000)"]
    Email["Email Worker (python -m app.email_worker)"] --> Mongo
    Worker["Background Lifecycle Worker (python -m app.worker)"] -->|"w=majority / ACID Txns"| Mongo["MongoDB 7/8 Replica Set rs0 (:27017)"]
    API -->|"AsyncMongoClient w=majority"| Mongo
    CLI["Admin CLI Scripts (bootstrap, demo, verify, invariants)"] --> Mongo
    Sim["Policy Simulator (simulator.run)"] -->|"Direct Python Import (Zero DB)"| Core["Shared Pure Core (app/allocator + app/fairness)"]
    API --> Core
```

### Runtime Containers & Processes

| Component | Entrypoint | Exposed Port | Responsibility | Source |
|---|---|---|---|---|
| **MongoDB (`mongo`)** | `mongod --replSet rs0` | `27017` | Persistent store across 20 collections, partial unique indexes, TTL cleanup, `$jsonSchema` validation, multi-document ACID transactions. | [docker-compose.yml](../docker-compose.yml) |
| **FastAPI API (`backend`)** | `python -m app.server` | `8000` | HTTP JSON API under `/api/v1`, JWT auth, rate limiting, RBAC & hostel scope enforcement, idempotency, transactional mutations. | [main.py](../backend/app/main.py) |
| **Lifecycle Worker (`worker`)** | `python -m app.worker` | — | Independent jobs every 30 seconds: +10m hold grace, hold expiry + cascade, scheduled window open/close, cycle auto-close, 10-minute invariant checks. | [worker.py](../backend/app/worker.py) |
| **Email Worker (`email_worker`)** | `python -m app.email_worker` | — | Bounded SMTP delivery, expiring-link cleanup, retry leases, and queue/job health. | [email_worker.py](../backend/app/email_worker.py) |
| **Frontend Proxy (`frontend`)** | `nginx:alpine` | `5173` → `80` | Serves SPA bundle with `try_files` HTML5 fallback, `1y` immutable asset caching, and reverse-proxies `/api/` to `http://backend:8000`. | [nginx.conf](../frontend/nginx.conf) |
| **Policy Simulator (`simulator`)** | `python -m simulator.run` | — | Offline Monte Carlo evaluation of policies (`random`, `credit_weighted`, `min_credit`, `max_credit`, `static_priority`, `fcfs`) across scenarios `S1`–`S8`. | [run.py](../simulator/simulator/run.py) |

> [!NOTE]
> The backend and workers run from the **same Docker image** (`backend/Dockerfile`) built as a multi-stage `python:3.11-slim` image and running under a non-root user (`appuser`, UID `1001`).

---

## 2. Backend Internal Modular Monolith Architecture

Inside `backend/app/`, dependencies point strictly inward from transport adapters toward pure domain logic:

```mermaid
flowchart TD
    Routes["API Routers (app/api/routes/*) + Deps (deps.py)"] --> Services["Application Services (app/services/*)"]
    Worker["Worker Jobs (app/worker.py)"] --> Services
    Services --> Repos["Repositories (app/repositories/*)"]
    Services --> CoreInfra["Cross-Cutting Core (app/core/*)"]
    Services --> PureAlloc["Pure Allocator (app/allocator/*)"]
    Services --> PureFair["Pure Fairness Engine (app/fairness/engine.py)"]
    Repos --> DB["MongoDB Layer (app/db/{client,indexes,validators,transactions}.py)"]
```

### Module Responsibilities

1. **Transport Layer ([`app/main.py`](../backend/app/main.py), `app/api/routes/*`, [`app/api/deps.py`](../backend/app/api/deps.py)):**
   - Thin route handlers parse path/query/JSON arguments, apply FastAPI dependencies (`get_current_user`, `current_student`, `current_warden`, `current_admin`, `current_auditor`, `current_super_admin`), validate hostel scope (`assert_staff_scope`, `assert_user_hostel_scope`), check `Idempotency-Key` headers on student workflow actions, and delegate to service functions.
   - `main.py` registers middlewares in stack order: `RequestIDMiddleware`, `SecurityHeadersMiddleware`, and `CORSMiddleware`, plus unified exception handlers for `AppError`, `RequestValidationError`, and unhandled `Exception`. (`TimingMiddleware` is also defined in [middleware.py](../backend/app/core/middleware.py) for latency instrumentation.)

2. **Service Layer (`app/services/*`):**
   - Orchestrates multi-step business workflows, ACID transaction scopes (`async with client.start_session() as session: await session.with_transaction(...)`), audit logging, and notification creation:
     - [auth_service.py](../backend/app/services/auth_service.py): Argon2id verification, lockout, refresh rotation & reuse revocation, session listing, password resets.
     - [user_service.py](../backend/app/services/user_service.py): Student CSV upsert import and hierarchical email-based role grant workflows.
     - [catalogue_service.py](../backend/app/services/catalogue_service.py): Comma/newline room parser with `:capacity` overrides (`parse_room_entries`) and availability aggregation.
     - [cycle_service.py](../backend/app/services/cycle_service.py): Cycle state machine (`_VALID_TRANSITIONS`), `open_cycle_impl` (room inventory snapshot + seed commitment), `close_window_impl` (group lock + credit/tier snapshot), `schedule_cycle_impl`, `extend_window_impl`, `reopen_cycle_impl`, stats.
     - [group_service.py](../backend/app/services/group_service.py): Solo/multi-member group creation (max 4), invite lifecycle, eligibility checks, choice normalization (`ROOM`/`FLOOR`, max 10), optimistic concurrency save (`version`), submit, withdraw.
     - [allocation_service.py](../backend/app/services/allocation_service.py): Batched zero-N+1 snapshot loading, `preview_allocation` dry runs, atomic `run_allocation` with `ALLOCATING` lock + rollback guard, `verify_allocation` independent re-computation.
     - [allotment_service.py](../backend/app/services/allotment_service.py): Member `accept_allotment` (`HELD → CONFIRMED`), `decline_allotment` (`→ FORFEITED` + cascade), `cancel_allotment`, admin `revoke_allotment` (`reinsert=True` + 0 penalty), `extend_hold`, `manual_assign`, deterministic `run_cascade`, and idempotent `settle_cycle`.

3. **Repository Layer (`app/repositories/*`):**
   - [users.py](../backend/app/repositories/users.py), [catalogue.py](../backend/app/repositories/catalogue.py), [core_repos.py](../backend/app/repositories/core_repos.py): Encapsulates all PyMongo queries, atomic compare-and-swap transitions (`hold_room`, `confirm_room`, `release_room`, `transition_cycle_status`, `accept_member`, `try_extend_grace`), bounded cursor reads (`.to_list(length=...)`), and MongoDB aggregation pipeline updates (`apply_credit_delta`).

4. **Pure Domain Core ([`app/allocator/core.py`](../backend/app/allocator/core.py), [`app/allocator/verify.py`](../backend/app/allocator/verify.py), [`app/fairness/engine.py`](../backend/app/fairness/engine.py)):**
   - **Zero infrastructure imports** (no FastAPI, PyMongo, wall-clock calls, or global `random` state).
   - Accepts plain Python dataclasses/dicts and explicit `seed: bytes`, making core allocation and fairness rules 100% deterministic, fast to unit test, and directly reusable by `simulator/`.

5. **Database Layer (`app/db/*`):**
   - [client.py](../backend/app/db/client.py): Global `AsyncMongoClient(uri, w="majority", tz_aware=True)`.
   - [indexes.py](../backend/app/db/indexes.py): Idempotent creation of all compound, unique, partial unique, sparse, and TTL indexes at API and worker startup.
   - [validators.py](../backend/app/db/validators.py): `$jsonSchema` server-side enforcement on `room_inventory` (`validationLevel="moderate"`, `validationAction="error"`).
   - [transactions.py](../backend/app/db/transactions.py): Transaction wrapper for retryable multi-document commits.

---

## 3. Frontend SPA & Security-First Session Architecture

The frontend (`frontend/src/`) is a Vite-bundled React 18 application styled with Material UI v5 ([theme.js](../frontend/src/styles/theme.js)):

- **Routing & Role Isolation ([`App.jsx`](../frontend/src/App.jsx), [`RoleRoute.jsx`](../frontend/src/auth/RoleRoute.jsx)):**
  - Public routes (`/login`, `/activate`, `/forgot`, `/reset`) render without shell chrome.
  - Protected routes wrap `<AppShell />` inside `<RoleRoute roles={[...]} />`, and `/` delegates to `<RoleHome />` which redirects to the role's primary workspace (`/student`, `/warden`, `/admin`, `/auditor`, `/superadmin`).
- **State & Caching ([`main.jsx`](../frontend/src/main.jsx)):**
  - Server state is managed via TanStack React Query v5 with `staleTime: 30_000` and `retry: 1`.
  - Unread notifications badge in [`AppShell.jsx`](../frontend/src/components/layout/AppShell.jsx) polls every `60_000 ms`; [`MyAllotmentPage.jsx`](../frontend/src/pages/student/MyAllotmentPage.jsx) and [`AllotmentMonitorPage.jsx`](../frontend/src/pages/warden/AllotmentMonitorPage.jsx) poll every `30_000 ms` while awaiting member confirmations or monitoring holds.
- **In-Memory JWT & Single-Flight Refresh ([`client.js`](../frontend/src/api/client.js), [`AuthContext.jsx`](../frontend/src/auth/AuthContext.jsx)):**
  - Access tokens are stored **only in a module-scoped JS variable (`_accessToken`)** — never in `localStorage` or `sessionStorage`, mitigating XSS token exfiltration.
  - Page reloads recover the session silently via `POST /api/v1/auth/refresh` using an `HttpOnly; SameSite=Strict; path=/api/v1/auth` refresh cookie.
  - Concurrent `401` responses share a single `_refreshPromise` mutex so refresh-token rotation never triggers false token-reuse alarms across parallel React Query fetches. If refresh fails, `_accessToken` clears and `window.dispatchEvent(new CustomEvent('auth:logout'))` resets auth state cleanly.
- **Interactive Components:**
  - Drag-and-drop & keyboard-accessible preference reordering via `@dnd-kit/core` + `@dnd-kit/sortable` in [`RankList.jsx`](../frontend/src/components/preferences/RankList.jsx).
  - Real-time debounced (350ms) dry-run room parser in [`RoomListInput.jsx`](../frontend/src/components/rooms/RoomListInput.jsx).
  - Recharts bar charts on [`FairnessDashboardPage.jsx`](../frontend/src/pages/admin/FairnessDashboardPage.jsx).

---

## 4. End-to-End Request & Lifecycle Sequences

### 4.1 Cycle Open, Application Freeze & Commit–Reveal Allocation

```mermaid
sequenceDiagram
    participant Admin
    participant API as FastAPI Backend
    participant Mongo as MongoDB (rs0)
    participant Alloc as Pure Allocator (core.py)
    participant Auditor

    Admin->>API: POST /admin/cycles/{id}/open
    API->>API: Generate 32B seed_secret & SHA-256 seed_commitment
    API->>Mongo: ACID Txn: Insert room_inventory (is_live=true), update cycle=APPLICATIONS_OPEN (seed_secret hidden)
    Mongo-->>API: Committed (enforces inv_live_room_unique)

    Note over Admin,Mongo: Students form groups & submit ranked choices (versioned saves)

    Admin->>API: POST /admin/cycles/{id}/close-window (or Worker timer)
    API->>Mongo: ACID Txn: cycle=APPLICATIONS_CLOSED, lock groups, snapshot credits & accessibility tier (0 vs 1) onto SUBMITTED apps

    Admin->>API: POST /admin/cycles/{id}/allocate
    API->>Mongo: CAS APPLICATIONS_CLOSED -> ALLOCATING
    API->>API: Batch load snapshot -> compute input_hash -> run allocate(seed) -> compute output_hash
    API->>Mongo: ACID Txn: CAS rooms AVAILABLE->HELD, insert HELD allotments & notifications, insert allocation_runs, cycle=ALLOTMENT_ACTIVE + reveal seed_secret
    Note over API: On any error, rollback ALLOCATING -> APPLICATIONS_CLOSED

    Auditor->>API: GET /cycles/{id}/audit
    API->>Mongo: Fetch allocation_runs, cycle & original Round-1 cohort
    API->>Alloc: Recompute allocate(revealed_seed)
    API-->>Auditor: {ok: true, checks: {seed_ok, input_ok, output_ok}}
```

### 4.2 Zero-Payment Unanimous Consent, Decline Cascade & Auto-Grace Expiry

```mermaid
sequenceDiagram
    participant M1 as Member 1
    participant M2 as Member 2
    participant API as FastAPI Backend
    participant Worker as Worker (30s loop)
    participant Mongo as MongoDB (rs0)

    M1->>API: POST /allotments/{id}/accept (Idempotency-Key)
    API->>Mongo: ACID Txn: CAS member accept_status PENDING->ACCEPTED
    Note over API: M2 still PENDING -> Allotment remains HELD

    alt M2 Accepts Before Deadline
        M2->>API: POST /allotments/{id}/accept
        API->>Mongo: ACID Txn: M2 ACCEPTED, CAS room HELD->CONFIRMED, allotment=CONFIRMED, app=CONFIRMED, notify all
    else M2 Declines Explicitly
        M2->>API: POST /allotments/{id}/decline
        API->>Mongo: ACID Txn: CAS room HELD->AVAILABLE, allotment=DECLINED, app=FORFEITED
        API->>Mongo: Run deterministic assign_in_order cascade -> notify waitlisted group
    else Deadline Reached Without All Accepting
        Worker->>Mongo: try_extend_grace (if grace_used=false) -> +10m once
        Note over Worker: On next tick after extended deadline:
        Worker->>Mongo: CAS HELD->EXPIRED, release room, app=FORFEITED -> run_cascade()
    end
```

---

## 5. Worker Scheduling & Autonomous Lifecycle Loop

The lifecycle worker initializes indexes and validators, then starts independently scheduled tasks through [`jobs/runner.py`](../backend/app/jobs/runner.py). Claim recovery, reminders, expiry, scheduled opening/closing, cascade, cycle closing, settlement, and expired-email cleanup run every 30 seconds after their previous invocation finishes. The invariant job runs every 10 minutes. Each invocation has a timeout and a separate failure boundary, with start, success, failure, and duration records in `job_locks`.

Reminder claims and notifications commit together per hold. A unique recipient/allotment/generation key prevents duplicates; a manual hold extension advances the generation. A cancelled transaction rolls back and remains eligible for retry.

The separate [`email_worker.py`](../backend/app/email_worker.py) process sends up to `EMAIL_CONCURRENCY` messages concurrently, claiming each only when a sender is free. Each send has a whole-operation deadline. Leases are fenced by ownership tokens; interrupted work resumes after lease expiry. Expired payload cleanup and queue statistics have independent schedules. SMTP completion remains at least once across crashes and uses stable Message-IDs.

Both processes update independent heartbeats every 10 seconds. Heartbeat freshness indicates liveness, while per-job last-success times indicate processing progress. All restart recovery derives from persisted database state rather than an in-memory task queue.

## Performance measurements and request sharing

The HTTP middleware uses ASGI messages directly and measures complete response delivery. Request-local context records MongoDB command and connection checkout durations, transaction callback replays, catalogue sort/encoding/compression, enrichment, and allocation phases. Prometheus metrics use registered route templates, never resource IDs. Optional `PERFORMANCE_DIAGNOSTICS` response headers provide per-request timings and operation counts for local load experiments.

Catalogue requests validate authentication and hostel scope before sharing overlapping identical reads. The key includes the database client, database name, cycle, and every filter. A projected indexed aggregation joins current inventory with room metadata. Concurrent waiters reuse the same immutable JSON/gzip bytes; completed work is discarded with no time-based result cache. Requests after a completed mutation issue a new read. Overlapping requests can observe their shared in-flight read's view. Authoritative booking writes remain guarded by transactions and CAS.

Overlapping identical accepts for the same database, allotment, and user share one transaction. Completed accepts are rechecked, and different members retain independent consent. A disconnected waiter does not cancel work shared with other callers. Display-only enrichment shares in-flight reads for matching room/member sets and uses a single database-level aggregation, with [MongoDB's `$documents` stage](https://www.mongodb.com/docs/v7.0/reference/operator/aggregation/documents/) followed by indexed lookups. Only display fields are projected. This stage is available in the supported MongoDB 7/8 versions.

Round-1 allocation batches accepted memberships, allotment inserts, and application updates inside its transaction. Individual inventory holds retain their CAS guards. The complete API allocation is measured separately from pure allocator computation and retains deterministic audit snapshots and rollback behavior.

The system drill preserves the original shared HTTPX driver as an explicit mode, adds persistent per-user connections, and optionally uses an [aiohttp ClientSession](https://docs.aiohttp.org/en/stable/client_quickstart.html) to cross-check load-client contention. Case request counts and concurrency remain recorded. Topology/driver changes prevent a simple before/after latency attribution; the report keeps each configuration separate.

The [production Compose template](../docker-compose.production.yml) adds a TLS edge, a private load balancer, explicit forwarding trust, and environment/file-based secrets. It uses an externally provisioned authenticated TLS MongoDB replica set. Atomic MongoDB rate-limit buckets are shared across API replicas; the local default and HA drill topologies remain development profiles. See the [production runbook](operations-testing-and-runbook.md#production-configuration-and-secrets).

Operational monitoring uses private per-process exporters on port 9101, Prometheus/Alertmanager profiles, and a separate scheduled snapshot service. Snapshots use one MongoDB snapshot transaction, authenticated encrypted archives, and isolated count/allocation/invariant verification. The encryption private key is available only during recovery. See the [HA and recovery runbook](operations-testing-and-runbook.md#ha-monitoring-backups-and-recovery-targets).
