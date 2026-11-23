# Verification results

The automated checks use Python **3.11.18**, MongoDB **7.0.48**, and Node **22.23.5**. All accounts, bookings and mail recipients used in testing are synthetic. [Verification metadata](../evaluation/verification/verification.json) records the final execution results. Historical measurements are retained in [the evidence archive](../evaluation/archive/README.md).

## Automated checks

| Check | Result | Evidence |
|---|---|---|
| Backend regression | 302 passed | [Test output](../evaluation/verification/backend-tests.txt) |
| Simulator regression | 18 passed | [Test output](../evaluation/verification/simulator-tests.txt) |
| Frontend unit harness | 1 passed | [Test output](../evaluation/verification/frontend-tests.txt) |
| Desktop/mobile browser journeys | 12 passed | [Browser results](../evaluation/verification/browser-results.json) |
| Ruff, Black, ESLint, production build | Passed | [Verification metadata](../evaluation/verification/verification.json) |
| Python dependency audit | 0 known advisories | [Audit JSON](../evaluation/verification/backend-audit.json) |
| npm dependency audit | 0 findings | [Audit JSON](../evaluation/verification/frontend-audit.json) |
| Native HA, monitoring and restore | Passed; 1,554 requests / 0 errors | [Drill results](../evaluation/verification/operations/results.json) |

CI runs lint/format checks, coverage gates, dependency audits, frontend tests/build, simulator tests and browser journeys on Python 3.11/MongoDB 7. Its coverage and browser artifacts are uploaded by the [workflow](../.github/workflows/ci.yml). Hosted CI results are recorded by GitHub Actions; this report records local execution.

## Coverage

| Area | Statement coverage | Branch coverage | Statement gate |
|---|---:|---:|---:|
| Services | 80.78% | 64.22% | ≥80% |
| Allocator | 100% | 98.21% | ≥95% |
| Fairness | 100% | 100% | ≥95% |

[Coverage summary](../evaluation/verification/coverage-summary.json) contains counts, exact percentages and gate results; [full coverage](../evaluation/verification/coverage.json) lists individual files. The [earlier baseline](../evaluation/archive/verification/coverage-baseline-summary.json) records allocator/fairness statement coverage before the targeted policy tests. Statement and branch coverage are reported separately.

## Browser, keyboard, layout and accessibility

Six journeys run on both desktop Chromium and an emulated Pixel 7, using the built SPA, actual API and a MongoDB replica set:

1. Activate an account with a one-time token and log in.
2. Create a group, invite and accept a member, submit preferences and reload persisted state.
3. Accept separately as each group member and confirm only after unanimous consent.
4. Revoke/block an unsafe room and offer the next ranked choice.
5. Hide foreign-hostel releases and reject direct foreign-resource requests.
6. Select and rank rooms using the keyboard, check navigation focus, mobile drawers and page width.

Axe scans sampled login, activation, dashboard, group, preferences, confirmation, isolation and maintenance-dialog screens with WCAG 2 A/AA and 2.1 AA tags. The automated checks cover these Chromium states and emulated viewports. Human task-completion time was not measured.

## Operational recovery

The [native drill](../evaluation/verification/operations/results.json) uses three MongoDB 7 members, two API instances, independent lifecycle/email workers, Nginx and Prometheus. Traffic goes through **frontend Nginx → internal load balancer → API**. It tests API failure, primary election, independent worker restarts, all four scrape targets, injected alerts, encrypted backup and isolated restore. The final drill verified 21 collection counts and one allocation record/replay, restored in **4.78 s**, and found zero invariant violations. API failover took **0.004 s**, database election recovery **1.46 s**, and lifecycle/email worker recovery **1.23 / 1.02 s**. Four scrape targets and the injected API-down, overdue-hold, invariant and email-backlog alerts were verified.

