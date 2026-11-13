# casambi-bridge. See CLAUDE.md before running anything that touches the radio.
.DEFAULT_GOAL := help
SHELL := /bin/bash
VENV := .venv
PY   := $(VENV)/bin/python

DEPLOY := $(HOME)/.local/lib/casambi-bridge
# A value from a .env file, quotes taken off as Compose takes them off.
envval = $(shell sed -n 's/^$(1)=//p' $(2) 2>/dev/null | tail -n 1 | sed "s/^['\"]//; s/['\"]$$//")
# The port the deployed service answers on: its own .env's, 8097 when unset.
PORT   ?= $(or $(call envval,HTTP_PORT,$(DEPLOY)/.env),8097)

help:  ## Show this help
	@grep -hE '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-15s %s\n", $$1, $$2}'

$(VENV):
	python3 -m venv $(VENV)

setup: $(VENV)  ## Create the venv, install the package with its dev tools, and the commit hook
	$(VENV)/bin/pip install -q --upgrade pip
	$(VENV)/bin/pip install -q -c requirements.lock -e ".[dev]"
	git config core.hooksPath tools/hooks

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

# Ships the commit `make verify` passed on, which must be origin/main: never a working copy.
deploy: verify  ## Build the verified commit in the deploy tree and restart the container
	@test -d $(DEPLOY)/.git || { echo "no deploy tree: run 'make install-service' first"; exit 1; }
	@test -z "$$(git status --porcelain)" || { echo "the working copy is dirty: commit and push first"; exit 1; }
	@git fetch -q origin && test "$$(git rev-parse HEAD)" = "$$(git rev-parse origin/main)" \
		|| { echo "HEAD is not origin/main: push first"; exit 1; }
	@# Docker would create a missing state directory as root; it must be the host user's, mode 700.
	@state="$(call envval,STATE_DIR_HOST,$(DEPLOY)/.env)"; \
		test -n "$$state" || { echo "STATE_DIR_HOST is not set in $(DEPLOY)/.env"; exit 1; }; \
		install -d -m 700 "$$state"
	@# A failed build or start puts the previous commit back up (its layers are cached), so the tree
	@# always names what is running.
	@sha=$$(git rev-parse HEAD); prev=$$(git -C $(DEPLOY) rev-parse HEAD); \
		up() { cd $(DEPLOY) && CASAMBI_BUILD=$$(git rev-parse --short HEAD) docker compose up -d --build --quiet-pull; }; \
		git -C $(DEPLOY) fetch -q origin && git -C $(DEPLOY) reset -q --hard "$$sha" && (up) \
		|| { git -C $(DEPLOY) reset -q --hard "$$prev"; (up); \
		     echo "DEPLOY FAILED: back at $$(git -C $(DEPLOY) rev-parse --short HEAD)"; exit 1; }
	@# Each build leaves the image it replaced dangling; this project's alone are removed.
	docker image prune -f --filter label=org.opencontainers.image.title=casambi-bridge >/dev/null
	@$(MAKE) --no-print-directory wait-up

install-service:  ## First time: clone the deploy tree; then put .env in it and run make deploy
	@state="$(call envval,STATE_DIR_HOST,.env)"; test -n "$$state" && install -d -m 700 "$$state"
	test -d $(DEPLOY)/.git || git clone -q "$$(git remote get-url origin)" $(DEPLOY)
	@test -f $(DEPLOY)/.env || echo "now: install -m 600 .env $(DEPLOY)/.env, then make deploy"

wait-up:
	@for i in $$(seq 1 30); do \
		curl -sf --max-time 2 http://127.0.0.1:$(PORT)/api/health >/dev/null && \
		{ echo "up: $$(curl -s http://127.0.0.1:$(PORT)/api/health)"; exit 0; }; sleep 1; done; \
	echo "THE SERVICE DID NOT ANSWER"; docker logs --tail 30 casambi-bridge; exit 1

status:  ## Is it up, what is deployed, what has it logged?
	@docker ps --filter name=^casambi-bridge$$ --format '{{.Names}} {{.Status}}'
	@echo "running: $$(curl -s --max-time 3 http://127.0.0.1:$(PORT)/api/health \
		| python3 -c 'import json,sys; print(json.load(sys.stdin)["build"])' 2>/dev/null || echo 'no answer')" \
		"| deploy tree: $$(git -C $(DEPLOY) rev-parse --short HEAD 2>/dev/null) | working copy: $$(git rev-parse --short HEAD)"
	@curl -s --max-time 3 http://127.0.0.1:$(PORT)/api/health; echo
	@docker logs --tail 10 casambi-bridge 2>&1

logs:  ## Follow the container's log (Ctrl-C to stop; never from a tool call)
	docker logs -f --tail 50 casambi-bridge

stop:  ## Stop the container: frees the Bluetooth adapter for other tools
	cd $(DEPLOY) && docker compose stop

.PHONY: help setup test lint format check verify deploy install-service wait-up status logs stop
