.DEFAULT_GOAL := help
.PHONY: help install lint format typecheck test check audit seed run up smoke redteam demo down logs clean

UV := uv run --frozen

help: ## List targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*## "}; {printf "  %-10s %s\n", $$1, $$2}'

install: ## Create .venv from uv.lock and install git hooks
	uv sync --frozen --all-extras
	$(UV) pre-commit install

lint: ## Ruff lint and format check
	$(UV) ruff check .
	$(UV) ruff format --check .

format: ## Apply ruff fixes and formatting
	$(UV) ruff check --fix .
	$(UV) ruff format .

typecheck: ## mypy --strict
	$(UV) mypy

test: ## pytest with coverage
	$(UV) pytest --cov=govlake

check: lint typecheck test ## Everything CI runs

audit: ## Scan locked dependencies for known vulnerabilities
	uv export --frozen --no-hashes --no-emit-project --all-extras --format requirements-txt > .audit-reqs.txt
	$(UV) pip-audit --strict -r .audit-reqs.txt; status=$$?; rm -f .audit-reqs.txt; exit $$status

seed: ## Write synthetic data as Iceberg tables under ./data
	$(UV) govlake seed --if-missing

run: seed ## Seed (if needed) and run the MCP server over stdio
	$(UV) govlake serve

up: ## Build and start the server in Docker on localhost:8000
	docker compose up --build -d

smoke: ## Real MCP call against the running container
	docker compose exec -T govlake python -m govlake.smoke

redteam: ## Run the attack corpus in the container and print a markdown report
	docker compose exec -T govlake python -m govlake.redteam

demo: ## Record the scripted demo in the container; writes docs/demo/index.html
	docker compose exec -T govlake python -m govlake.demo --format html > docs/demo/index.html

down: ## Stop Docker services
	docker compose down

logs: ## Follow Docker logs
	docker compose logs -f

clean: ## Remove caches and build output
	rm -rf .pytest_cache .mypy_cache .ruff_cache .coverage htmlcov dist build
