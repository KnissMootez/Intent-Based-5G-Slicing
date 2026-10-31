.PHONY: setup lint format test test-integration controller verify live monitoring monitoring-down agent chat eval up down docker-chat deployed remove-slice reset-slices clean-mininet

RYU_VENV ?= $(HOME)/.venvs/5g-slicing-ryu
SLICES ?= slices/stage1.json
LINK_MBPS ?= 100

setup:            ## one-time setup (apt + Python envs)
	bash scripts/setup-wsl.sh

lint:             ## ruff checks
	ruff check . && ruff format --check .

format:
	ruff check --fix . && ruff format .

test:             ## unit tests (no root needed)
	pytest -m "not integration"

test-integration: ## real traffic in the network image (Docker; also runs in CI)
	bash scripts/test-network.sh

controller:       ## start the slicing controller (Ryu, OpenFlow 1.3)
	$(RYU_VENV)/bin/ryu-manager --ofp-tcp-listen-port 6653 controller/slicing_controller.py

verify:           ## measure every slice in $(SLICES) under contention (needs sudo)
	sudo env "PATH=$$PATH" RYU_VENV=$(RYU_VENV) LINK_MBPS=$(LINK_MBPS) python -m slicing.verify $(SLICES)

live:             ## run the live network; follows slices/deployed.json (Ctrl+C to stop)
	sudo env "PATH=$$PATH" RYU_VENV=$(RYU_VENV) LINK_MBPS=$(LINK_MBPS) python -m slicing.live

monitoring:       ## Prometheus + Grafana for the live network: http://localhost:3000
	docker compose -f monitoring/compose.yaml up -d
	@echo "Grafana: http://localhost:3000   Prometheus: http://localhost:9090"

monitoring-down:  ## stop Prometheus + Grafana
	docker compose -f monitoring/compose.yaml down

agent:            ## intent -> verified slice: make agent INTENT="..." [REPLACES=name]
	sudo env "PATH=$$PATH" RYU_VENV=$(RYU_VENV) LINK_MBPS=$(LINK_MBPS) python -m slicing.agent "$(INTENT)" $(if $(REPLACES),--replaces $(REPLACES))

chat:             ## talk to the system: deploy, change, remove, ask for status
	sudo env "PATH=$$PATH" RYU_VENV=$(RYU_VENV) LINK_MBPS=$(LINK_MBPS) python -m slicing.chat

eval:             ## score the agent on eval/cases.yaml (quiet machine!): make eval [ONLY=id,id]
	sudo env "PATH=$$PATH" RYU_VENV=$(RYU_VENV) LINK_MBPS=$(LINK_MBPS) python -m slicing.evaluate $(if $(ONLY),--only $(ONLY))

up:               ## the whole stack in containers; Grafana on http://localhost:3000
	docker compose up -d --build
	@echo "Web chat: http://localhost:8090   Grafana: http://localhost:3000   API docs: http://localhost:8090/docs"

down:             ## stop the stack
	docker compose down

docker-chat:      ## talk to the system running in containers
	docker compose exec agent python -m slicing.chat

deployed:         ## list the slices currently deployed
	python -m slicing.agent --list

remove-slice:     ## remove one deployed slice: make remove-slice NAME=...
	python -m slicing.agent --remove "$(NAME)"

reset-slices:     ## remove every deployed slice
	python -m slicing.agent --reset

clean-mininet:    ## clean up after a crashed Mininet run (also kills ryu-manager)
	sudo mn -c
