# FairNest documentation

FairNest provides hostel room allocation with ranked preferences, weighted allocation, bounded fairness credits, unanimous group consent, and commit–reveal verification. Room confirmation uses member acceptance; there is no payment gateway.

## Guides and reference

| Document | Contents |
|---|---|
| [Setup guide](../SETUP.md) | Installation, configuration, seeding, local execution and troubleshooting |
| [Architecture](architecture.md) | API, workers, frontend, database, middleware and deployment topology |
| [Features and workflows](features.md) | Student, warden, administrator and auditor workflows |
| [Algorithms](uniqueness-and-algorithms.md) | Weighted allocation, fairness credits, accessibility tiers, consent and verification |
| [Non-functional requirements](non-functional-requirements.md) | Security, consistency, concurrency, reliability and measured results |
| [Data model and invariants](data-model-and-invariants.md) | Collections, state machines, indexes, validation and integrity checks |
| [API reference](api-reference.md) | Endpoints, permissions, request/response formats and errors |
| [Operations runbook](operations-testing-and-runbook.md) | Configuration, monitoring, backups, recovery and verification commands |
| [Test report](test-report.md) | Automated checks, coverage, browser testing, capacity and recovery results |
| [Simulator guide](simulator-and-fairness-analysis.md) | Policies, scenarios, metrics and experiment commands |
| [Simulation report](simulation-report.md) | Experimental method, results, figures and interpretation |
| [Project specification](project-specification.md) | Domain requirements, business rules and algorithm design |

## Architecture decisions

| Decision | Topic |
|---|---|
| [ADR-0001](adr/0001-mongo-transactions.md) | MongoDB replica sets and multi-document transactions |
| [ADR-0002](adr/0002-pymongo-async.md) | Native PyMongo async API |
| [ADR-0003](adr/0003-commit-reveal.md) | Commit–reveal and reproducible allocation hashes |
| [ADR-0004](adr/0004-weighted-rsd-and-bounded-credits.md) | Weighted RSD and bounded fairness credits |
| [ADR-0005](adr/0005-zero-payment-group-consent-model.md) | Unanimous group consent without payments |
| [ADR-0006](adr/0006-modular-monolith-and-hostel-scoped-rbac.md) | Modular monolith and hostel-scoped authorization |

## Runtime and dependencies

The verified stack uses Python 3.11, MongoDB 7 and Node 22. Dependency versions are maintained in [backend requirements](../backend/requirements.txt), [simulator requirements](../simulator/requirements.txt) and the [frontend manifest](../frontend/package.json) and [lockfile](../frontend/package-lock.json).

For deployment topology, see [development Compose](../docker-compose.yml), [HA Compose](../docker-compose.ha.yml) and [production Compose](../docker-compose.production.yml). Current execution evidence is indexed in the [test report](test-report.md).
