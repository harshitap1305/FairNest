.PHONY: up down seed test lint sim evaluate-sim evaluate-system test-sim ha-up ha-down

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
	cd backend && ruff check . && black --check .
	cd frontend && npm run lint

sim:
	cd simulator && python -m simulator.run --config configs/base.yaml --cycles 20 --seeds 30 --out results/s1

logs:
	docker compose logs -f backend worker email_worker

# Full implementation-plan evaluation, distinct from the quick policy demo.
evaluate-sim:
	cd simulator && python -m simulator.evaluation --seeds 30 --cycles 20 --out ../evaluation/simulation

evaluate-system:
	python backend/scripts/evaluate_system.py --out evaluation/system-final

test-sim:
	cd simulator && python -m pytest tests -q

ha-up:
	docker compose -f docker-compose.ha.yml up --build -d

ha-down:
	docker compose -f docker-compose.ha.yml down
