.PHONY: help setup test lint format check doctor smoke migrate-current cleanup-dry-run

help:
	@printf '%s\n' \
		'Available targets:' \
		'  make setup          Sync uv environment with dev tools' \
		'  make test           Run pytest' \
		'  make lint           Run ruff check' \
		'  make format         Format with ruff' \
		'  make check          Run format check, lint, type checks, and tests' \
		'  make doctor         Verify CLI entrypoints are importable' \
		'  make smoke          Run a no-LMS about:blank smoke harvest' \
		'  make migrate-current Regenerate current-subjects dump format locally' \
		'  make cleanup-dry-run Show rebuildable artifacts cleanup plan'

setup:
	uv sync --locked --managed-python --extra dev

test:
	uv run --extra dev pytest

lint:
	uv run --extra dev ruff check .

format:
	uv run --extra dev ruff format .

check:
	uv run --locked --extra dev ruff format --check .
	uv run --locked --extra dev ruff check .
	uv run --locked --extra dev ty check src tests
	uv run --locked --extra dev pytest

doctor:
	uv run hse-lms-harvest --help >/dev/null
	uv run hse-lms-harvest harvest --help >/dev/null
	uv run hse-lms-harvest cleanup --help >/dev/null
	uv run hse-lms-harvest migrate --help >/dev/null

smoke:
	@smoke_dir=$$(mktemp -d "$${TMPDIR:-/tmp}/hse-lms-harvest-smoke.XXXXXX") || exit 1; \
	trap 'rm -rf -- "$$smoke_dir"' EXIT; \
	uv run hse-lms-harvest harvest \
		--url about:blank \
		--profile "$$smoke_dir/profile" \
		--out "$$smoke_dir/dumps" \
		--no-file-cache \
		--max-pages 1 \
		--headless

migrate-current:
	uv run hse-lms-harvest migrate --out dumps/current-subjects

cleanup-dry-run:
	uv run hse-lms-harvest cleanup --all --out dumps --profile .browser-profile --dry-run
