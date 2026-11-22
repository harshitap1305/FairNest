# System tests, load and recovery evidence

The initial drill below is historical. Later phase sections record subsequent fixes, current regression counts, and remaining verification limits.

## Scope

The local drill used macOS 26.3.1 arm64, 8 logical CPUs, Python 3.11.15, MongoDB 7.0.23, three native MongoDB replica-set nodes, and two single-process Uvicorn instances over loopback TCP. The replica-set election timeout was 2 seconds. All accounts and bookings were synthetic; no application database or real emails were used. API/database/driver replicas share one machine, so these are reproducible local measurements rather than production capacity claims.

Run `make evaluate-system` with `mongod`, `mongodump`, and `mongorestore` available. The script creates disposable directories and servers on ports 27220–27222 and 28220–28221, then terminates its children and removes those data directories. [Raw final results](../evaluation/system-final/results.json) are committed. Earlier [baseline](../evaluation/system-baseline/results.json), [serialization run](../evaluation/system/results.json), and [contention-tuned run](../evaluation/system-tuned/results.json) remain available; variation between short runs is not treated as causal evidence.

## Load measurements

Browsing uses a 50-room, 100-bed release. The scale case has 5,000 students and 1,500 rooms; the API returned **all 1,500**, after removing the previous 1,000-document truncation. Burst cases maintain the stated number of in-flight requests without think time. Paced cases stagger 100/200 users, each issuing ten requests with one second of think time. Latency excludes think time but includes the HTTP round trip.

Acceptance uses two independent 50-room releases with two-member groups. The 100-concurrency case sends 100 distinct member accepts. The 200-concurrency case sends each of another release’s 100 member accepts twice, exercising idempotency and concurrency; it is not 200 distinct new bookings. All 100 room allotments across the two releases confirmed.

| Case | Load | Requests | p50 ms | p95 ms | p99 ms | Errors |
|---|---|---:|---:|---:|---:|---:|
| browse_project_scale_cold | 100 in flight | 600 | 333.4 | 3481.2 | 4708.6 | 0 |
| browse_user_paced | 100 users, 1 s think | 1000 | 5.3 | 9.8 | 24.5 | 0 |
| browse_user_paced | 200 users, 1 s think | 2000 | 4.7 | 9.6 | 21.2 | 0 |
| browse_project_scale_warm | 100 in flight | 2000 | 313.7 | 2055.0 | 4328.1 | 0 |
| browse_project_scale_warm | 200 in flight | 2000 | 570.0 | 3239.8 | 4885.8 | 0 |
| browse_5000_students_1500_rooms | 100 in flight | 400 | 928.5 | 1095.0 | 1425.3 | 0 |
| accept_group_holds | 100 in flight | 100 | 1384.0 | 2244.9 | 2400.4 | 0 |
| accept_group_holds | 200 in flight | 200 | 1699.7 | 2373.4 | 2595.1 | 0 |

**The unrestricted latency target is not met.** Paced browsing passes both the 300 ms API and 150 ms availability targets, but saturation bursts and simultaneous accepts exceed them. They remain explicit performance failures; the paced result is not substituted for the burst result. All measured requests returned successfully and the invariant scans found no violations. Further work should profile pool/queue behavior and transaction contention under the intended deployment’s request rate and hardware.

Room-list responses now use direct ORJSON serialization to avoid redundant generic JSON encoding. Acceptance no longer writes one shared cycle counter for every room: finalization already writes every remaining HELD allotment in its transaction, so its writes conflict directly with member acceptance. A real-database acceptance/finalization race regression checks this coordination. The measurements still show substantial accept burst latency; the optimization is not presented as solving the target.

## Allocator, indexes and recovery

- Pure allocation of **1,000 applications against 1,500 rooms**, ten seeds: p95 **4.87 ms**, maximum **4.97 ms**, meeting the 5-second pure-computation target. This excludes database commit and HTTP time.
- `explain(executionStats)` on user ID lookup, cycle inventory/status, and active application allotment queries found **no collection scans**. Examined/returned documents were 1/1, 50/50, and 1/1 respectively. These three checks do not establish that every query is indexed.
- Forced primary step-down: a different primary appeared in **1.32 s**; **100/100 confirmed allotments** remained.
- Killing the primary process: reads recovered in **2.04 s**, and **100 confirmed allotments** remained after restarting that node.
- Killing one API: the survivor returned **HTTP 200** in **13.7 ms**. The failed API became ready again after **1.09 s**. The native drill explicitly addresses the surviving instance; it does not measure Nginx routing failover.
- Worker kill/restart: a newly seeded overdue hold was processed after **0.61 s**. The invariant scan remained clean. This tests durable backlog recovery; it does not claim that the kill landed at a particular instruction inside an expiry transaction. Separate injected-failure tests verify rollback.
- Actual `mongodump`/`mongorestore`: a **137,399-byte** archive restored in **4.48 s**. **150/150 allotments** were restored with no invariant violations. This is a local logical backup, not a point-in-time recovery guarantee.

