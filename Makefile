.PHONY: setup lint format test test-integration controller clean-mininet

RYU_VENV ?= $(HOME)/.venvs/5g-slicing-ryu

setup:            ## one-time setup (apt + Python envs)
	bash scripts/setup-wsl.sh

lint:             ## ruff checks
	ruff check . && ruff format --check .

format:
	ruff check --fix . && ruff format .

test:             ## unit tests (no root needed)
	pytest -m "not integration"

test-integration: ## Mininet tests (needs sudo)
	sudo -E env "PATH=$$PATH" pytest -m integration

controller:       ## start the slicing controller (Ryu, OpenFlow 1.3)
	$(RYU_VENV)/bin/ryu-manager --ofp-tcp-listen-port 6653 controller/slicing_controller.py

clean-mininet:    ## clean up after a crashed Mininet run (also kills ryu-manager)
	sudo mn -c
