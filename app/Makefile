.PHONY: dev verify test lint build scan check-headers up down

PYTHON ?= python3
PYTEST ?= pytest

dev:
	@test -f .env || cp .env.example .env
	$(PYTHON) -m pip install -q -r backend/requirements.txt
	cd frontend && npm install
	( uvicorn backend.main:app --reload --port 8000 & cd frontend && npm run dev )

verify:
	$(PYTHON) -B -m py_compile backend/main.py backend/config.py backend/errors.py backend/limits.py backend/observability.py backend/providers/*.py backend/security/*.py scripts/colab_comfy_server.py scripts/check_comfy_endpoints.py scripts/load_test.py
	$(PYTHON) -B -c "import json; d=json.load(open('backend/workflows/z_image_turbo_api.json')); assert d['7']['class_type']=='ConditioningZeroOut' and d['10']['class_type']=='SaveImageWebsocket' and d['8']['inputs']['cfg']==1; print('workflow OK')"

test:
	$(PYTEST) -v tests/ --cov=backend.security.safety_guard --cov=backend.security.trial_manager --cov=backend.providers.comfy_client --cov=backend.providers.llm_router --cov-report=term-missing
	cd frontend && npm test
	cd lovable-frontend && npm test

lint:
	@command -v ruff >/dev/null 2>&1 && ruff check backend scripts tests || (echo "ruff not installed; falling back to py_compile" && $(MAKE) verify)

build:
	docker compose -f docker-compose.prod.yml build

scan:
	@command -v gitleaks >/dev/null 2>&1 && gitleaks detect --source .. || echo "NOT RUN: gitleaks not installed"
	@command -v pip-audit >/dev/null 2>&1 && pip-audit -r backend/requirements.txt || echo "NOT RUN: pip-audit not installed"
	@command -v npm >/dev/null 2>&1 && (cd frontend && npm audit --omit=dev) || echo "NOT RUN: npm not installed"

check-headers:
	$(PYTEST) -v tests/test_phase_e_colab_and_headers.py -k "header"

up:
	@test -f .env || cp .env.example .env
	docker compose up -d

down:
	docker compose down
