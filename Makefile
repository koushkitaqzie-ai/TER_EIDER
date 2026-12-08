.PHONY: \
	up down logs migrate revision seed seed-paper seed-history \
	test lint typecheck frontend-build \
	egress-check shell

COMPOSE := docker compose

up:
	$(COMPOSE) up -d --build

down:
	$(COMPOSE) down

logs:
	$(COMPOSE) logs -f api feed engine alert_worker frontend

migrate:
	$(COMPOSE) run --rm \
		-e CTS_ROLE=api \
		api alembic upgrade head

revision:
	$(COMPOSE) run --rm \
		-e CTS_ROLE=api \
		api alembic revision \
		--autogenerate \
		-m "$(m)"

seed:
	$(COMPOSE) run --rm \
		-e CTS_ROLE=api \
		api python -m app.cli seed-owner
seed-paper:
	$(COMPOSE) run --rm \
		-e CTS_ROLE=api \
		api python -m app.cli seed-paper
seed-history:
	$(COMPOSE) run --rm \
		-e CTS_ROLE=api \
		api python -m app.cli seed-history

test:
	cd backend && \
	CTS_ROLE=api \
	CTS_SECRET_KEY=test-secret-key-that-is-long-enough \
	CTS_DATABASE_URL=$${CTS_TEST_DATABASE_URL} \
	pytest -q

lint:
	cd backend && \
	ruff check app tests && \
	ruff format --check app tests

typecheck:
	cd backend && mypy app

frontend-build:
	cd frontend && npm install && npm run build

egress-check:
	$(COMPOSE) exec feed \
		python -m app.cli egress-check
	$(COMPOSE) exec api \
		python -m app.cli egress-check || true
	$(COMPOSE) exec engine \
		python -m app.cli egress-check || true

shell:
	$(COMPOSE) exec api bash
