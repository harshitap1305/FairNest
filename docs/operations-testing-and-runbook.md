# Operations, Testing & Runbook

This guide covers environment configuration, Docker Compose and native local execution, operational CLI scripts, verification checklists, failure recovery procedures, and the complete automated test inventory.

## Account email delivery

Set `APP_URL` to the public frontend origin and configure `SMTP_HOST`, `SMTP_PORT`, `SMTP_FROM`, optional `SMTP_USER`/`SMTP_PASSWORD`, and `SMTP_STARTTLS` / `SMTP_USE_TLS` (see `.env.example`). STARTTLS normally uses port 587 (`true` / `false`); implicit TLS normally uses port 465 (`false` / `true`). Both modes verify certificates; a private CA can be supplied with `SMTP_TLS_CA_FILE`. Production rejects plaintext SMTP and conflicting TLS modes. Run `python -m app.email_worker` to dispatch activation and password-reset links. Compose starts it as the separate `email_worker` service. Without an SMTP host, unexpired messages remain queued; expiry cleanup still runs in both workers. Super admins can download all imported activation links or use **Resend activation** on an invited user, which also downloads the replacement link for local demos. Password reset requires email delivery.

The outbox claims messages only when a sender is free, sends at most `EMAIL_CONCURRENCY` messages at once, and bounds each entire send by `EMAIL_SEND_TIMEOUT_SECONDS`. Lease ownership tokens prevent an old sender from overwriting a reclaimed message. Failures retry with backoff and store only error types, never exception messages containing links or credentials. Secret payloads are cleared after delivery or expiry, including messages waiting for a future retry. Delivery is at least once after a process crash; messages carry a stable Message-ID. Do not publish downloaded activation files.

## Worker scheduling and recovery

Lifecycle jobs run independently every 30 seconds after their previous run completes, with a separate 10-minute invariant job. Each job has its own timeout and error boundary. Email delivery runs in its own process, so SMTP outages cannot stall room expiry, release scheduling, cascade, or settlement. A timed-out job is cancelled; transaction context managers roll back unfinished writes. Durable database state is retried on the next run or process restart.

Each reminder commits its completion marker and every pending member's in-app notification in one transaction. A partial failure rolls back the whole reminder. The unique notification identity `(allotment_id, user_id, reminder_generation)` prevents duplicates. Manual hold extension advances the generation and re-arms reminders. Existing completed legacy reminders are retained.

Inspect `job_locks` records named `worker:<job>` and `email_worker:<job>` for `started_at`, `last_success_at`, `last_failure_at`, `last_failure_type`, `last_duration_seconds`, and run/success/failure counts. `RUNNING` without a recent finish can indicate interruption; a later run replaces it. Independent `worker_heartbeat` and `email_worker_heartbeat` records update every 10 seconds. Heartbeats indicate process liveness; inspect individual job success times to establish progress.

The `email_outbox` record stores queue counts, the number of pending retries, the oldest pending creation time, and SMTP configuration status every 10 seconds. Individual outbox rows expose attempts, next retry time, last failure time, and error type. Records describe the latest run across replicas, not a per-instance history. A crashed sender's work becomes claimable after its lease expires (at least 120 seconds, and longer than the configured send timeout). SMTP delivery remains at least once: a crash after server acceptance can cause a duplicate with the same Message-ID.

---

## 1. Environment Configuration (`.env`)

Copy [`.env.example`](../.env.example) to `.env` at the repository root and update `JWT_SECRET` for non-local environments:

