# FairNest

Hostel-scoped room allotment with group preferences, unanimous acceptance, verifiable weighted allocation, and inter-cycle fairness credits. React + FastAPI + MongoDB replica set. No payments are required.

## Run

Follow [SETUP.md](SETUP.md) for environment configuration and demo accounts. The Docker path is:

```sh
cp .env.example .env
# Set JWT_SECRET and the bootstrap account settings in .env.
make up
make seed
```

Frontend: `http://localhost:5173`. API documentation: `http://localhost:8000/api/docs`. [Feature guide](docs/features.md), [architecture](docs/architecture.md), and [operations runbook](docs/operations-testing-and-runbook.md) explain the workflows.

## Verify

```sh
make test
cd frontend
npm ci
npm test
npm run lint
npm run build
```

Backend tests require a real MongoDB replica set; the test Compose file supplies one. The simulator's tests run without MongoDB: `make test-sim` after installing backend and simulator requirements in a Python environment.

## Reproduce the evaluation

```sh
pip install -r backend/requirements.txt -r simulator/requirements.txt
make evaluate-sim
make evaluate-system
```

The simulator runs 46 S1–S8 cases with 30 seeds each and writes CSV, JSON, and SVG figures to `evaluation/simulation`. The system drill requires local `mongod`, `mongodump`, and `mongorestore`. It creates three disposable loopback MongoDB nodes, two Uvicorn processes, and synthetic data; it tests load, elections, process restarts, and restoration, then cleans up its temporary servers and data directories. The default two-API drill needs ports 27220–27222 and 28220–28221 free. `--api-instances` supports up to eight separate API processes on ports 28220–28227. It does not use the application database configured in `.env`.

For the capacity cross-check:

```sh
pip install -r backend/requirements-evaluation.txt
make evaluate-performance
```

This runs the original request counts at 100/200 concurrency plus a separate 200-distinct-member acceptance case, using eight native APIs and an independent aiohttp driver. `--driver users` uses a persistent HTTPX client per virtual user; `--driver shared` retains the original shared HTTPX pool. Driver and API count are recorded in each result and must be considered when comparing runs. The [capacity measurements](docs/test-report.md#capacity-measurements) record repeated runs, query improvements and topology/client comparisons. Prometheus snapshots and process logs are generated beside each results file and excluded from Git.

Results and design:

- [Simulation report](docs/simulation-report.md)
- [System test and NFR report](docs/test-report.md)

The eight-API 1,500-room burst measured 87–91 ms p95. Full workload results, targets and configuration comparisons are in the [capacity report](docs/test-report.md#capacity-measurements).

## HA topology and monitoring

`make ha-up` starts the separate three-node topology in `docker-compose.ha.yml`, with two API instances behind Nginx. `make ha-down` stops it while preserving its volumes. The HA Compose configuration has been parsed successfully; the measured failover drill used native local processes, not Docker.

`/api/v1/metrics` exports per-process request counters and latency histograms. Scrape each API instance separately when running replicas. The lifecycle worker runs independently scheduled jobs and automatically settles closed cycles. A separate `email_worker` dispatches account emails with bounded concurrency and retries. Both workers record heartbeats and job health in `job_locks`; expired email links are scrubbed even without SMTP. Configure SMTP for account emails; the super-admin UI also exports activation links for demos.

## Demo walkthrough

1. Sign in as super admin, show two hostels, and grant a scoped ADMIN role by email.
2. As that admin, preview a comma-separated room list and open a release. Show that a student from the other hostel cannot see it.
3. Create a group, accept invitations, rank rooms/floors, and submit. Show an invalid capacity being rejected.
4. Close the window, preview, run allocation, and verify the revealed seed at the audit page.
5. Accept with every member to confirm a room; decline another hold and show its waitlist cascade. A group edit before closing should require resubmission.
6. Let the worker close and settle the release, inspect the credit ledger, then show the simulation figures and measured concurrency/recovery results.

The data and measurements in this repository are synthetic and local. They are not evidence of a production deployment or a user usability study.

Production configuration, HTTPS, shared limits, and SMTP setup are documented in the [deployment runbook](docs/operations-testing-and-runbook.md#production-configuration-and-secrets). Copy `.env.production.example` for configurable placeholders; real database, certificate, and mail settings are supplied at deployment.

Operational monitoring, alert rules, encrypted scheduled backups, recovery objectives, and fresh-checkout HA drills are described in the [operations runbook](docs/operations-testing-and-runbook.md#ha-monitoring-backups-and-recovery-targets). Run `make verify-operations` to exercise the Docker topology with synthetic data from committed HEAD.

CI checks lint, dependency audits, coverage and desktop/mobile browser journeys. See the [verification results](docs/test-report.md) and [current NFR status](docs/non-functional-requirements.md#current-nfr-status). Business rules and design requirements are recorded in the [project specification](docs/project-specification.md).
