# sre-agent-mesh - one command, one diagnosed incident
SHELL := /bin/bash
PY ?= python3
CLUSTER ?= sre-mesh
SCENARIO ?= oom-kill
DEMO_ARGS ?=

.PHONY: help install up mesh demo eval fault reset status logs down clean

help:
	@echo "make install   install host Python dependencies (once)"
	@echo "make up        kind cluster + app images + manifests + Prometheus port-forward"
	@echo "make mesh      start 2 MCP servers and 3 A2A agents on the host"
	@echo "make demo      inject one fault, run the mesh, assert the diagnosis end to end"
	@echo "make eval      run all 3 scenarios and write results.md"
	@echo "make fault SCENARIO=bad-config|oom-kill|slow-dependency"
	@echo "make reset     restore the healthy baseline"
	@echo "make down      stop the mesh and delete the kind cluster"

install:
	$(PY) -m pip install -r requirements.txt

up:
	CLUSTER=$(CLUSTER) bash scripts/up.sh

mesh:
	PY=$(PY) bash scripts/mesh.sh

demo: up mesh
	$(PY) scripts/demo.py $(DEMO_ARGS)

eval: up mesh
	$(PY) scripts/eval.py

fault:
	$(PY) scripts/fault.py inject --scenario $(SCENARIO)

reset:
	$(PY) scripts/fault.py reset

status:
	kubectl -n shop get pods,deploy -o wide

logs:
	@tail -n 25 out/logs/*.log 2>/dev/null || true

down:
	CLUSTER=$(CLUSTER) bash scripts/down.sh

clean:
	rm -rf out