## Verification status

- The complete backend suite passed **178 tests** after adding release scheduling/reopening, physical-room overlap, allocation rollback, pending role activation/revocation, acceptance/finalization races, generated allocator properties, and the real-database simulator cross-check.
- The simulator suite passed **18 tests**, including confidence interval construction, sweep coverage, exact bed budgets, student group share, shared Zipf popularity, invalid-application credits, static-order behavior, and byte-identical CSV regeneration.
- Two subsequently added operational integration tests cover automatic worker settlement and a 1,500-room API response. Prometheus exposition is tested separately in process without a live database. **Their live-database run was not executed because the permission request was declined.** They must not be counted as passed.
- Frontend tests/lint/build passed in the preceding bug-fix pass; they are unchanged by this evaluation stage.
- `docker-compose.ha.yml` parses successfully using `FAIRNEST_ENV_FILE=.env.example docker compose -f docker-compose.ha.yml config --quiet`. It provides three MongoDB nodes and two APIs behind Nginx. Docker runtime behavior was not exercised here because the measured drill used native processes.

## NFR status

| Requirement | Evidence | Status |
|---|---|---|
| Inventory correctness/concurrency | 200-way room-hold test; accept loads; clean invariant scans | Passed in tested cases |
| Deterministic allocator / 1,000-app computation | Property tests, DB/simulator cross-check, <5 ms p95 computation | Passed |
| 100-user latency, paced browsing | 9.8 ms p95, 1 s think time | Passed for this workload |
| 100/200 in-flight burst latency | 2–3.5 s browsing tails; >2 s accept tails | Not met |
| 5,000 students / 1,500 rooms | Full response, no errors; burst p95 ~1.1 s | Correctness passed; latency not met |
| Majority durability / elections | Confirmed counts preserved through elections and primary restart | Passed locally |
| Logical restore | 150/150 records and invariant check | Passed locally |
| Monitoring | Per-process request histogram/counter; worker heartbeat; operational tests pending | Implemented, partial verification |
| HA deployment topology | Compose syntax check, native recovery results | Docker runtime unverified |
| Real email, usability study, dependency advisory remediation | Not part of these synthetic drills | Not validated |

The API metrics endpoint is `/api/v1/metrics`; labels contain method/status rather than student IDs or resource URLs. Scrape each API separately. The worker now automatically settles CLOSED cycles and writes a heartbeat. The final native drill ran with these worker changes, but the dedicated new operational assertions still require an approved regression run.

## Phase 1 room safety verification — 22 November 2026

The subsequent full backend run passed **198 tests**, including the two operational tests previously reported as unrun. This supersedes their pending verification status above. The run used Python 3.12 and a disposable loopback MongoDB 8.0.21 single-node replica set; the CI Python 3.11/MongoDB 7 environment was not executed in this local verification.

The 17 new cases in `tests/integration/test_room_safety.py` cover unsafe-room revocation for HELD and CONFIRMED allotments, replacement offers on other rooms, zero-penalty settlement, transaction rollback and retry after notification/audit failures, atomic maintenance toggles, concurrent acceptance/cascade, role and hostel scope, capacity-edit rejection for all live inventory states, historical capacity preservation, and a controlled release-opening/capacity-edit race.

The warden UI now exposes **Revoke and block room** separately from ordinary **Revoke**. The new command atomically marks the room MAINTENANCE, its inventory BLOCKED, and the allotment REVOKED before cascade. Release opening snapshots and locks room descriptors transactionally, coordinating with catalogue edits. No database migration is required; `rooms.inventory_revision` is initialized by its first atomic increment.

Frontend tests, ESLint, and the production build passed under Node 18.19.1. All seven changed Python files pass Ruff and Black; `git diff --check` passes. Browser interaction was not exercised. The load measurements above were not rerun by this phase, so the recorded latency failures remain open.

## Phase 2 worker reliability verification — 22 November 2026

Email now runs in a separate `app.email_worker` process. Lifecycle jobs have independent schedules, timeouts, and failure boundaries. Both workers persist heartbeat and per-job start/success/failure/duration records. Email sends have bounded concurrency and whole-send deadlines, fenced ownership leases, backoff retries, and queue health records. Expired payload cleanup runs independently of SMTP delivery and configuration.

Hold reminders commit all pending-recipient notifications and their completion marker in one transaction. A unique allotment/recipient/generation index prevents duplicates. Manual hold extension advances the reminder generation, allowing another deliberate reminder.

