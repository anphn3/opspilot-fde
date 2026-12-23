# OpsPilot developer commands. Every target is a thin wrapper around a plain `python -m ...`
# invocation, so environments without GNU make (e.g. Windows PowerShell) can run the same command.
PYTHON ?= python
# A *disposable* database: the test fixtures drop and rebuild its tables (created by docker/postgres/init).
PG_TEST_URL ?= postgresql+asyncpg://opspilot:opspilot@localhost:5432/opspilot_test

.PHONY: install install-neural lint format typecheck test test-neural test-postgres seed generate-data eval eval-compare eval-retrieval eval-retrieval-offline eval-clauses live-report calibrate serve up down clean

install:
	$(PYTHON) -m pip install -e ".[dev]"

# fastembed + ONNX Runtime for EMBEDDER_PROVIDER=fastembed / RERANKER_PROVIDER=cross_encoder.
install-neural:
	$(PYTHON) -m pip install -e ".[dev,neural]"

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

# Real ONNX models (downloads ~150 MB on first run; deselected from `make test`).
test-neural:
	$(PYTHON) -m pytest -m neural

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

# Paraphrased/semantic IR benchmark: BM25 vs hashing vs bge-small-en-v1.5 (+ cross-encoder). Writes
# evals/reports/retrieval_benchmark.{md,json}. Needs `make install-neural`.
eval-retrieval:
	$(PYTHON) -m evals.eval_retrieval

# Same benchmark, lexical + hashing arms only (no download; what CI runs).
eval-retrieval-offline:
	$(PYTHON) -m evals.eval_retrieval --offline

# Do a live planner's questions bring back the clause that decides each case? Needs `make install-neural`.
eval-clauses:
	$(PYTHON) -m evals.eval_clauses

# Rebuilds evals/reports/live_*.{md,json} from the recorded runs on real models. Calls no model and costs nothing.
live-report:
	$(PYTHON) -m evals.live_report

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
