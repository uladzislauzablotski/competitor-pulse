# CompetitorPulse — common tasks. `make help` lists everything.
# Works with the GNU make 3.81 shipped with macOS.

SHELL := /bin/bash
COMPOSE ?= docker compose
SOURCE ?= http://localhost:4002
LLM ?= http://localhost:4001
API ?= http://localhost:8000
BACKEND := cd backend &&
FRONTEND := cd frontend &&

.DEFAULT_GOAL := help
.SILENT:
.PHONY: help up up-fg down reset logs ps build restart-worker \
        install install-backend install-frontend migrate deps api worker web \
        test test-unit test-integration lint fmt typecheck check \
        source-reset source-stats source-freeze source-advance source-fail source-partial source-timeout source-rate \
        llm-reset llm-stats llm-fail llm-slow stats smoke live-test e2e-install e2e e2e-headed e2e-ui e2e-report

help: ## Show this help
	grep -hE '^[a-zA-Z0-9_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-18s\033[0m %s\n", $$1, $$2}'

# ---------------------------------------------------------------- whole system (Docker)

up: ## Build and start all 6 services in the background
	$(COMPOSE) up --build -d --remove-orphans --wait
	echo "UI: http://localhost:5173   API: $(API)/docs   stats: $(API)/api/stats"

up-fg: ## Build and start all services in the foreground (logs in the terminal)
	$(COMPOSE) up --build

down: ## Stop all services (keeps the database volume)
	$(COMPOSE) down

reset: ## Stop all services and DELETE the database volume
	$(COMPOSE) down -v

logs: ## Follow api + worker logs
	$(COMPOSE) logs -f api worker

ps: ## Show service status
	$(COMPOSE) ps

build: ## Rebuild images
	$(COMPOSE) build

restart-worker: ## Restart the worker (e.g. after changing .env)
	$(COMPOSE) up -d --force-recreate worker

# ---------------------------------------------------------------- local development

install: install-backend install-frontend ## Install backend (uv) and frontend (pnpm) dependencies

install-backend:
	$(BACKEND) uv sync

install-frontend:
	$(FRONTEND) pnpm install

deps: ## Start only postgres + the bundled source simulator and mock LLM (for running api/worker locally)
	$(COMPOSE) up -d postgres listing-source mock-llm

migrate: ## Apply database migrations (local)
	$(BACKEND) uv run alembic upgrade head

api: ## Run the API locally with reload (needs `make deps migrate`)
	$(BACKEND) uv run uvicorn app.main:app --reload --port 8000

worker: ## Run the worker locally against the local source and mock LLM
	$(BACKEND) LISTING_SOURCE_URL=$(SOURCE) LLM_BASE_URL=$(LLM)/v1 POLL_INTERVAL_SECONDS=$${POLL_INTERVAL_SECONDS:-15} uv run python -m app.worker

web: ## Run the frontend dev server (proxies /api to :8000)
	$(FRONTEND) pnpm dev

# ---------------------------------------------------------------- quality gates

test: ## Run all backend tests (integration tests need postgres: `make deps`)
	$(BACKEND) uv run pytest -q

test-unit: ## Run backend unit tests only (no database needed)
	$(BACKEND) uv run pytest -q tests/unit

test-integration: ## Run backend integration tests (real PostgreSQL)
	$(BACKEND) uv run pytest -q tests/integration

lint: ## Lint backend (ruff) and frontend (eslint)
	$(BACKEND) uv run ruff check . && uv run ruff format --check .
	$(FRONTEND) pnpm -s lint

fmt: ## Auto-format backend and frontend
	$(BACKEND) uv run ruff check --fix . && uv run ruff format .
	$(FRONTEND) pnpm -s format

typecheck: ## mypy --strict (backend) and tsc (frontend)
	$(BACKEND) uv run mypy app
	$(FRONTEND) pnpm -s typecheck

check: lint typecheck test ## Everything CI would run

# ---------------------------------------------------------------- live testing helpers (stack must be running)

stats: ## Show /api/stats, source stats and mock LLM call count
	curl -s $(API)/api/stats | python3 -m json.tool
	curl -s $(SOURCE)/control/stats | python3 -c "import json,sys; d=json.load(sys.stdin); print('source byStatus:', d['byStatus'])"
	curl -s $(LLM)/control/stats; echo

source-reset: ## Reset the listing source (settings, versions, stats)
	curl -s -X POST $(SOURCE)/control/reset >/dev/null && echo "source reset"

source-stats: ## Listing source stats
	curl -s $(SOURCE)/control/stats | python3 -m json.tool

source-freeze: ## Stop automatic version changes (advance manually with source-advance)
	curl -s -X POST $(SOURCE)/control/configure -d '{"versionIntervalSeconds": 0}'; echo

source-advance: ## Move a competitor to its next version: make source-advance ID=acme-crm [STEPS=1]
	curl -s -X POST $(SOURCE)/control/advance -d '{"id": "$(ID)", "steps": $(or $(STEPS),1)}' | python3 -m json.tool

source-fail: ## Next N source requests fail with 5xx (global!): make source-fail N=15
	curl -s -X POST $(SOURCE)/control/configure -d '{"failNext": $(or $(N),3)}'; echo

source-partial: ## Next N responses miss one field: make source-partial N=2
	curl -s -X POST $(SOURCE)/control/configure -d '{"partialNext": $(or $(N),2)}'; echo

source-timeout: ## Next N requests hang for 60 s: make source-timeout N=1
	curl -s -X POST $(SOURCE)/control/configure -d '{"timeoutNext": $(or $(N),1)}'; echo

source-rate: ## Change the source's global rate limit: make source-rate RPS=1
	curl -s -X POST $(SOURCE)/control/configure -d '{"rateLimitPerSecond": $(or $(RPS),1)}'; echo

llm-reset: ## Reset the mock LLM
	curl -s -X POST $(LLM)/control/reset; echo

llm-stats: ## Mock LLM call count
	curl -s $(LLM)/control/stats; echo

llm-fail: ## Next N LLM calls return 500: make llm-fail N=10
	curl -s -X POST $(LLM)/control/configure -d '{"failNext": $(or $(N),3)}'; echo

llm-slow: ## Add latency to every LLM call: make llm-slow MS=30000 (MS=0 to undo)
	curl -s -X POST $(LLM)/control/configure -d '{"latencyMs": $(or $(MS),30000)}'; echo

smoke: ## Add the sample competitors through the UI proxy and show their status
	for id in acme-crm north-analytics ferry-pay orbit-hr lumen-docs; do \
	  curl -s -o /dev/null -w "$$id -> %{http_code}\n" -X POST http://localhost:5173/api/competitors \
	    -H 'content-type: application/json' -d "{\"id\":\"$$id\"}"; \
	done
	curl -s $(API)/api/competitors | python3 -m json.tool

live-test: ## Run the live test matrix against the running stack (docs/testing/test-matrix.md)
	$(BACKEND) uv run python ../scripts/live_test.py

e2e-install: ## Install Playwright and its Chromium build (once)
	pnpm install && pnpm exec playwright install chromium

e2e: ## Run the Playwright E2E suite against the running stack (resets the DB; `make up` first)
	pnpm exec playwright test

e2e-headed: ## Same as e2e, but in a visible browser window: make e2e-headed [T="price change"]
	pnpm exec playwright test --headed $(if $(T),-g "$(T)")

e2e-ui: ## Playwright UI mode: pick tests, watch each step, time-travel through snapshots
	pnpm exec playwright test --ui

e2e-report: ## Open the last Playwright HTML report
	pnpm exec playwright show-report
