.PHONY: up down logs ps test reset

up:
	docker compose up -d

down:
	docker compose down -v

ps:
	docker compose ps

logs:
	docker compose logs -f --tail=50

test:
	.venv/bin/pytest -v tests/

reset:
	curl -s -X POST http://localhost:8000/api/v1/faults/reset | python3 -m json.tool
