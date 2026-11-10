# Shortcuts for the things done most often. Everything here is also a plain
# command you can run by hand; nothing is hidden behind the Makefile.

.DEFAULT_GOAL := help
PYTHON ?= python
export PYTHONPATH := src

.PHONY: help install dev api research ui test test-fast lint typecheck check \
        smoke imports shots video up down logs clean

help:  ## Show this help
	@grep -hE '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}'

install:  ## Install the package and its UI extra
	$(PYTHON) -m pip install -e ".[ui]"
	$(PYTHON) -m spacy download en_core_web_sm

dev: install  ## Install with dev dependencies
	$(PYTHON) -m pip install -e ".[dev,ui]"

research:  ## Run the research agent (:8100)
	$(PYTHON) -m agentmesh.agents.research.a2a_server

api:  ## Run the API (:8000) - the research agent must be up first
	$(PYTHON) -m agentmesh.api.main

ui:  ## Run the Streamlit UI (:8501)
	streamlit run ui/streamlit_app.py

test:  ## Run every test
	$(PYTHON) -m pytest -q

test-fast:  ## Skip anything that spawns a subprocess
	$(PYTHON) -m pytest -q -m "not slow"

lint:  ## Ruff
	$(PYTHON) -m ruff check src tests ui scripts

typecheck:  ## Mypy
	$(PYTHON) -m mypy

imports:  ## Import every module and build both app factories
	$(PYTHON) scripts/check_imports.py

check: lint typecheck imports test  ## Everything CI runs

smoke:  ## Start the services and drive one review to a ticket
	$(PYTHON) scripts/smoke_test.py

shots:  ## Capture README screenshots (services must be running)
	$(PYTHON) scripts/capture_screenshots.py --seed

video:  ## Record the UI walkthrough (services must be running)
	$(PYTHON) scripts/record_walkthrough.py

up:  ## docker compose up --build -d
	docker compose up --build -d
	@echo "UI  http://localhost:8501"
	@echo "API http://localhost:8000/docs"

down:  ## Stop the stack and drop its volume
	docker compose down -v

logs:  ## Follow the API and research agent logs
	docker compose logs -f api research-agent

clean:  ## Remove local state and caches (keeps the data corpus)
	rm -rf var .pytest_cache .ruff_cache .mypy_cache
	find . -type d -name __pycache__ -not -path "./.venv/*" -exec rm -rf {} + 2>/dev/null || true