Verification used Python 3.12 and disposable MongoDB 8.0.21, without real SMTP or application data:

- The full backend regression run passed **217 tests**, covering all 198 preceding cases and the initial 19 phase 2 cases.
- After final email-job deadline and malformed-payload hardening, `tests/integration/test_worker_reliability.py` passed **21 tests**, including two additional malformed-payload cases. The current suite collects **219 cases**; the reliability run overlaps the regression run.
- The reliability cases cover transaction rollback on partial reminder failure and cancellation, concurrent reminder workers, extension generations, deadline rechecks, cleanup without SMTP, whole-send timeout and retry, concurrency/batch bounds, cancelled and reclaimed leases, stale-owner fencing, concurrent dispatchers, malformed payload isolation, sanitized retry/job health, failing/hung job isolation, and cleanup racing an in-flight sender.
- Native subprocess tests started both `app.worker` and `app.email_worker`, observed their independent heartbeats, verified settlement, stopped/restarted the lifecycle worker, and verified durable backlog recovery without duplicate credit settlement.
- Both standard and HA Compose configurations parse with `FAIRNEST_ENV_FILE=.env.example`; Docker container runtime was not exercised.
- All eight changed Python files pass Ruff and Black; `git diff --check` passes. Frontend and simulator sources were unchanged and were not rerun for this phase.

The Python 3.11/MongoDB 7 CI environment, real SMTP delivery, Docker HA behavior, and the earlier burst latency failures remain outside this verification.

## Phase 3 performance verification — 22 November 2026

**The unrestricted latency requirements are still not fully met.** The implementation now includes request-local profiling, query/response optimizations, allocation batching, configurable pools, and repeatable driver/topology comparisons. Existing measurements and failures are retained.

### Changes and measurement boundaries

- Pure-ASGI middleware measures complete responses and exposes bounded route-template metrics, response byte counts, and operation counts. Optional timing headers report MongoDB command/checkout time, callback retry counts, catalogue sort/encoding/compression, enrichment, and allocation phases. Header `server` time stops at response start; Prometheus server time includes the complete response. Durations can overlap and must not be added as independent components.
- Catalogue reads use an indexed projected aggregation. Identical overlapping reads share query/sort/JSON/gzip work after each caller's authentication and scope checks. Work is discarded on completion, with no TTL result cache. Overlapping requests share their read view; later non-overlapping requests fetch current state. The full 1,500-room response is preserved.
- Identical overlapping accepts for the same allotment/user share an authoritative transaction. Completed replays recheck state, and each member retains independent consent. Display enrichment uses one projected indexed-lookup aggregation. Acceptance reads expiry at transaction execution time. CAS, majority writes, and transactional confirmation remain in place.
- Round-1 allocation batches membership reads, allotment inserts, and application updates in the existing transaction while retaining individual room CAS. A failed bulk update rolls the whole allocation back, as verified by an injected-failure test.

The first instrumented complete allocation took **5,451.6 ms** for 1,000 submitted applications against 1,500 rooms and issued **4,020 database commands** (one sample). After batching, the eight-API run's complete endpoint p95 was **1,872.3 ms** across three fresh seeded runs, issuing **1,023 commands** per allocation. This includes authentication, snapshot loading, computation, commit, and HTTP response; seed setup is outside timing. Three samples are limited evidence rather than a stable capacity estimate. Pure allocator timings remain separately recorded.

### Eight-API independent-driver capacity check

The host reports 20 logical CPUs, Linux x86_64, Python 3.12.3, and MongoDB 8.0.21. This check used eight single-process native Uvicorn APIs, three native MongoDB nodes, `MONGO_MIN_POOL_SIZE=8`, `MONGO_MAX_CONNECTING=8`, pool maximum 100, and a 5-second checkout timeout. The independent aiohttp 3.14.5 driver preserves the original request counts, endpoints, and 100/200 concurrency. A separate additional case tests 200 distinct member accepts (100 two-member rooms). The original 200-request case still sends 100 distinct member accepts twice (50 rooms).

[Raw eight-API results](../evaluation/phase3-capacity/results.json), [four-API cross-check](../evaluation/phase3-final/results.json), [two-API per-user run](../evaluation/phase3-users/results.json), and [two-API coalescing/pool experiment](../evaluation/phase3-tuned/results.json) retain the different configurations. Topology and driver differences prevent attributing all latency changes to application code. The eight-API check ran separately from the regression suite; earlier exploratory runs shared the host with some checks.

