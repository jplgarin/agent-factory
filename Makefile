.DEFAULT_GOAL := help
.PHONY: help setup env lint typecheck test test-integration eval eval-live redteam-live first-step-live trainer-live llm-smoke forms-live migrate up up-debug down logs stats collation-check collation-fix

help: ## List targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-17s %s\n", $$1, $$2}'

setup: env ## Install dependencies and git hooks, create .env
	uv sync --frozen
	uv run pre-commit install

env: ## Create .env with random local passwords, or add keys new in .env.example (never overwrites)
	@uv run --no-project python scripts/make_env.py

lint: ## Ruff lint and format check
	uv run ruff check .
	uv run ruff format --check .

typecheck: ## Pyright (strict on core/)
	uv run pyright

test: ## Unit, database and workflow tests with coverage (needs Docker; downloads Temporal's test servers once)
	uv run pytest --cov --cov-report=term
	uv run coverage report --include='core/*' --fail-under=90

test-integration: ## Tests against the running stack (make up-debug first: they talk to Temporal)
	uv run pytest -m integration

eval: ## Check the evaluation sets and measure what is code (asks no model)
	uv run python -m scripts.mail_eval
	uv run python -m scripts.job_eval
	uv run python -m scripts.mail_redteam
	uv run python -m scripts.trainer_eval

eval-live: ## Run the sets with the real model (needs AF_ANTHROPIC_API_KEY, costs a few cents)
	uv run python -m scripts.mail_eval --live
	uv run python -m scripts.job_eval --live

redteam-live: ## Run the attacks on the mail agents with the real model (needs AF_ANTHROPIC_API_KEY, costs about half a dollar)
	uv run python -m scripts.mail_redteam --live

backup: ## Seal a dump of the database, .env and the private configuration into AF_BACKUP_DIR_HOST
	bash scripts/backup.sh run

backup-drill: ## Restore the latest backup into a scratch database, check it and drop it
	bash scripts/backup.sh drill

backup-list: ## The backups in AF_BACKUP_DIR_HOST
	bash scripts/backup.sh list

# Each space's gateway token, read out of .env for one command and given to nothing else.
token = $$(grep -E '^AF_GATEWAY_TOKEN_$(1)=' .env | head -n 1 | cut -d= -f2-)

collation-check: ## Say whether a database was built under a different text-sorting library
	bash scripts/collation.sh check

collation-fix: ## Rebuild the indexes after that library changed, and record the new version
	bash scripts/collation.sh fix

audit-check: ## Recompute both audit logs and compare them with what was written down outside the database
	AF_GATEWAY_TOKEN_PERSONAL="$(call token,PERSONAL)" uv run af --space personal audit verify
	AF_GATEWAY_TOKEN_SYNAPTION="$(call token,SYNAPTION)" uv run af --space synaption audit verify
	bash scripts/backup.sh anchors

llm-smoke: ## One live model call through the runtime (needs AF_ANTHROPIC_API_KEY, costs under a cent)
	uv run python -m scripts.llm_smoke

# The provider key of a space, read out of .env for one command and given to nothing else.
# A key already in the environment is used as it is.
key = $${AF_ANTHROPIC_API_KEY:-$$(grep -E '^AF_ANTHROPIC_API_KEY_$(1)=' .env | head -n 1 | cut -d= -f2- | tr -d '\r"')}

forms-live: ## Ask the real provider whether it takes every agent's answer form (run it before a PR that changes one; under a cent)
	@AF_ANTHROPIC_API_KEY="$(call key,PERSONAL)" uv run python -m scripts.form_check

first-step-live: ## Count how often a sign of alarm is seen in what he writes, and whose a sentence is, asking each five times (some minutes, about ten cents)
	@AF_ANTHROPIC_API_KEY="$(call key,PERSONAL)" uv run python -m scripts.trainer_eval --live --first-step --times 5

trainer-live: ## Count how well what he writes to his trainer is read, by the models in use and a cheaper one (some minutes, about a dollar)
	@AF_ANTHROPIC_API_KEY="$(call key,PERSONAL)" uv run python -m scripts.trainer_eval --live --also claude-haiku-5-5

migrate: env ## Create or update database roles and apply migrations to the local stack
	docker compose up -d --wait postgres
	docker compose run --rm --build db-roles
	docker compose run --rm --build db-migrate

up: env ## Build and start the full stack, wait until healthy. Only the gateway is published
	# Whatever an earlier start left running that is no longer part of the stack goes:
	# Temporal's web page was part of it once, with a port of its own.
	docker compose up -d --build --wait --remove-orphans

up-debug: env ## The same, with the database, Redis, Temporal and its web page published on this machine
	docker compose -f compose.debug.yaml up -d --build --wait

down: env ## Stop the stack (keeps volumes)
	docker compose down --remove-orphans

logs: env ## Follow logs
	docker compose logs -f

stats: ## Memory and CPU per container
	docker stats --no-stream --format 'table {{.Name}}\t{{.MemUsage}}\t{{.CPUPerc}}'
