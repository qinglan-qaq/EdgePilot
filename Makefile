PYTHON ?= python
COMPOSE ?= docker compose -f docker/compose/docker-compose.yml
COMPOSE_ENV ?= docker/compose/.env.example
MAKE ?= make

.PHONY: up app down migrate test test-vision test-edge test-omni test-go test-web \
        e2e compose-config offline-dry-run offline-vision-dry-run verify

up:
	$(COMPOSE) --env-file $(COMPOSE_ENV) up -d
	PYTHON="$(PYTHON)" bash scripts/wait_for_stack.sh

app:
	$(COMPOSE) --env-file $(COMPOSE_ENV) --profile app up -d --build

down:
	$(COMPOSE) --env-file $(COMPOSE_ENV) down

migrate:
	cd backend && $(PYTHON) -m alembic upgrade head

test:
	cd backend && $(PYTHON) -m pytest tests -q

# P4 Task 17：edge-agent 单测（不依赖网络/MQTT broker/数据库）。
test-edge:
	cd edge-agent && $(PYTHON) -m pytest tests -q

# vision-service 单测（不加载真实权重；RUN_REAL_YOLO 默认跳过真实模型用例）。
test-vision:
	cd vision-service && $(PYTHON) -m pytest -q

# OmniHarness 非 Docker 单测（pyproject 默认排除 docker marker）。
test-omni:
	cd OmniHarness && $(PYTHON) -m pytest -q

# Go 端云同步守护进程单测。
test-go:
	cd OmniHarness/cmd/edge-daemon && go test ./...

# 前端单测与生产构建。
test-web:
	cd web && npm test && npm run build

# 用 .env.example 校验 base + observability compose 配置。
compose-config:
	$(COMPOSE) --env-file $(COMPOSE_ENV) --profile app config -q
	$(COMPOSE) -f docker/compose/docker-compose.observability.yml \
		--env-file $(COMPOSE_ENV) --profile app --profile observability config -q

# 离线包前置检查（不构建、不写产物）。
offline-dry-run:
	bash scripts/offline_pack.sh --dry-run

offline-vision-dry-run:
	bash scripts/offline_pack.sh --vision --dry-run

# P3 退出验收：一次请求产出 6 行 agent_runs / 6 个 agent span 同 trace。
e2e:
	cd backend && $(PYTHON) -m pytest tests -q -m e2e

verify:
	$(MAKE) up
	$(MAKE) migrate
	$(MAKE) test
	$(MAKE) test-vision
	$(MAKE) test-edge
	$(MAKE) test-omni
	$(MAKE) test-go
	$(MAKE) test-web
	$(MAKE) compose-config
	$(MAKE) offline-dry-run
	$(MAKE) offline-vision-dry-run