| Case | Users / in flight | Requests | p95 ms | Target ms | Errors | Status |
|---|---:|---:|---:|---:|---:|---|
| browse_project_scale_cold | 100 | 600 | 164.1 | 150 | 0 | Not met |
| browse_user_paced | 100 | 1000 | 15.6 | 150 | 0 | Pass |
| browse_user_paced | 200 | 2000 | 16.5 | 150 | 0 | Pass |
| browse_project_scale_warm | 100 | 2000 | 83.7 | 150 | 0 | Pass |
| browse_project_scale_warm | 200 | 2000 | 112.3 | 150 | 0 | Pass |
| browse_5000_students_1500_rooms | 100 | 400 | 186.1 | 150 | 0 | Not met |
| accept_group_holds | 100 | 100 | 173.4 | 300 | 0 | Pass |
| accept_group_holds | 200 | 200 | 312.7 | 300 | 0 | Not met |
| accept_200_distinct_members | 200 | 200 | 292.5 | 300 | 0 | Pass |

All 8,500 load requests in the eight-API check returned successfully. All **200 expected room allotments** confirmed; full 1,500-room responses and post-load/post-allocation invariant scans passed. The availability aggregation explain found no collection scan and reported the existing `_id_`, `inv_cycle_hostel_floor_status`, and `inv_cycle_room_unique` indexes. Selected find-query explains were expanded beyond the former three paths; these checks do not establish that every possible query is indexed.

The 236,001-byte scale response used about 12 KB on the wire with gzip. Availability status is read from inventory; no room-list truncation or pagination was used to achieve this reduction.

### Original shared-driver comparison remains a failure

[Fresh pre-change baseline](../evaluation/phase3-baseline/results.json) and [post-change original-driver run](../evaluation/phase3-legacy-final/results.json) both retain two APIs and the shared HTTPX pool. The latter uses the explicit pool warmup settings above and ran alongside regression tests, so it is an exploratory comparison. Its cold browse result is worse than the initial run and remains visible. The baseline scale case had one transport `ReadError`; it is not counted as a pass.

| Case | Users / in flight | Baseline p95 ms | Post-change p95 ms | Errors baseline / after |
|---|---:|---:|---:|---:|
| browse_project_scale_cold | 100 | 423.5 | 2591.0 | 0 / 0 |
| browse_user_paced | 100 | 30.6 | 18.3 | 0 / 0 |
| browse_user_paced | 200 | 65.8 | 26.6 | 0 / 0 |
| browse_project_scale_warm | 100 | 856.4 | 725.6 | 0 / 0 |
| browse_project_scale_warm | 200 | 3358.5 | 1242.5 | 0 / 0 |
| browse_5000_students_1500_rooms | 100 | 3401.1 | 2534.9 | 1 / 0 |
| accept_group_holds | 100 | 848.9 | 1092.8 | 0 / 0 |
| accept_group_holds | 200 | 1817.8 | 1101.2 | 0 / 0 |

Profiling shows substantial time outside ASGI in the shared-driver tests: for example the post-change 100-way acceptance case has about **36.4 ms** server p95 but **1,092.8 ms** client p95. The remainder includes load-client connection management/work, transport, server scheduling before ASGI, and response-body handling. The independent-driver cross-check indicates load-generator contention, but does not prove that every slow request has the same cause. These shared-driver failures are retained and are not replaced by paced or independent-driver results. The [initial exploratory profile](../evaluation/phase3-profile/results.json) preceded the separation of retry counters from duration components; its mixed retry distribution is not used for conclusions.

### Reproduction and remaining limits

Install `backend/requirements-evaluation.txt`, then run `make evaluate-performance`. Direct CLI flags select `--driver shared|users|aiohttp`, `--api-instances 2..8`, `--allocation-runs`, `--distinct-accepts`, and `--load-only`. Defaults use two APIs and persistent per-user HTTPX clients; pass `--driver shared` explicitly for the historical driver. Every run creates disposable synthetic data and loopback processes and cleans them up. Generated `.prom` snapshots and process logs stay local; committed JSON retains case summaries and their filenames.

Final backend regression: **233 tests passed**. The 14 phase 3 cases cover full streamed-response timing, request-local timing isolation, retry accounting, metric privacy, in-flight sharing/cancellation/retry, live catalogue/filter/order behavior, allocation and confirmation bulk rollback, expiry rechecks, identical-accept sharing followed by fresh replay checks, and gzip/identity equivalence. All 16 changed Python files pass Ruff and Black; `git diff --check` passes. Frontend and simulator sources were unchanged and were not rerun.

Remaining failures include the strict 150 ms cold/scale availability limit and the 300 ms original 200-request acceptance limit in the eight-API check, plus multiple failures under the original shared driver. Eight native APIs on this host are not evidence that the existing two-API Docker/Nginx topology meets these targets. Production hardware, distributed-network behavior, Docker runtime, and sustained-load capacity remain unverified. Phase 3 provides measured improvements and the tools to investigate further; it does not close every latency requirement.

