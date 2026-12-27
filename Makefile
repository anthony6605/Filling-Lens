# FilingLens developer commands. Run `make help` for the list.
SHELL := /bin/bash
COMPOSE := docker compose
# .env is read by docker compose and by the Python settings, not by make: make would parse
# it as makefile syntax and break on values with special characters.

.DEFAULT_GOAL := help
.PHONY: help env up down nuke ps logs build test test-unit test-integration lint fmt migrate airflow-smoke ingest xbrl dbt-build wap changes alerts alerts-test backfill eval-retrieval eval-gate eval-router eval-e2e

help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*?## "}{printf "  %-18s %s\n", $$1, $$2}'

env: ## Create .env from .env.example if missing
	@test -f .env || (cp .env.example .env && echo "created .env: fill in SEC_USER_AGENT_* and ANTHROPIC_API_KEY")

up: env ## Build and start the whole stack
	$(COMPOSE) up -d --build --wait
	@$(COMPOSE) ps

down: ## Stop the stack (keeps data volumes)
	$(COMPOSE) down

nuke: ## Stop the stack AND delete its data volumes
	$(COMPOSE) down -v

ps: ## Show service status
	$(COMPOSE) ps

logs: ## Follow logs (make logs s=api)
	$(COMPOSE) logs -f $(s)

build: ## Build images
	$(COMPOSE) build

test: ## Unit tests, plus integration tests if TEST_DATABASE_URL is reachable
	uv run pytest

test-unit: ## Unit tests only
	uv run pytest -m "not integration"

test-integration: ## Integration tests against the compose Postgres (stack must be up)
	uv run pytest -m integration

lint: ## Lint and check formatting
	uv run ruff check .
	uv run ruff format --check .

fmt: ## Auto-fix lint and format
	uv run ruff check --fix .
	uv run ruff format .

migrate: ## Apply DB migrations from your machine
	uv run filinglens db migrate

airflow-smoke: ## Run the healthcheck DAG once inside Airflow
	$(COMPOSE) exec airflow-scheduler airflow dags test filinglens_healthcheck

ingest: ## List, download, stage, extract risks (Haiku, about $0.005 per new 10-K) and publish
	uv run filinglens ingest all

xbrl: ## Download company facts (XBRL) and reload silver.financial_facts (about 11 SEC requests)
	uv run filinglens xbrl refresh

dbt-build: ## dbt build: concept map, ref.company snapshot, gold models, tests
	uv run filinglens dbt build

wap: ## dbt Write-Audit-Publish: build + test in audit, publish gold only if every test passes
	uv run filinglens wap

changes: ## Detect what changed (free), then write reports for the latest 10-Ks (Sonnet, about $0.05 each)
	uv run filinglens changes detect
	uv run filinglens changes explain

alerts: ## Send due alerts for watchlist filings (no LLM; printed to the log when SMTP_HOST is empty)
	uv run filinglens alerts run

alerts-test: ## Send the newest real watchlist 8-K as a [TEST] alert (not recorded)
	uv run filinglens alerts test

backfill: ## All 50 companies (FILINGLENS_ENV=full) with the Batch API: about $1 for 40 new ones; refuses a worst case over $2
	FILINGLENS_ENV=full uv run filinglens ingest list
	FILINGLENS_ENV=full uv run filinglens ingest download
	FILINGLENS_ENV=full uv run filinglens ingest stage
	FILINGLENS_ENV=full uv run filinglens batch extract
	FILINGLENS_ENV=full uv run filinglens ingest publish
	FILINGLENS_ENV=full uv run filinglens xbrl refresh
	FILINGLENS_ENV=full uv run filinglens wap
	FILINGLENS_ENV=full uv run filinglens changes detect
	FILINGLENS_ENV=full uv run filinglens batch explain
	FILINGLENS_ENV=full uv run filinglens wap

eval-retrieval: ## Retrieval and number-query evals (no LLM calls, free)
	uv run python -m evals.run_evals retrieval

eval-gate: ## Retrieval evals, failing if a metric drops more than 5 points below evals/baseline.json
	uv run python -m evals.run_evals retrieval --gate

eval-router: ## Router eval: Haiku routing calls only (about $0.01)
	uv run python -m evals.run_evals router --yes

eval-e2e: ## End-to-end eval with real Claude calls (about $0.50; refuses above $2)
	uv run python -m evals.run_evals e2e --yes
