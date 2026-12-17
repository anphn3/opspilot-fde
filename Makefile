# OpsPilot developer commands. Every target is a thin wrapper around a plain `python -m ...`
# invocation, so environments without GNU make (e.g. Windows PowerShell) can run the same command.
PYTHON ?= python
# A *disposable* database: the test fixtures drop and rebuild its tables (created by docker/postgres/init).
PG_TEST_URL ?= postgresql+asyncpg://opspilot:opspilot@localhost:5432/opspilot_test

.PHONY: install lint format typecheck test test-postgres seed generate-data eval eval-compare calibrate serve up down clean

install:
	$(PYTHON) -m pip install -e ".[dev]"

lint:
	$(PYTHON) -m ruff check .
	$(PYTHON) -m ruff format --check .

format:
	$(PYTHON) -m ruff format .
	$(PYTHON) -m ruff check --fix .

typecheck:
	$(PYTHON) -m mypy

test:
	$(PYTHON) -m pytest

# Runs the full suite against Postgres + pgvector (requires `docker compose up -d postgres`).
test-postgres:
	OPSPILOT_TEST_DATABASE_URL=$(PG_TEST_URL) $(PYTHON) -m pytest

generate-data:
	$(PYTHON) -m scripts.generate_messy_data

seed: generate-data
	$(PYTHON) -m scripts.seed

eval:
	$(PYTHON) -m evals.run_eval --mode routed

eval-compare:
	$(PYTHON) -m evals.run_eval --compare

calibrate:
	$(PYTHON) -m evals.calibrate

serve:
	$(PYTHON) -m uvicorn opspilot.api.app:create_app --factory --reload --port 8000

up:
	docker compose up --build

down:
	docker compose down -v

clean:
	$(PYTHON) -c "import shutil, pathlib; [shutil.rmtree(p, ignore_errors=True) for p in map(pathlib.Path, ['.pytest_cache', '.ruff_cache', '.mypy_cache'])]"
