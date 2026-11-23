.PHONY: up down seed test lint sim evaluate-sim evaluate-system evaluate-performance test-sim ha-up ha-down verify-operations verify-alerts test-browser coverage audit

up:
	docker compose up --build -d

down:
	docker compose down -v

seed:
	docker compose exec backend python scripts/create_super_admin.py
	docker compose exec backend python scripts/load_demo_data.py

test:
	docker compose -f docker-compose.test.yml up --build --abort-on-container-exit --exit-code-from backend_test

lint:
	python -m ruff check backend simulator
	python -m black --check backend simulator
	cd frontend && npm run lint

sim:
	cd simulator && python -m simulator.run --config configs/base.yaml --cycles 20 --seeds 30 --out results/s1

logs:
	docker compose logs -f backend worker email_worker

# Full implementation-plan evaluation, distinct from the quick policy demo.
evaluate-sim:
	cd simulator && python -m simulator.evaluation --seeds 30 --cycles 20 --out ../evaluation/simulation

evaluate-system:
	python backend/scripts/evaluate_system.py --out evaluation/system-latest

# Evaluated capacity profile: disposable processes, independent load-driver cross-check.
# Install backend/requirements-evaluation.txt first; see the current capacity report.
JOURNAL_INTERVAL_MS ?= 100
evaluate-performance:
	MONGO_MIN_POOL_SIZE=8 MONGO_MAX_CONNECTING=8 python backend/scripts/evaluate_system.py --load-only --driver aiohttp --api-instances 8 --distinct-accepts --journal-interval-ms $(JOURNAL_INTERVAL_MS) --out evaluation/performance-latest

test-sim:
	cd simulator && python -m pytest tests -q

ha-up:
	docker compose -f docker-compose.ha.yml up --build -d

ha-down:
	docker compose -f docker-compose.ha.yml down

# Fresh committed checkout, isolated Compose project/volumes, synthetic data only.
verify-operations:
	python backend/scripts/verify_ha_operations.py --mode docker --out evaluation/operations-latest

verify-alerts:
	promtool check rules ops/monitoring/alerts.yml
	promtool test rules ops/monitoring/alerts.test.yml

# Requires a local test replica set. Browser fixtures reset only fairnest_browser_*.
test-browser:
	cd frontend && npm run test:browser

coverage:
	cd backend && python -m coverage run --branch -m pytest -q
	cd backend && python -m coverage json -o coverage.json
	python backend/scripts/check_coverage.py backend/coverage.json --summary-out backend/coverage-summary.json

audit:
	pip-audit -r backend/requirements.txt -r simulator/requirements.txt
	cd frontend && npm audit --audit-level=low
