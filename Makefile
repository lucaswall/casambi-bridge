# casambi-bridge. See CLAUDE.md before running anything that touches the radio.
.DEFAULT_GOAL := help
SHELL := /bin/bash
VENV := .venv
PY   := $(VENV)/bin/python

DEPLOY := $(HOME)/.local/lib/casambi-bridge
PORT   ?= 8097

help:  ## Show this help
	@grep -hE '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-15s %s\n", $$1, $$2}'

$(VENV):
	python3 -m venv $(VENV)

setup: $(VENV)  ## Create the venv and install the package with its dev tools
	$(VENV)/bin/pip install -q --upgrade pip
	$(VENV)/bin/pip install -q -e ".[dev]"

test:  ## Unit tests: no radio, no network
	$(PY) -m pytest -q

lint:  ## Lint and type check: zero warnings
	$(VENV)/bin/ruff check src tests tools
	$(VENV)/bin/ruff format --check src tests tools
	$(VENV)/bin/mypy

format:  ## Apply the formatter
	$(VENV)/bin/ruff format src tests tools

check:  ## RULE 0 scan: site values in files git would commit
	@bash tools/check_secrets.sh

verify: lint test check  ## Everything a commit must pass

# Ships origin/main, never a working copy: push first.
deploy: verify  ## Build origin/main in the deploy tree and restart the container
	@test -d $(DEPLOY)/.git || { echo "no deploy tree: run 'make install-service' first"; exit 1; }
	@test -z "$$(git status --porcelain)" || { echo "the working copy is dirty: commit and push first"; exit 1; }
	@git fetch -q origin && test "$$(git rev-parse HEAD)" = "$$(git rev-parse origin/main)" \
		|| { echo "HEAD is not origin/main: push first"; exit 1; }
	git -C $(DEPLOY) fetch -q origin
	git -C $(DEPLOY) reset -q --hard origin/main
	cd $(DEPLOY) && CASAMBI_BUILD=$$(git rev-parse --short HEAD) docker compose up -d --build --quiet-pull
	@# Each build leaves the image it replaced dangling; this project's alone are removed.
	docker image prune -f --filter label=org.opencontainers.image.title=casambi-bridge >/dev/null
	@$(MAKE) --no-print-directory wait-up

install-service:  ## First time: clone the deploy tree; then put .env in it and run make deploy
	@state="$$(sed -n 's/^STATE_DIR_HOST=//p' .env)"; test -n "$$state" && install -d -m 700 "$$state"
	test -d $(DEPLOY)/.git || git clone -q "$$(git remote get-url origin)" $(DEPLOY)
	@test -f $(DEPLOY)/.env || echo "now: install -m 600 .env $(DEPLOY)/.env, then make deploy"

wait-up:
	@for i in $$(seq 1 30); do \
		curl -sf --max-time 2 http://127.0.0.1:$(PORT)/api/health >/dev/null && \
		{ echo "up: $$(curl -s http://127.0.0.1:$(PORT)/api/health)"; exit 0; }; sleep 1; done; \
	echo "THE SERVICE DID NOT ANSWER"; docker logs --tail 30 casambi-bridge; exit 1

status:  ## Is it up, what is deployed, what has it logged?
	@docker ps --filter name=^casambi-bridge$$ --format '{{.Names}} {{.Status}}'
	@echo "deployed: $$(git -C $(DEPLOY) rev-parse --short HEAD 2>/dev/null) | working copy: $$(git rev-parse --short HEAD)"
	@curl -s --max-time 3 http://127.0.0.1:$(PORT)/api/health; echo
	@docker logs --tail 10 casambi-bridge 2>&1

logs:  ## Follow the container's log (Ctrl-C to stop; never from a tool call)
	docker logs -f --tail 50 casambi-bridge

stop:  ## Stop the container: frees the Bluetooth adapter for other tools
	cd $(DEPLOY) && docker compose stop

.PHONY: help setup test lint format check verify deploy install-service wait-up status logs stop