| Variable | `.env.example` / Compose Value | Code Default (`config.py`) | Purpose |
|---|---|---|---|
| `MONGO_URI` | `mongodb://mongo:27017/?replicaSet=rs0` | `mongodb://localhost:27017/?replicaSet=rs0` | Replica-set URI required for `session.with_transaction()`. |
| `MONGO_DB` | `hostel_allotment` | `fairnest` | Target MongoDB database name. |
| `JWT_SECRET` | `change-me-to-a-long-random-string-at-least-32-chars` | Change-me placeholder | HS256 signing key for 15m access tokens. |
| `JWT_ACCESS_MINUTES` | `15` | `15` | Access token TTL in minutes. |
| `REFRESH_DAYS` | `7` | `7` | Refresh cookie + DB `rt_ttl` lifetime in days. |
| `COOKIE_SECURE` | `false` (`true` behind HTTPS) | `False` | Sets `Secure` attribute on `refresh_token` cookie. |
| `CORS_ORIGINS` | `http://localhost:5173` | `http://localhost:5173` | Comma-separated allowlist for CORS & CSRF Origin check. |
| `FREEZE_HOURS_DEFAULT` | `48` | `48` | Default unanimous confirmation window when creating cycles. |
| `LOG_LEVEL` | `INFO` | `INFO` | `structlog` JSON verbosity. |
| `BOOTSTRAP_SUPER_ADMIN_EMAIL` | `admin@iitbhilai.demo` | `""` | Default bootstrap hint email. |
| `ALLOWED_EMAIL_DOMAINS` | `iitbhilai.demo` | `""` | Optional comma-separated institutional email domain whitelist. |
| `C_INIT` / `C_MIN` / `C_MAX` | *(optional env overrides)* | `3` / `0` / `10` | Fairness credit initial value and hard clamp bounds. |
| `MIN_WINDOW_MINUTES` | *(optional env override)* | `60` | Minimum allowed scheduled open-to-close window length. |
| `EMAIL_CONCURRENCY` / `EMAIL_BATCH_SIZE` | `4` / `100` | `4` / `100` | Parallel SMTP sends per email process and maximum claims per dispatch batch. |
| `EMAIL_SEND_TIMEOUT_SECONDS` / `EMAIL_POLL_SECONDS` | `30` / `5` | `30` / `5` | Whole-send deadline and delay after each batch. |
| `WORKER_JOB_TIMEOUT_SECONDS` | `60` | `60` | Deadline for each lifecycle job; email batch deadline also allows its configured bounded sends to finish. |
| `HOLD_REMINDER_HOURS` | `6` | `6` | Worker sends a one-time `HOLD_EXPIRING_SOON` reminder to non-accepted members when a hold has this many hours left. `0` disables reminders. |

---

## 2. Running the Stack

### Option A: Docker Compose (Local Development Stack)

[`docker-compose.yml`](../docker-compose.yml) defines 5 services (`mongo`, `backend`, `worker`, `email_worker`, `frontend`):

```bash
# Build & launch MongoDB rs0 (with automated rs.initiate()), API, lifecycle worker, email worker, and Nginx+SPA
make up
# Or: docker compose up --build -d

# Seed initial SUPER_ADMIN + demo dataset (4 hostels, 100 beds, 300 students)
make seed

# Tail API & Worker structured JSON logs
make logs

# Tear down stack and volumes cleanly
make down
```

- **Frontend UI:** `http://localhost:5173` (Nginx serves SPA and proxies `/api/` → `backend:8000`).
- **Backend API Direct:** `http://localhost:8000/api/v1/health/ready`.

### Option B: Native Local Development

Requires a running MongoDB instance initialized as replica set `rs0` (`mongod --replSet rs0` + `rs.initiate()`):

```bash
# 1. Backend API
cd backend
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000 --no-proxy-headers

# 2. Background Worker (separate terminal)
cd backend
python -m app.worker

# 3. Email worker (separate terminal)
cd backend
python -m app.email_worker

# 4. Frontend Dev Server (Vite proxies /api -> localhost:8000 via vite.config.js)
cd frontend
npm install && npm run dev
```

---

## 3. Operational CLI Scripts (`backend/scripts/`)

| Script | Purpose & Usage | Exit Behavior |
|---|---|---|
| [`create_super_admin.py`](../backend/scripts/create_super_admin.py) | Bootstraps or promotes a `SUPER_ADMIN` user (`--email`, `--password`, `--name`, or interactive prompt; enforces ≥12-character password) and initializes indexes/validators. | Exits `0` after idempotent upsert. |
| [`load_demo_data.py`](../backend/scripts/load_demo_data.py) | Seeds 4 hostels (`BH1`, `BH2`, `GH1`, `GH2`), 5 floors each (~100 total beds), and 300 active demo students (`student1@iitbhilai.demo`–`student300@iitbhilai.demo`, password `demo_password_123`) with initial credit accounts (`3`). | Exits `0` idempotently. |
| [`verify_allocation.py`](../backend/scripts/verify_allocation.py) | Standalone cryptographic Round-1 verifier:<br>`python scripts/verify_allocation.py --cycle <CYCLE_ID>` | Prints `seed_ok`, `input_ok`, `output_ok`, hashes; exits `0` on full pass, `1` on tamper/mismatch. |
| [`check_invariants.py`](../backend/scripts/check_invariants.py) | Audits all 6 global DB invariants (`HELD`/`CONFIRMED` room exclusivity + capacity, single `is_live` per room, single `MAIN` run per cycle, credit `[C_MIN, C_MAX]` bounds, 100% `ACCEPTED` on `CONFIRMED` allotments, ≤1 `ACCEPTED` membership per `(cycle_id, user_id)`). | Prints `All invariants OK ✓` (`0`) or lists violations (`1`). |

