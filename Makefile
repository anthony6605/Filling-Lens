# FilingLens developer commands. Run `make help` for the list.
SHELL := /bin/bash
COMPOSE := docker compose
# .env is read by docker compose and by the Python settings, not by make: make would parse
# it as makefile syntax and break on values with special characters.

.DEFAULT_GOAL := help
.PHONY: help env up down nuke ps logs build test test-unit test-integration lint fmt migrate airflow-smoke ingest xbrl dbt-build wap changes alerts alerts-test backfill eval-retrieval eval-gate eval-router eval-e2e \
	cloud-init cloud-plan cloud-apply cloud-secrets cloud-seed cloud-release cloud-deploy \
	cloud-status cloud-start cloud-stop cloud-shell cloud-tunnel cloud-destroy infra-check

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

# --- Phase 6: one AWS server (infra/, D-053). Needs Terraform, the AWS CLI with its Session
# Manager plugin, and AWS credentials (aws configure). cloud-apply creates resources that cost
# about $58/month while the server runs (about $5/month stopped).
TF := terraform -chdir=infra
TFOUT = $$($(TF) output -raw $(1))
CLOUD = uv run filinglens cloud $(1) --region $(call TFOUT,region)

cloud-init: ## Phase 6: terraform init (copy infra/terraform.tfvars.example to terraform.tfvars first)
	$(TF) init

cloud-plan: ## Phase 6: show what Terraform would create or change (free)
	$(TF) plan

cloud-apply: ## Phase 6: create or update the AWS resources (costs money: about $58/month while running)
	$(TF) apply

cloud-secrets: ## Phase 6: copy the secrets in .env to SSM Parameter Store (SecureString)
	$(call CLOUD,secrets)

cloud-seed: ## Phase 6: copy local filings, SEC cache and a database dump to the server's bucket
	@mkdir -p dist
	$(COMPOSE) exec -T postgres pg_dump -U filinglens -d filinglens -Fc > dist/seed.dump
	$(call CLOUD,seed) --bucket $(call TFOUT,bucket) --dump dist/seed.dump

cloud-release: ## Phase 6: upload a git archive of HEAD (committed files only) as the current release
	$(call CLOUD,release) --bucket $(call TFOUT,bucket)

cloud-deploy: cloud-release ## Phase 6: upload HEAD and deploy it on the server (builds images, restarts)
	$(call CLOUD,deploy) --instance $(call TFOUT,instance_id)

cloud-status: ## Phase 6: the server's state
	$(call CLOUD,status) --instance $(call TFOUT,instance_id)

cloud-start: ## Phase 6: start the server
	$(call CLOUD,start) --instance $(call TFOUT,instance_id)

cloud-stop: ## Phase 6: stop the server (disk and data kept; compute stops billing)
	$(call CLOUD,stop) --instance $(call TFOUT,instance_id)

cloud-shell: ## Phase 6: shell on the server through Session Manager (no open ports)
	aws ssm start-session --region $(call TFOUT,region) --target $(call TFOUT,instance_id)

cloud-tunnel: ## Phase 6: forward a server port to localhost (make cloud-tunnel p=8502; api 8020, airflow 8082)
	aws ssm start-session --region $(call TFOUT,region) --target $(call TFOUT,instance_id) \
	  --document-name AWS-StartPortForwardingSession \
	  --parameters portNumber=$(or $(p),8502),localPortNumber=$(or $(p),8502)

cloud-destroy: ## Phase 6: delete the AWS resources (the bucket stays unless force_destroy_bucket = true)
	$(TF) destroy

# Checks only; no AWS account needed. Tools run in containers, as in CI.
TF_IMAGE := hashicorp/terraform:1.17.3
TFLINT_IMAGE := ghcr.io/terraform-linters/tflint:v0.66.0
SHELLCHECK_IMAGE := koalaman/shellcheck:v0.11.0
infra-check: ## Phase 6: terraform fmt/validate, tflint, shellcheck, compose config (no AWS calls)
	docker run --rm -v "$(CURDIR)/infra:/infra" -w /infra $(TF_IMAGE) fmt -check -recursive
	docker run --rm -v "$(CURDIR)/infra:/infra" -w /infra $(TF_IMAGE) init -backend=false -input=false >/dev/null
	docker run --rm -v "$(CURDIR)/infra:/infra" -w /infra $(TF_IMAGE) validate
	docker run --rm -e GITHUB_TOKEN -v "$(CURDIR)/infra:/data" -w /data --entrypoint sh $(TFLINT_IMAGE) -c 'tflint --init >/dev/null && tflint'
	infra/check_scripts.sh
	$(COMPOSE) -f docker-compose.yml -f docker-compose.aws.yml config --quiet
	@echo "infra-check: ok"
