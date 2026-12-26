.PHONY: dev verify up down

dev:
	@test -f .env || cp .env.example .env
	python3 -m pip install -q -r backend/requirements.txt
	cd frontend && npm install
	( uvicorn backend.main:app --reload --port 8000 & cd frontend && npm run dev )

verify:
	python3 -m py_compile backend/main.py backend/providers/*.py backend/security/*.py scripts/colab_comfy_server.py
	python3 -c "import json; d=json.load(open('backend/workflows/z_image_turbo_api.json')); assert d['7']['class_type']=='ConditioningZeroOut' and d['10']['class_type']=='SaveImageWebsocket' and d['8']['inputs']['cfg']==1; print('workflow OK')"

up:
	@test -f .env || cp .env.example .env
	docker compose up -d

down:
	docker compose down