## Phase 4 — Production configuration, transport, and shared limits (2026-11-22)

Production settings now reject placeholder signing secrets, insecure cookies/origins, absent proxy trust, process-local rate limiting, unauthenticated/unverified MongoDB, and incomplete or plaintext SMTP. JWT, database URI, and SMTP password accept environment values or mounted secret files. The production example deliberately contains placeholders; development continues to support HTTP and missing SMTP.

The production Compose template exposes only an HTTPS frontend (plus HTTP-to-HTTPS redirect), routes through a private load balancer to two APIs, and runs lifecycle/email workers separately. It requires an externally provisioned authenticated TLS MongoDB replica set, a real certificate, and provider settings. API Uvicorn forwarding is disabled; application middleware accepts identity only from configured immediate proxies. The public edge overwrites forwarding headers. Both proxy hops omit query strings from access logs. Frontend responses include HSTS, framing protection, and a CSP that supports the existing MUI styles and Google Fonts.

Rate limits now use atomic MongoDB token buckets shared by all replicas, with server-clock refill, protection against backwards timestamp updates, hashed keys, and TTL cleanup. A store outage fails closed with 503. The prior request budgets remain unchanged. SMTP supports certificate-verified STARTTLS and implicit TLS; a preflight CLI validates configuration and can explicitly check application-scoped database roles or send a token-free probe.

Verification uses disposable MongoDB 8.0.21, synthetic accounts, locally generated certificates, and a native Nginx 1.24.0 executable extracted under `/tmp`; no system Nginx service was installed or started. **Final backend regression: 278 passed in 185.55 seconds**, including all native transport/database checks with no skips. All 17 changed/new standalone Python files pass Ruff and Black; the shared test fixture was also exercised by the suite. All three Compose profiles pass configuration validation, the production topology exposes only the frontend ports, offline preflight accepts valid settings and rejects insecure settings without disclosing secrets, and `git diff --check` passes. Frontend JavaScript and simulator sources were unchanged and their build/tests were not rerun; the frontend proxy configuration was exercised through native Nginx.

The new checks cover:

- Valid/invalid production settings, secret loading and redaction, private secret templates/no overwrite, secure cookies, Origin enforcement, malformed/forged forwarding chains, and the HTTPS guard.
- Concurrent requests from independent database clients and two ASGI app instances sharing one budget, independent keys, refill, clock ordering, TTL/index privacy, and store failure handling.
- Real local STARTTLS and implicit-TLS SMTP authentication/delivery, delivered activation/reset links through the API, single-use rejection, new-password login, payload scrubbing, and rejection of an untrusted SMTP certificate before authentication.
- A separate authenticated TLS MongoDB replica set: application indexes/validators/writes, readWrite plus dbAdmin scoped to the application database, denial of admin user inspection, bad-password rejection, untrusted-certificate rejection, and the DB preflight.
- Both native Nginx hops: canonical HTTPS redirect, verified TLS, SPA/static/API response headers, wrong-host rejection, forwarding-header overwrite/preservation, and absence of account tokens in proxy access logs.

Native Nginx and native authenticated-Mongo tests skip when their executables are unavailable. Set `FAIRNEST_NGINX_BINARY` to run with an extracted executable; `mongod` must be on PATH for the latter test. SMTP tests use local sockets and OpenSSL-generated test certificates. The standard backend suite still requires a disposable replica set at `MONGO_URI`. CI additionally validates all three Compose profiles using example configuration.

