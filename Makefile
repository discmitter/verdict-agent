# Thin wrappers over uv. Windows without make: copy the command after the target name (see README).
.PHONY: install dev test eval eval-live lint fmt docker-build docker-run

IMAGE ?= verdict-agent
PORT ?= 7860

install:
	uv sync --frozen

dev:
	uv run uvicorn app.main:app --reload --port $(PORT)

test:
	uv run pytest tests/unit -q

eval:
	uv run python -m tests.evals.harness --out eval-report.json

eval-live:
	uv run python -m tests.evals.harness --live --out eval-report-live.json

lint:
	uv run ruff check .
	uv run ruff format --check .

fmt:
	uv run ruff check --fix .
	uv run ruff format .

docker-build:
	docker build -t $(IMAGE) .

docker-run:
	docker run --rm -p $(PORT):7860 --env-file .env $(IMAGE)
