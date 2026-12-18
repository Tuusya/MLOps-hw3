.PHONY: env validate db-up db-tables up down clean
CONFIG ?= baseline
CONCURRENCY ?= 1
env:
	cp -n .env.example .env || true

validate:
	python3 tools/validate_data.py

db-up:
	docker compose up -d db

db-tables:
	docker compose exec db psql -U nimbus -d nimbusdesk -c "\dt domain.*" -c "\dt agent.*"

up:
	docker compose up -d --build

down:
	docker compose down

clean:
	docker compose down -v
seed:
	docker compose run --rm domain python -m app.seed

test:
	docker compose exec agent python -m pytest -v tests/test_agent.py

eval:
	docker compose exec -e AGENT_CONFIG=configs/$(CONFIG).yaml agent python -m app.eval

load:
	docker compose exec -e AGENT_CONFIG=configs/$(CONFIG).yaml agent python -m app.load --concurrency $(CONCURRENCY)		