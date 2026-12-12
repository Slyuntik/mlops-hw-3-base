CONFIG ?= baseline
CONCURRENCY ?= 4
export CONFIG
run = docker compose exec -T agent python
.env:
	python3 tools/env.py
up: .env
	docker compose up --build -d --wait
	$(run) -c 'import psycopg,os; psycopg.connect(os.environ["DB"],autocommit=True).execute(open("schema.sql").read())'
health:
	$(run) -c 'import httpx; print(httpx.get("http://localhost:8000/health").raise_for_status().json())'
seed:
	$(run) rag.py
test:
	$(run) tools/validate_data.py
	$(run) -m pytest -q -o asyncio_default_fixture_loop_scope=function
release: test
	python3 tools/score.py
eval load:
	$(run) bench.py $@ $(CONFIG) $(CONCURRENCY)
load-all:
	$(MAKE) load CONCURRENCY=1
	$(MAKE) load CONCURRENCY=4
	$(MAKE) load CONCURRENCY=8
down:
	docker compose down
clean:
	docker compose down -v
.PHONY: load-all release up health seed test eval load down clean