Recovery objectives are **5 minutes RTO** and a **30-minute snapshot RPO objective**; the [runbook](operations-testing-and-runbook.md#ha-monitoring-backups-and-recovery-targets) explains their scope and scheduled backups. Promtool validates all 11 alert rules with healthy/fault cases. Local SMTP tests exercise STARTTLS, implicit TLS, retries, timeouts and certificate rejection without external delivery.

Docker runtime acceptance is a separate check: run `make verify-operations` from committed files on a Docker-enabled machine. Native process tests verify the application/proxy behavior; container builds, Compose networking and volume ownership require the Docker run.

## Capacity measurements

Capacity tests ran sequentially on a 20-logical-CPU Linux host using native APIs and three MongoDB 7 members over loopback, without concurrent regression suites. Each complete run sent **8,500 requests**, returned all **1,500 scale rooms**, confirmed **200 expected allotments** and exercised three fresh 1,000-application allocation endpoint calls. All **76,500 requests** across nine recorded runs returned successfully, with clean post-load and post-allocation invariant scans.

Availability uses two projected indexed reads for inventory and room metadata. Both queries return/examine 1,500 documents without collection scans in the scale case. Inventory supplies status/capacity; the subsequent metadata read supplies names/features, so this is not a cross-collection snapshot. Only overlapping in-flight response work is shared, with fresh authentication and hostel-scope checks for each caller. Confirmation reuses the member-CAS document and its own confirmation fields, and returns after the majority transaction commits. Completed-result caching and weaker write concerns are not used.

Eight-API aiohttp p95 milliseconds, default 100 ms journal interval. The availability target is **150 ms**; acceptance is **300 ms**. Baseline and repeated final measurements use identical workload sizes.

| Case | Load | Baseline | Final | Repeat | Final check | Target |
|---|---:|---:|---:|---:|---:|---:|
| browse_project_scale_cold | 100 | 92.9 | 120.5 | 118.4 | 127.6 | 150 |
| browse_user_paced | 100 paced | 13.8 | 11.5 | 12.4 | 15.0 | 150 |
| browse_user_paced | 200 paced | 9.9 | 12.5 | 12.6 | 16.0 | 150 |
| browse_project_scale_warm | 100 | 60.0 | 81.2 | 86.7 | 81.9 | 150 |
| browse_project_scale_warm | 200 | 67.5 | 91.5 | 103.0 | 93.9 | 150 |
| browse_5000_students_1500_rooms | 100 | 175.8 | 90.6 | 86.6 | 125.1 | 150 |
| accept_group_holds | 100 | 144.9 | 319.9 | 130.7 | 192.1 | 300 |
| accept_group_holds | 200 | 227.9 | 256.2 | 213.1 | 279.6 | 300 |
| accept_200_distinct_members | 200 | 193.7 | 234.8 | 187.0 | 305.8 | 300 |

The 1,500-room scale burst changed from **175.8 ms to 90.6 / 86.6 ms**, with **125.1 ms** in the final check. Complete allocation endpoint p95 was **755.2 / 696.1 ms**, against a 5,000 ms target. The final check's allocation endpoint p95 was **1925.1 ms**. The following topology/client comparisons show why measurements must be read with their configurations:

| Profile | Selected p95 measurements | Evidence |
|---|---|---|
| Two APIs, aiohttp | Warm browsing at 200 concurrency: 158.1 ms; 200 distinct accepts: 536.1 ms | [Results](../evaluation/capacity-two-api/results.json) |
| Two APIs, shared HTTPX pool | Burst browsing: 668.8–2,801.0 ms; accepts: 484.2–1,675.6 ms | [Results](../evaluation/capacity-shared-driver/results.json) |
| Eight APIs, 10 ms journal interval | Repeated 200-request accepts: 356.8 ms | [Experiment](../evaluation/capacity-journal10/results.json) |

The standard configuration retains 100 ms journaling and majority writes. The shorter-interval experiment did not establish a consistent improvement. Slow commit logs showed majority write-concern waits contributing to acceptance tails. [Capacity summary](../evaluation/capacity-summary.json) retains every run, configuration, target comparison and sanitized diagnostic; [final check](../evaluation/verification/capacity/results.json), [baseline](../evaluation/capacity-baseline/results.json), [final](../evaluation/capacity-final/results.json) and [repeat](../evaluation/capacity-final-repeat/results.json) retain full p50/p95/p99 and error counts. The [query comparison](../evaluation/capacity-query-comparison/results.json) isolates the batched-read change.

Reproduce using the [capacity commands](operations-testing-and-runbook.md#capacity-follow-up-reproduction). These are short native loopback workloads; use the intended deployment's proxy, storage and traffic profile when measuring deployment capacity.

## Verification scope

The final report covers automated local application, browser, policy, monitoring and recovery checks. Hosted CI and Docker acceptance have separate execution paths. Public SMTP sender/domain, TLS, external notifications and off-host backup storage are configurable deployment settings. No public deployment, real inbox arrival or human-usability completion time is claimed.