---

## 4. Production Deployment & Lifecycle Runbook

### Production configuration and secrets

The default and HA Compose files are local development/drill profiles with unauthenticated MongoDB and loopback-only published ports. Use [`docker-compose.production.yml`](../docker-compose.production.yml) for the production template. It provides two APIs, separate workers, a private load balancer, and an HTTPS frontend. It connects to an **externally provisioned authenticated TLS MongoDB replica set**; it does not provision that database, DNS, certificates, or an SMTP account.

Start from the configurable placeholders:

```bash
cp .env.production.example .env.production
python backend/scripts/create_production_secrets.py
```

Edit `.env.production` with the real `APP_HOST`, matching HTTPS `APP_URL` / `CORS_ORIGINS`, `SMTP_HOST`, `SMTP_FROM`, `SMTP_USER`, port, and TLS mode. Fill `.secrets/mongo_uri` with the provider's application URI and `.secrets/smtp_password` with the SMTP password. The generator creates a random JWT signing secret and refuses to overwrite existing files. For an IP-authorized trusted SMTP relay, leave both user and password empty. Supply a valid certificate covering `APP_HOST` in `.secrets/tls.crt` and its private key in `.secrets/tls.key`; arrange certificate renewal externally. No real provider credentials are included in the repository.

Keep `.secrets` mode **0700**. Generated files are mode **0644 inside that private directory**, so Compose's read-only file binds are readable by the API's non-root UID 1001 while other host users cannot traverse the directory. Compose does not remap the ownership of file-backed secrets ([Docker secret mount reference](https://docs.docker.com/reference/compose-file/container-spec/#long-syntax-2)). Preserve this private parent when moving the files; if using another secret manager, make its mounted files readable by UID 1001. Keep the TLS private key mode 0600 (read by the root Nginx master). Both environment files and `.secrets/` are ignored by Git.

`JWT_SECRET`, `MONGO_URI`, and `SMTP_PASSWORD` accept either a direct environment value or a corresponding `*_FILE`, never both. The production template mounts files at `/run/secrets/`; the example uses local paths for host-side preflight. Plain values can instead be configured in a private `.env` for native execution. Production settings reject placeholder secrets/domains, insecure cookies, non-HTTPS origins, absent proxy trust, process-local limits, unauthenticated/unverified MongoDB, and incomplete SMTP settings. Development still supports missing SMTP and HTTP.

Create the MongoDB application user with **readWrite and dbAdmin on `MONGO_DB` only**. These support application writes, indexes, and collection validators; do not use a root/admin account. Require TLS and password authentication on every database member, use a trusted certificate chain, and firewall database ingress to the deployment's egress addresses. Use `authSource` and replica-set/provider options appropriate to the account. The production Compose file publishes no API, load-balancer, or database ports; only the frontend's 80/443 are public. Backups, restore drills, monitoring, and MongoDB availability remain deployment responsibilities.

Validate before launch, from an environment containing the backend requirements:

```bash
# Offline settings and secret-file validation; sends no mail.
python backend/scripts/check_production.py --env-file .env.production

# Optional connectivity/role check and explicit token-free email probe.
python backend/scripts/check_production.py --env-file .env.production --check-db --smtp-to operator@your-domain.edu

docker compose --env-file .env.production -f docker-compose.production.yml config --quiet
# After configuring the real services and certificates:
docker compose --env-file .env.production -f docker-compose.production.yml up --build -d
```

The example intentionally fails application preflight until placeholders are replaced. A probe confirms SMTP acceptance; **verify arrival in the recipient mailbox separately**. Configure the provider's verified sender/domain and required SPF/DKIM/DMARC records, then test activation and password reset with a disposable account. Delivery retries and outbox health remain available in `job_locks` / `outbox`. Never use real activation links as transport probes.

For a private CA, set `MONGO_TLS_CA_FILE` / `SMTP_TLS_CA_FILE` to readable bundle paths. A Compose override must mount those bundles into **both APIs and both workers** and use their container paths; host preflight needs the corresponding host paths. Never disable certificate or hostname verification. To rotate secrets, replace the source files, recreate the API/worker containers, and account for existing JWT/session invalidation; restart the edge after certificate renewal.

### Proxy trust and shared rate limits

The production edge overwrites incoming forwarding headers. Its private address is `172.30.0.3`; only that address may reach the internal load balancer (`172.30.0.4`). APIs trust only `172.30.0.4/32`, validate the forwarding chain, and remove raw forwarding headers before routing. Adjust both proxy configuration and trusted CIDRs together if the subnet conflicts with the host. An additional public CDN/load balancer needs a separately reviewed trust configuration; the current edge treats its TCP peer as the client.

Use `python -m app.server` for production; it disables Uvicorn's independent proxy-header handling. Native `uvicorn` commands must include `--no-proxy-headers`. Production rejects HTTP application traffic except loopback readiness/liveness checks. Refresh/logout require an allowed `Origin` header in production, including scripted requests. The HTTPS frontend adds HSTS, a CSP compatible with the current MUI styles and Google Fonts, framing protection, and a no-referrer policy. Access logs at both Nginx hops omit query strings and referrers so activation/reset tokens do not enter those logs.

`RATE_LIMIT_BACKEND=mongo` is the default and mandatory in production. Atomic, server-clock token buckets share IP and identifier budgets across API replicas and restarts. SHA-256 keys omit raw emails/IPs from bucket documents, and `expires_at` has a TTL index. A rate-store failure returns `503 RATE_LIMIT_UNAVAILABLE`; there is no process-local fallback. `memory` remains an explicit development option. Limits retain their existing login/identifier/sensitive-operation budgets; capacity measurements need a fresh run with this shared-store overhead and the production proxy topology.

### Pre-Release Checklist (Before Opening a Hostel Cycle)
1. Confirm `GET /api/v1/health/ready` returns `{"status": "ok", "db": "connected"}` and `worker` is running (`run_invariant_check` runs every `10m`).
2. Room capacity changes are rejected while any release has live inventory for that room (`409 ROOM_IN_LIVE_RELEASE`), including available or blocked rooms. Change capacity after closing/settling the release; historical inventory snapshots retain their original capacity. Verify physical rooms on [`/warden/rooms`](features.md#3-warden-workflows-warden-plus-admin--super_admin) (`ACTIVE` vs `MAINTENANCE`).
3. Verify any accessibility priority requests in `/warden/accessibility` **before** `close-window` runs (because Tier `0` vs Tier `1` is snapshotted onto `SUBMITTED` applications at `close-window`).
4. Ensure overlapping cycles on the same physical rooms are closed/settled (`is_live: false`), avoiding `409 ROOM_IN_LIVE_RELEASE`.

### Incident Recovery Procedures

| Incident | Diagnosis | Recovery Procedure |
|---|---|---|
| **Allocation failed mid-flight leaving cycle in `ALLOCATING`** | Check `backend` JSON logs by `X-Request-ID`. | `allocation_service.run_allocation` contains an `except:` rollback to `APPLICATIONS_CLOSED`. If the container was `SIGKILL`ed before reaching `except:`, verify no `MAIN` run was inserted in `allocation_runs`, then safely reset `cycles.status` back to `APPLICATIONS_CLOSED` via mongosh and retry `/allocate`. |
| **Room reported unsafe / uninhabitable after allotment** | Student reports maintenance emergency on `HELD` or `CONFIRMED` room. | Do **not** toggle maintenance first (`409 ROOM_BUSY`). Open `/warden/allotments` and choose **Revoke and block room** with an audit reason (≥10 chars). This atomically marks the room `MAINTENANCE`, its live inventory `BLOCKED`, and the allotment `REVOKED`, then reinserts the displaced group without a credit penalty. Cascade runs after commit and can offer another eligible room. Ordinary **Revoke** keeps the room available and is not the unsafe-room recovery action. |
| **Student group stuck awaiting 1 confirmation before deadline** | Roommate has temporary connectivity/travel issue. | Worker automatically applies one `+10m` grace extension when expired if a member is still `PENDING`. If more time is required, Warden/Admin can click **Extend Hold** (+1–72h, once per allotment) in `/warden/allotments`. |
| **Audit hash check (`verify_allocation`) fails** | Compare `computed_input_hash` vs `stored_input_hash` and `seed_ok`. | Inspect `audit_logs` around cycle `RUN_ALLOCATION`, `CLOSE_WINDOW`, and user accessibility updates. Never manually mutate `applications.weight`, `tier`, or `ranked_choices` after `APPLICATIONS_CLOSED`. |
| **Account locked after failed logins** | Student hit 5 wrong passwords (`LOCKED` for 15m). | Wait 15m or unlock immediately in `/admin/users` (`PUT /api/v1/admin/users/{id}/unlock`). |
| **Suspected session hijacking (`TOKEN_REUSE`)** | `audit_logs` contains `TOKEN_REUSE_DETECTED`. | Reuse detection already revoked the entire refresh token family; instruct the user to change password (`POST /auth/change-password`) which bumps `token_version` globally. |

---

## 5. Testing, Linting & Build Verification

### Full Automated Test Inventory (**63 Verified Tests**)

| Suite | File | Count | What Is Verified |
|---|---|---|---|
| **Backend Unit — Allocator** | [`test_allocator.py`](../backend/tests/unit/test_allocator.py) | `10` | Weighted RSD determinism, statistical weight bias (`10 > 0`), Tier-0 isolation, natural room sort (`21 < 201`), `FLOOR` lowest-room pickup, `EXACT` vs `AT_MOST`, spare-capacity fallback, `reinsert=True` cascade precedence without re-randomization, `compute_weight` (`MEAN`/`MIN`/`MAX`), `apply_carry_over`. |
| **Backend Unit — Fairness** | [`test_fairness.py`](../backend/tests/unit/test_fairness.py) | `5` | Rank deltas, fallback `+1`, `UNALLOTTED +2`, `FORFEITED -2`, `LATE_CANCELLED -1`, `REVOKED 0`, clamping `[0, 10]`, Jain index equality/dispersion. |
| **Backend Unit — Parser** | [`test_room_parser.py`](../backend/tests/unit/test_room_parser.py) | `4` | Comma/newline room tokenization, `:capacity` override parsing, duplicate detection, invalid token & `>200` cap rejection. |
| **Backend Integration — Lifecycle** | [`test_allotments.py`](../backend/tests/integration/test_allotments.py) | `5` | End-to-end Round-1 allocation, commit–reveal audit verification (`seed_ok`, `input_ok`, `output_ok`), zero-payment unanimous confirm (`HELD → CONFIRMED`), decline cascade refill, self-cancel & cutoff guard, idempotent cycle credit settlement (`credit_ledger`), admin revoke rescue (`reinsert=True`), worker auto-grace extension (`try_extend_grace`) + expiry cascade. |
| **Backend Concurrency** | [`test_concurrent_accept.py`](../backend/tests/concurrency/test_concurrent_accept.py) | `3` | Concurrent `asyncio.gather` member accepts promote cleanly once (`CONFIRMED`), `accept + decline` race preserves room integrity without double-booking, concurrent `Idempotency-Key` replay & payload conflict (`409 IDEMPOTENCY_CONFLICT`). |
| **Backend Security & RBAC** | [`test_rbac.py`](../backend/tests/security/test_rbac.py) | `5` | Student `404` IDOR concealment on cross-hostel rooms/cycles/groups, Warden `403 HOSTEL_SCOPE_DENIED`, global vs scoped Auditor visibility, last active `SUPER_ADMIN` `409 LAST_SUPER_ADMIN` lockout protection, refresh token family revocation on replay (`401 TOKEN_REUSE`). |
| **Backend Unit — Insights** | [`test_insights.py`](../backend/tests/unit/test_insights.py) | `6` | Demand counts (first choice, top-3, `1/rank` score, levels), draft/withdrawn exclusion, 3-application anonymity threshold, fill-rule-aware size competition, cascade-order waitlist position. |
| **Backend Unit — CSV** | [`test_csv_export.py`](../backend/tests/unit/test_csv_export.py) | `3` | Formula-injection neutralisation, plain values/negative numbers untouched, quoting of commas and newlines. |
| **Backend Integration — Notifications** | [`test_notifications.py`](../backend/tests/integration/test_notifications.py) | `3` | Mark-all-read isolation and idempotency, per-type summary, `?type=` filter and limit, `404` for malformed/foreign ids. |
| **Backend Integration — Reminders** | [`test_hold_reminders.py`](../backend/tests/integration/test_hold_reminders.py) | `3` | Reminder only to `PENDING` members, single send under repeated passes, window/status filtering, opt-out with `0` hours. |
| **Backend Integration — Account Security** | [`test_account_security.py`](../backend/tests/integration/test_account_security.py) | `2` | Current-device flag & ordering, per-device revoke, own-only security activity feed. |
| **Backend Integration — Insights API** | [`test_insights_api.py`](../backend/tests/integration/test_insights_api.py) | `3` | Demand hidden until 3 applications, hostel scope `404`, waitlist positions after a real allocation. |
| **Backend Integration — Exports** | [`test_exports.py`](../backend/tests/integration/test_exports.py) | `3` | Roster CSV content/order/status filter, injection-safe names, staff scope `403`, audit-log CSV. |
| **Backend Integration — Overview** | [`test_overview.py`](../backend/tests/integration/test_overview.py) | `2` | Per-cycle counts before/after allocation, 6h expiring-hold window via the test clock, hostel scoping and student `403`. |
| **Simulator Determinism** | [`test_determinism.py`](../simulator/tests/test_determinism.py) | `6` | Same-seed bit-identical replay, zero payment references, cascade waitlist refill consistency, multi-cycle bounded credit invariants, scenario config loading. |

### Execution Commands

```bash
# Containerized CI test run (spins up isolated Mongo rs0 + backend pytest via docker-compose.test.yml)
make test

# Native backend pytest (requires local MongoDB rs0 at MONGO_URI)
cd backend && pytest -v

# Native simulator pytest (no DB required)
cd simulator && PYTHONPATH=../backend:. pytest -v

# Linters & Frontend Production Build
make lint
cd frontend && npm run build
```

### Continuous Integration

[`.github/workflows/ci.yml`](../.github/workflows/ci.yml) runs on every push to `main` and on pull requests:

- **backend**: starts a single-node `mongo:7` replica set, installs `backend/requirements.txt` on Python 3.11, runs the full backend suite and the simulator tests.
- **frontend**: `npm ci`, `npm run lint`, `npm run build` on Node 20.

---

**Related:** [System Architecture](architecture.md) · [Data Model & Invariants](data-model-and-invariants.md) · [Simulator & Fairness Analysis](simulator-and-fairness-analysis.md)

## Performance diagnostics and reproduction

`MONGO_MAX_POOL_SIZE` (100), `MONGO_MIN_POOL_SIZE` (0), `MONGO_MAX_CONNECTING` (2), and `MONGO_WAIT_QUEUE_TIMEOUT_MS` (5000) configure each driver's server pool. These explicit settings take precedence over equivalent URI options. Phase 3 capacity runs override the minimum and simultaneous connection creation limits to 8 on the recorded 20-logical-CPU native host; application defaults remain conservative.

`PERFORMANCE_DIAGNOSTICS=false` keeps timing headers off by default. Enable it for a controlled measurement to receive `Server-Timing`, `X-DB-Commands`, and `X-Transaction-Retries`. Component times overlap: transaction and shared-work waits include database work. `server` in the header ends at response start, while the Prometheus server histogram measures the complete response. The load report's `outside_app` remainder includes connection setup, load-client work, transport, server scheduling before ASGI, and response-body handling; it is not a direct queue measurement. Operation counters are separate from duration samples. Shared work's database time is attributed to its initiating request.

`/api/v1/metrics` also exports per-route component histograms, response byte totals, and operation counters, using route templates rather than raw URLs. The 150 ms bucket supports the availability threshold. Scrape each API process separately. Generated per-case `.prom` snapshots retain the before/after counters for investigation; JSON summaries are committed.

Install `backend/requirements-evaluation.txt` for the optional independent driver. Use `make evaluate-performance` for the measured eight-process profile, or invoke `backend/scripts/evaluate_system.py` with `--driver shared|users|aiohttp`, `--api-instances 2..8`, `--allocation-runs 0..10`, `--distinct-accepts`, and `--load-only`. The drill creates only synthetic databases and loopback servers, and removes its temporary data/processes on exit. The default driver is now `users`; explicitly pass `--driver shared` to reproduce the original load-client topology. Eight-process native measurements do not validate the two-API HA Compose topology or Nginx routing.
