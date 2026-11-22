# System tests, load and recovery evidence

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
