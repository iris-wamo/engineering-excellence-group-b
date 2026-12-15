.PHONY: incident-redis-stop
incident-redis-stop: ## Simulate the incident: stop the Redis container (app keeps running)
	docker compose stop redis
	@docker compose ps -a redis

.PHONY: incident-redis-start
incident-redis-start: ## Restore Redis and wait until the api container reports ready again
	docker compose start redis
	@docker compose ps redis
	@printf 'Waiting for /ready'
	@for i in $$(seq 1 30); do \
		if curl -sf localhost:8000/ready > /dev/null; then printf ' ok\n'; exit 0; fi; \
		printf '.'; sleep 2; \
	done; \
	printf '\n/ready did not recover within 60s; check `make incident-ready`\n'; exit 1

.PHONY: incident-ready
incident-ready: ## Print the readiness probe and the container status of every service
	@curl -s -w '\nGET /ready -> HTTP %{http_code}\n\n' localhost:8000/ready
	@docker compose ps