Real provider delivery, recipient mailbox arrival, public DNS/certificate renewal, externally provisioned database availability/backups, and a production Docker deployment remain unverified. No external email was sent. The phase 3 latency failures remain open; shared rate-store and HTTPS proxy overhead require a fresh production-topology capacity run. Deployment steps and environment/secret configuration are in the [runbook](operations-testing-and-runbook.md#production-configuration-and-secrets).

## Phase 5 — HA, monitoring, and backup operations (2026-11-22)

This phase supplies a reproducible course-project operations demonstration. Docker daemon access was unavailable (`/var/run/docker.sock` permission denied; passwordless sudo unavailable). The user explicitly chose local verification with **Docker acceptance pending**. The fresh-checkout Docker driver and manual CI workflow are implemented, but their runtime results are not claimed here. Public deployment, off-host storage, external alert delivery, and production-size disaster recovery are outside this local demonstration.

### Local recovery and alert evidence

[Final drill results](../evaluation/phase5-native-final/results.json) use three disposable MongoDB 8.0.21 members, two Uvicorn API processes, independent lifecycle/email worker processes, native Nginx 1.24.0, Prometheus 2.45.3, and Python 3.12.3 on one Linux host. The checked-in HA proxy configurations are rendered only to replace container addresses and ports with loopback endpoints. Prometheus scrapes every API and worker separately; the local scrape/evaluation interval is 2 seconds, while Compose uses 10 seconds. Alert thresholds and `for` durations are unchanged. Prometheus/alert images used by CI/Compose are pinned separately; that container runtime remains unverified locally.

All browsing and booking requests go through **frontend Nginx → internal Nginx load balancer → API**, rather than directly selecting the surviving API. The synthetic dataset contains three users, two room allotments, and one MAIN allocation record. Both allotments confirmed before the injected failures. The run includes **1,773 browsing requests with zero errors** during API failure, database election, worker stops/restarts, and alert injection. Its longest request was 1.97 seconds; this recovery drill is not a latency-capacity benchmark.

| Check | Measured result | Target / outcome |
|---|---|---|
| API failure through both proxies | First successful readiness response in 0.005 s | RTO 15 s; passed locally |
| Database election under traffic | 2.03 s; both confirmed allotments preserved | RTO 30 s; no observed acknowledged loss |
| Lifecycle worker restart | 2.43 s to a new persisted/scraped heartbeat | RTO 30 s; passed locally |
| Email worker restart | 2.03 s to a new persisted/scraped heartbeat | RTO 30 s; passed locally |
| Private monitoring targets | Both APIs plus both workers scraped | 4 targets; passed locally |
| Live alerts | API target down, overdue holds, invariant violation, email backlog reached firing state | Passed; no external notifications sent |
| Encrypted snapshot | 21 collections, 7,172-byte archive | Completed locally |
| Isolated restore | 2.83 s; all captured counts, one allocation record/replay, and invariants verified | RTO 300 s; zero invariant violations |

The [earlier exploratory drill](../evaluation/phase5-native/results.json) is retained separately. Final worker recovery requires a heartbeat newer than the restart request; cached Prometheus `up` status is not accepted as recovery evidence. The report records the base commit and that the native run includes uncommitted changes.

All **11 alert rules** passed `promtool check rules` and `promtool test rules`, including injected failure conditions and a healthy case. This covers transaction/store failures, missing/stale workers, overdue holds, invariant state, email backlog, and backup failures/freshness. Four alert types also fired during the real process/database drill; the remaining types have rule-level tests rather than claimed live fault injection.

### Backup scheduling and safeguards

The [scheduler process check](../evaluation/phase5-native-final/scheduler.json) used a one-second test interval and retention of two archives: **four successful snapshots**, an injected encryption-certificate failure recorded durably, successful retry after restoring the certificate, and exactly **two retained archives**. Deployment defaults remain a 15-minute delay and 96 successful archives. This accelerated test does not claim 24 hours of continuous operation.

Backup tests verify a consistent snapshot while live state subsequently changes, BSON counts/hashes, allocation digests/replay, validator/index restoration, source/existing-destination refusal, retention only after success, encrypted archive corruption rejection, unsafe archive path rejection, private storage permissions, and production credential/TLS guards. Plaintext staging uses private scratch storage; Compose supplies tmpfs, and only encrypted archives are published to retained storage. The final private-scratch publication path additionally passed all eight focused backup/guard tests after the full regression run.

The backup RPO target is **30 minutes**, monitored from snapshot time; the restore RTO target is **five minutes for this tested synthetic dataset**. Majority-elected failover targets zero acknowledged write loss. These are documented course-project objectives, not production guarantees. The snapshot does not include database users, deployment secrets, or point-in-time oplog recovery. The supplied off-host mount overlay and external alert receivers are optional future deployment configuration, not prerequisites for the local demo.

### Regression and remaining acceptance

**Full backend regression: 289 passed in 193.32 seconds**, including the previous operational/database/TLS cases. Final focused backup/guard checks: **8 passed**. Changed/new Python files pass Ruff and Black; default, HA, production, monitoring/backup, and protected-storage-overlay Compose configurations parse successfully. Alert rules and their healthy/fault cases pass Promtool; `git diff --check` passes. Frontend JavaScript and simulator source were unchanged and were not rerun.

The remaining phase 5 gate is the **fresh-checkout Docker drill** (`make verify-operations`, after committing these files). Native success does not establish container image builds, volume ownership/tmpfs behavior, Compose DNS/routing, or Docker restart behavior. The manual HA operations workflow runs that same Docker scenario when a suitable runner is available. Earlier burst latency failures and real SMTP delivery remain separate open items. See the [course-project operations runbook](operations-testing-and-runbook.md#phase-5-ha-monitoring-backups-and-recovery-targets).

## Phase 6 — CI, browser, coverage, and documentation (2026-11-22)

This phase is limited to local course-project engineering work. **No commits, pushes, or PRs were created**; the user will commit the changes. The classmate walkthrough was explicitly excluded, so there are no invented participant results or five-minute human-usability claims. Hosted GitHub CI was not triggered; the checks below were executed locally on its intended Python/MongoDB versions.

### Current verification

[Verification metadata](../evaluation/phase6/verification.json) records Python **3.11.18**, primary test MongoDB **7.0.48**, Node **22.23.5**, Playwright **1.65.1**, and Chromium **159.0.8154.6**. The main regression used the MongoDB 7 replica set; the optional authenticated-TLS Mongo test also passed separately with the MongoDB 7 executable. These are local executable checks, not Docker runtime certification.

| Check | Current result | Evidence |
|---|---|---|
| Backend regression | **300 passed**, 296.60 s | [Coverage JSON](../evaluation/phase6/coverage-final.json), [metadata](../evaluation/phase6/verification.json) |
| Simulator regression | **18 passed** | [Metadata](../evaluation/phase6/verification.json) |
| Frontend unit harness | **1 passed** | [Metadata](../evaluation/phase6/verification.json) |
| Real browser journeys | **12 passed**, no skips, failures, retries, or flaky results | [Playwright results](../evaluation/phase6/browser-results.json) |
| Ruff / Black / ESLint / production build | Passed; Python source/tests use one 100-column policy | [Metadata](../evaluation/phase6/verification.json), [lint-only patch](../evaluation/phase6/lint-cleanup.patch) |
| Python dependency audit | **0 known advisories**, no ignored advisories | [Audit](../evaluation/phase6/backend-audit.json), [before](../evaluation/phase6/backend-audit-before.json) |
| npm dependency audit | **0 findings**; previously 4 vulnerable packages | [Audit](../evaluation/phase6/frontend-audit.json), [before](../evaluation/phase6/frontend-audit-before.json) |
| Native HA/monitoring/restore on updated stack | Passed, 4 scrape targets, 1,679 requests / 0 errors | [Current results](../evaluation/phase6/operations-regression/results.json) |
| Pure 1,000-app / 1,500-room allocation | 10 seeds; p95 **6.65 ms**, below the 5-second computation target | [Bounded synthetic benchmark](../evaluation/phase6/allocator-performance.json) |

The initial lint scan found **79 Ruff findings and 27 Black failures** with the existing formatter and configured 100-column width; the older 84/29 numbers were historical. Applying the same lint policy to the simulator exposed additional import/type-annotation cleanup. The patched formatter reformatted 29 files; the final scan is clean. The separate [cleanup patch](../evaluation/phase6/lint-cleanup.patch) contains only Python lint/format policy cleanup and the patched Black pin, and was applied and checked in a fresh local clone of base commit `8213235`. [Local handoff notes](../evaluation/phase6/cleanup-pr.txt) explain how to keep that review separate. Runtime/browser/coverage changes are excluded from that patch.

CI now checks backend/simulator lint and formatting, collects coverage, enforces the planned coverage gates, audits Python/npm dependencies without an advisory allowlist, runs frontend tests/build, and runs the browser journeys against Python 3.11/MongoDB 7. It uploads coverage and browser diagnostics. The local command equivalents passed; the hosted workflow needs the user's commit/push before its status exists. Frontend Docker builds now use Node 22, and Docker ignore files keep local modules, build products, traces, virtual environments, and environment files out of build contexts. Test MongoDB ports bind to loopback.

### Coverage before targeted tests

Coverage was measured **before adding the new policy tests**: 289 existing tests passed on the previous Python 3.12/MongoDB 8 stack. The [baseline JSON](../evaluation/phase6/coverage-baseline.json) and [baseline summary](../evaluation/phase6/coverage-baseline-summary.json) remain available. The final suite uses the updated dependencies and target Python 3.11/MongoDB 7 stack. Import/format cleanup removes one counted statement from each core module, so the raw statement counts differ slightly.

| Area | Baseline statements | Final statements | Final branches | Gate |
|---|---:|---:|---:|---:|
| Services | 80.75% | **80.75%** | **64.22%** | ≥80% statements |
| Allocator | 93.47% | **100%** | **98.21%** | ≥95% statements |
| Fairness | 92.23% | **100%** | **100%** | ≥95% statements |

[Final coverage summary](../evaluation/phase6/coverage-summary.json) contains counts and unrounded percentages. Gates explicitly enforce **statement coverage**; branch coverage is measured and exposed separately, not silently equated with statement coverage. Services already met the planned statement target. Eleven targeted cases cover previously missed settlement outcomes, neutral/unknown outcomes, missing-room and foreign-hostel choices, legacy fallback inference, missing rank metrics, and bounded credit settlement. The final branch gap in services remains visible rather than claiming complete behavior coverage.

### Browser, keyboard, layout, and accessibility

Six real journeys run in both desktop Chromium and an emulated Pixel 7 viewport, against the **built production SPA and real API/replica set**, without mocked application responses:

1. Activation with a real one-time token, then login.
2. Group creation/invitation, acceptance in a separate browser context, preference submission and persisted reload.
3. One member accepts while the allotment remains HELD; unanimous acceptance confirms for both members.
4. Warden revoke-and-block recovery marks room 101 BLOCKED and offers the next ranked room 102.
5. Hostel-scoped UI hides the foreign release, and a direct foreign resource request returns 404.
6. Keyboard room selection, actual Tab order, keyboard ranking, mobile navigation/escape/focus restoration, and document-width checks.

Axe checks with WCAG 2 A/AA and 2.1 AA tags run on sampled activation/login, dashboard, group, preferences, confirmed-allotment, isolation, and maintenance-dialog states. They found and drove fixes for invalid navigation/list structure, non-keyboard room tiles, unnamed rank controls, and desktop-only navigation. The fixes add real button/link semantics, a skip link, labeled controls, responsive drawers, and proper list-item dividers. Final scanned states have **zero axe violations** and no document-level horizontal overflow. These checks do not certify every UI state, screen-reader combination, browser engine, or physical device.

The dependency updates also required bounding the synthetic SMTP server's failed-TLS teardown on Python 3.11. Both real local TLS delivery modes and certificate rejection still pass; the certificate check was not disabled or skipped. No real SMTP email or external alert notification was sent.

### Current operational regression

The updated-stack [native drill](../evaluation/phase6/operations-regression/results.json) uses three MongoDB 7 members with a 2-second election timeout and the checked-in Nginx/alert configurations on one host. API failover through both proxies took **0.006 s**, election recovery **1.53 s**, and new lifecycle/email worker heartbeats **2.46 / 2.04 s**. Both majority-confirmed allotments survived. API-down, overdue-hold, invariant, and email-backlog alerts fired. The encrypted snapshot restored **21 collection counts and one MAIN allocation record**, replayed allocation verification, and found no invariant violations in **6.78 s**. Promtool's 11 alert rules and healthy/fault tests still pass. This small recovery workload does not establish burst throughput or production disaster recovery.

### Remaining project work after phase 6

| Priority / scope | Remaining item | Evidence and next action |
|---|---|---|
| Local handoff | Hosted CI has not run for these uncommitted changes | Local checks pass; the user should commit/push and inspect the configured workflow. No repository changes were published by this work. |
| Reported NFR limitation | Strict burst/scale availability and simultaneous-accept latency targets were not fully met | [Phase 3 measurements](#phase-3-performance-verification--22-november-2026) retain the failures. The updated stack needs a fresh capacity run before any new latency claim. Passing recovery/browser tests is not a substitute. |
| Environment-dependent verification | Actual fresh-checkout Docker HA acceptance remains unrun | [Native current-stack results](../evaluation/phase6/operations-regression/results.json) explicitly say `docker_runtime_verified=false`. Run `make verify-operations` after committing on a Docker-enabled machine if required for the submission. |
| Explicitly excluded | Human usability and unaided application within five minutes | No classmate walkthrough was conducted, per the user's instruction. Automated execution times do not prove this target. |
| Optional testing follow-up | Service branch coverage is 64.22%; only Chromium/emulated mobile was exercised | [Coverage](../evaluation/phase6/coverage-summary.json) and [browser results](../evaluation/phase6/browser-results.json) state the actual scope. Add critical failure-branch or other-browser tests if expanding the project; the planned statement gates are met. |
| Optional maintenance | Authentication audit failures are silently tolerated; FastAPI emits ORJSONResponse deprecation warnings | [`auth_service.py`](../backend/app/services/auth_service.py) uses best-effort audit writes; [`catalogue.py`](../backend/app/api/routes/catalogue.py) uses the compatible but deprecated response class. Improve failure visibility and migrate serialization in a later maintenance change. Current tests pass. |
| Deployment-only, outside the local demo | Real SMTP sender/domain/certificates, external alert receiver, and protected off-host backup storage need operator configuration | [Deployment/operations runbook](operations-testing-and-runbook.md#phase-5-ha-monitoring-backups-and-recovery-targets). Placeholders are intentional; there is no claim of public deployment, real inbox delivery, or off-host disaster recovery. |

For the course project, the requested core journeys, local safety/recovery checks, lint/audit gates, and planned statement-coverage targets now have evidence. The remaining limitations should be stated in the submission rather than presenting the project as a fully validated production service.
