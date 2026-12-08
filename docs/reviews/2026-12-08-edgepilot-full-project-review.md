# EdgePilot 全项目代码走读与技术审查（2026-12-08）

## 0. 文档定位与阅读方式

这是一份“从上到下、从总到分”的代码走读，不是发布门禁报告。目标是让一位新接手的技术负责人能在一天内回答四个问题：

1. 这个系统由哪些进程和服务组成，数据怎么流？
2. 每个模块的边界在哪里，关键代码怎么写？
3. 哪些设计是对的，哪些地方还只是演示级？
4. 如果要继续演进，先动哪里、后动哪里？

阅读顺序建议：第 1 章结论 → 第 2–3 章全景 → 第 4 章后端（主体）→ 第 5 章前端 → 第 6–8 章三个独立子系统 → 第 9–10 章横向问题 → 第 11 章路线。

### 审查基线

| 项 | 值 |
|---|---|
| 仓库 | `E:\EdgePilot` |
| 分支 / HEAD | `main` / `c3f7504`（工作区有未跟踪的 review/spec/plan 文档与 `.worktrees/`） |
| 方法 | 只读走读 + 关键代码抽查；未修改业务代码、未跑全量测试 |
| 代码规模 | 后端 206 文件 / 31,355 行；前端 90 文件 / 25,697 行；vision-service 10 / 1,480；edge-agent 11 / 1,020；OmniHarness 约 47 / 26,703（Python + Go）；测试约 170 文件 / 1,600+ 用例定义 |
| 行号口径 | 均为当前工作区真实行号；`file:line` 可直接检索 |

### 修订记录

| 版本 | 日期 | 说明 |
|---|---|---|
| v1 | 2026-12-08 | 首次全量走读：范围 `main @ c3f7504` |
| v1.1 | 2026-12-08 | 补写 §10.1/§10.2/§13.1：三个未合并分支的修复对账、裁决、验证边界与残留风险；同步 §1.3、§9.5、§9.6、§11 的补写注记 |
| v1.2 | 2026-12-08 | 三个分支已合并到 `main`（`fdd913a`、`7c02ba2`、`2c622a7`）；更新 §1.3、§9.6、§10.1、§13.1 的合并状态 |
| v1.3 | 2026-12-08 | `main` 与三条修复分支已推送到 `origin`（`main = ae4cc9a`）；更新 §10.1 推送状态 |

> 说明：2026-12-07 的 P1–P5 Critical 修复复审（`docs/reviews/2026-12-07-omniharness-p1-p5-critical-repair-review.md`）只覆盖 OmniHarness 的止血批次。本文把整个 EdgePilot 仓库纳入范围，两文结论可叠加，不互相替代。

---

## 1. 执行摘要

### 1.1 一句话结论

**骨架是工程化的，不是 demo 拼装；但“能演示”和“能生产”之间还隔着四类硬问题：安全默认值、交付语义、多租户一致性、运维闭环。**

系统的主体是 Python FastAPI 控制面 + Vue 3 控制台 + 两个边缘/推理子系统（edge-agent、vision-service）+ 一个独立的 Agent 运行时（OmniHarness）。分层方向、租户收口、工作流状态机、观测旁路这些“难而正确”的部分已经做了；剩下的债务集中在默认配置、失败路径和单机假设上，属于可以按优先级偿还的类型。

### 1.2 做得对的地方（值得保留）

1. **租户不是参数，是上下文。** `core/tenancy.py` 用 `ContextVar` 保存租户，`BaseRepository.select/count` 无条件追加 `tenant_id` 过滤，缺失租户直接抛错而不是返回全量（`backend/app/repositories/base.py:18-22`）。这是很多同规模项目做不到的。
2. **工作流是“数据库状态机 + 节点租约”，不是内存编排。** 运行和全部节点行在同一事务预插，worker 用一条条件 UPDATE 抢占租约，心跳续租，崩溃后 stale 重投（`backend/app/workflow/engine.py:1238-1275`）。
3. **观测是严格旁路。** 有界队列 + 非阻塞写入 + 批量事务 + 失败重试/降级，`NullTrace/NullSpan` 保证关闭时零影响（`backend/app/observability/`）。
4. **前端竞态治理扎实。** 401 刷新单飞、每个域一个单调令牌、快照 objectURL 代际回收、筛选以 URL 为单一事实源（`web/src/api/http.ts`、`web/src/stores/`）。
5. **“不伪造数据”是贯穿约束。** RAG 无 embedding 写 NULL、Vision 缺权重报 degraded、指标缺失显示“未上报”、Mock 数据显式标记。这比“看起来完整”更有价值。

### 1.3 必须先处理的八个问题（按优先级）

| # | 问题 | 证据 | 后果 |
|---|---|---|---|
| 1 | JWT 默认密钥，且 Fernet 密钥由 JWT 密钥派生 | `backend/app/core/config.py:42-45`、`core/crypto.py:26-30`；compose 未注入 `JWT_SECRET` | 默认部署可伪造任意角色 token，数据库里的模型 API Key 可被解密 |
| 2 | 登出不撤销 refresh token | `api/v1/auth.py:40-49`、`services/auth_service.py:106-117` | 被盗 refresh token 在 7 天内仍可换新 access token |
| 3 | 登录无限流 | `core/rate_limit.py` 已实现但全仓无路由引用 | 可在线撞库；Argon2 只提高单次成本 |
| 4 | access token 的 `tid` 未与用户实际租户比对 | `api/deps.py:35-44` | 与问题 1 组合可把任意用户放进任意租户；即使密钥安全也缺纵深防御 |
| 5 | edge-agent outbox 在 paho 入队后即 ack，不等 PUBACK | `edge-agent/edge_agent/outbox.py:178-189`、`mqtt_client.py:198-212` | 进程崩溃窗口内消息既不在 SQLite 也不在 broker，违反“至少一次” |
| 6 | 后端 MQTT 队列满直接丢弃，edge 已提前删行 | `backend/app/messaging/mqtt/client.py:193-200` | 端到端事件丢失，且两端都认为自己成功 |
| 7 | 健康检查只探活不探依赖；迁移手工执行 | `backend/app/main.py:168-170`、`Makefile:18-19`、`docker-compose.yml:96-101` | PG/Redis/MQ 挂掉仍 healthy；升级先起应用会 500 |
| 8 | 基础设施端口发布到 `0.0.0.0` 且弱口令/匿名 | `docker-compose.yml:7-50`、`docker/mosquitto/mosquitto.conf:2` | 同网段任何人可直连 PG/Redis/RabbitMQ/MQTT |

> **2026-12-08 补写状态**：本表是 `main @ c3f7504` 的基线事实。第 1/3/5/23 项已在 `fix/mvp-backend-security-parity` 修复；第 10 项已在 `fix/mvp-control-rehydrate` 完成“只读可见”；第 28 项仅完成 README 口径修正。三条分支已合并到 `main`（见 §10.1）；逐条提交、测试与残留风险见 §10.1。

### 1.4 一句话评价各模块

| 模块 | 评价 |
|---|---|
| backend | 分层正确、状态机扎实；安全默认值和失败路径是主要短板 |
| web | 竞态/鉴权细节优于同规模项目；缺懒加载、lint、守卫测试 |
| vision-service | 独立进程、结果先落盘、三重校验，设计正确；取消/日志/内存上限不足 |
| edge-agent | outbox 思路对，但交付语义、TLS、冷启动三处未闭环 |
| OmniHarness | 事件溯源 + worktree 隔离 + 沙箱验证，方向正确；六个能力诚实标 PARTIAL |

---

## 2. 仓库全景

### 2.1 顶层文件树

```text
E:\EdgePilot
├─ .github/workflows/ci.yml          仅 backend job：PG + Redis service，pytest
├─ Makefile                          up / app / down / migrate / test / e2e / verify
├─ README.md / README.en.md           696 / 237 行，本地部署与演示主文档
├─ docker/
│  ├─ api.Dockerfile                 python:3.11-slim，uvicorn
│  ├─ worker.Dockerfile              未被 compose 引用（死资产）
│  ├─ vision.Dockerfile              CPU torch + 外置权重 + HEALTHCHECK
│  ├─ compose/
│  │  ├─ docker-compose.yml          4 基础服务 + app profile + vision profile
│  │  ├─ docker-compose.observability.yml  Prometheus + Grafana overlay
│  │  └─ .env.example
│  ├─ postgres/init/01-create-test-db.sql
│  ├─ mosquitto/mosquitto.conf       allow_anonymous true
│  └─ observability/                 prometheus.yml + grafana provisioning
├─ backend/
│  ├─ app/                           控制面主体（见 4.1）
│  ├─ agents/prompts/                6 个内置 Agent Prompt
│  ├─ demo/fixtures/                 LLM mock 夹具
│  ├─ migrations/versions/           Alembic 0001–0009
│  ├─ scripts/                       演示数据 / 用户 / 清理（10 文件 2,575 行）
│  └─ tests/{unit,integration,e2e,contract,fixtures}
├─ web/
│  ├─ src/                           Vue 3 控制台（见 5.1）
│  ├─ tests/                         27 个 Vitest spec
│  ├─ Dockerfile                     npm run dev（demo-only）
│  └─ vite.config.ts                 /api 代理到 127.0.0.1:8000
├─ vision-service/
│  ├─ app/                           FastAPI + Ultralytics YOLO11n（见 6.1）
│  ├─ scripts/fetch_model.py
│  ├─ weights/                       外置权重，不入镜像
│  └─ tests/
├─ edge-agent/
│  ├─ edge_agent/                    MQTT 边缘 Agent + SQLite outbox（见 7.1）
│  └─ tests/
├─ OmniHarness/
│  ├─ runtime/                       事件溯源运行时（见 8.1）
│  ├─ workspace/                     沙箱 / 快照 / swarm worktree
│  ├─ harness_control/               FastAPI 控制面
│  ├─ cmd/edge-daemon/               Go 端云同步 daemon
│  ├─ eval/                          录制 / 回放 / Span
│  ├─ proto/                         端云协议
│  └─ tests/{runtime,workspace,sync,harness_control,eval,chaos}
├─ scripts/                          offline_pack / retention / bench_* / wait_for_stack
├─ docs/                             architecture / api / er / runbook / specs / plans / reviews
├─ dist/ var/ .worktrees/            生成物 / 运行时 / 本地 worktree（非产品代码）
└─ docker/compose/.env               本机存在但被 gitignore
```

### 2.2 模块矩阵

| 模块 | 语言 | 文件 / 行数 | 进程 | 入口 | 测试 |
|---|---|---:|---|---|---|
| backend | Python 3.11 | 206 / 31,355 | api、worker、scheduler | `app.main:app` | unit 44 / integration 54 / e2e 1 / contract 1 |
| web | TS + Vue 3 | 90 / 25,697 | 静态站点 / Vite | `src/main.ts` | 26 spec / 217 it |
| vision-service | Python | 10 / 1,480 | 独立容器 | `app.main:app` | 7 文件 / 48 用例 |
| edge-agent | Python | 11 / 1,020 | 边缘进程 | `edge_agent/main.py` | 1 文件 / 8 用例 |
| OmniHarness | Python + Go | ~47 / 26,703 | 控制面 / daemon / CLI | `harness_control`、`cmd/edge-daemon` | 36 文件 / 600 用例 |

### 2.3 依赖方向

```text
web  ──HTTP/JSON──▶  backend API
                         │
        ┌────────────────┼──────────────────┐
        ▼                ▼                  ▼
   PostgreSQL        Redis / RabbitMQ    MQTT broker
        ▲                │                  ▲
        │                │                  │
   worker/scheduler ─────┘             edge-agent
        │
        ▼
   OmniHarness 控制面 ──▶ workspace / sandbox / trace
        ▲
        │ HTTP
   backend/app/harness

   vision-service ◀──HTTP── backend/app/vision
        │
        └── 共享卷（视频 + result.json）
```

---

## 3. 运行时拓扑

### 3.1 Compose 服务

| 服务 | profile | 主机端口 | 依赖 | healthcheck | 关键点 |
|---|---|---|---|---|---|
| postgres | 默认 | 5433→5432 | — | `pg_isready` | pgvector:pg16；首次空卷才建测试库 |
| redis | 默认 | 6379 | — | `redis-cli ping` | AOF；无密码 |
| mosquitto | 默认 | 1883 | — | 无 | 匿名；api 不依赖它 |
| rabbitmq | 默认 | 5672 / 15672 | — | `diagnostics ping` | 管理口暴露 |
| api | app | 8000 | PG/Redis/Rabbit healthy | `GET /health` | 静态健康检查 |
| worker | app | — | 同上 | 无 | 复用 api 镜像 + command |
| scheduler | app | — | 同上 | 无 | Celery beat，state 在 `/tmp` |
| vision | vision | 127.0.0.1:8001 | — | Dockerfile `/health` | 权重外置卷；缺权重 degraded |
| prometheus / grafana | observability | 9090 / 3000 | — | 无 | Grafana 默认口令 |

### 3.2 启动顺序与失败策略

```text
docker compose up
  ├─ postgres / redis / rabbitmq 先 healthy
  ├─ api: lifespan
  │    ├─ ffmpeg/ffprobe 自检（失败只记日志）
  │    ├─ reset_tracer + BatchWriter + collector.start
  │    ├─ MQTT（可选，失败只记日志）
  │    ├─ NodeSweeper（可选）
  │    └─ VisionSyncPoller（可选）
  ├─ worker: Celery worker（常驻事件循环）
  └─ scheduler: Celery beat（审批超时 + stale 重投）
```

设计意图很明确：**可选子系统失败不能拖垮主 API**。代价是“启动成功”不代表“依赖可用”，必须靠 readiness/告警补足（见 10.2）。

---

## 4. 后端（backend/app）

### 4.1 分层与目录树

```text
backend/app/
├─ main.py                    应用工厂、lifespan、异常信封、/health、/metrics
├─ db.py                      懒加载 async engine + session factory + get_db
├─ worker.py                  Celery app、常驻事件循环、信号处理
├─ core/                      配置、安全、租户、异常、限流、分页、加密、日志、指标
├─ api/
│  ├─ deps.py                 Bearer 解析、当前用户、角色、租户注入
│  └─ v1/                     19 个 router（auth/dashboard/users/models/agents/tools/
│                             audit/nodes/devices/events/workflows/runs/knowledge/
│                             vision/harness + observability 4 个）
├─ services/                  27 文件 6,433 行，业务编排
├─ repositories/              12 文件 1,241 行，租户收口
├─ models/                    15 文件 852 行，SQLAlchemy 2.0 typed
├─ schemas/                   13 文件 940 行，Pydantic DTO
├─ workflow/                  engine 1,402 / validator 856 / expression 409 / dsl 97
├─ agents/                    supervisor 1,052 / llm 645 / base 447 / report 287
├─ tools/                     registry 594 + builtin 732
├─ rag/                       retriever 450 / service 199 / chunking 168
├─ adapters/                  base 212 / policy 127 / profile 125 / 各驱动
├─ messaging/mqtt/            client 382 / handlers 387 / dedupe 138 / topics 122
├─ harness/                   tools 586 / client 174 / workflow 127 / approval 122
├─ observability/             tracer/collector/writer/propagation/live/sse
├─ vision/                    旧进程内检测链路（rules 508 / snapshot 131）
└─ tasks/workflow_tasks.py    Celery 任务：execute_run / 审批超时 / stale 重投
```

一句话概括分层：**API 薄、Service 编排、Repository 收口租户、Model 只做持久化**。API 层不写业务事务，Service 不依赖 FastAPI，Repository 不允许调用方手写租户条件。

### 4.2 应用启动与生命周期

```python
# backend/app/main.py:87-99
        try:
            from app.adapters import tooling_status

            logger.info("device_tooling %s", await asyncio.to_thread(tooling_status))
        except Exception:  # noqa: BLE001 - 自检不得阻断 API 启动
            logger.exception("device_tooling 自检失败")

        # EventCollector 的队列与事件循环强绑定；每个应用生命周期重建一次
        # tracer，避免同一进程内多次启停（测试/热重载）复用旧循环的队列。
        reset_tracer()
        set_writer(BatchWriter(get_session_factory(),
                               live=LiveLayer(s.redis_url, s.obs_live_ttl_seconds)))
        await get_tracer().collector.start()
```

要点：

- 外部工具自检放线程池，吞异常；MQTT / Vision / Harness 都是“配置门禁 + 启动失败不阻断”。
- `reset_tracer()` 是为了让 `EventCollector` 的 asyncio 队列绑定当前事件循环，测试热重载不会复用旧循环。
- 关闭顺序是 Vision → sweeper → MQTT → collector（`main.py:141-160`），先停生产者再停消费者。

`/health` 与 `/metrics` 在 `main.py:168-175`，前者只返回 `{"status":"ok","env":...}`，不查依赖；后者无鉴权。

### 4.3 请求管线：中间件 → 鉴权 → 租户

请求进入后先经过 `MetricsMiddleware`（外层计时，path 用路由模板避免高基数），再经过 `RequestIdMiddleware`（生成/透传 `X-Request-Id`），然后进入路由依赖 `get_current_user`。

```python
# backend/app/api/deps.py:30-44
    if payload.get("typ") != "access":
        raise Unauthorized("令牌类型错误")
    if await is_denied(payload.get("jti")):
        raise Unauthorized("令牌已失效")

    try:
        tenant_id = uuid.UUID(payload["tid"])
    except (KeyError, TypeError, ValueError):
        raise Unauthorized("令牌无效") from None

    token = set_tenant_id(tenant_id)
    try:
        user = await session.get(User, int(payload["sub"]))
    except Exception:
        reset_tenant_id(token)
        raise Unauthorized("令牌无效") from None
```

这段代码是租户隔离的入口：**租户来自已签名 JWT 的 `tid`，不来自请求参数**；access 类型与 denylist 在校验用户之前；失败时恢复租户上下文，避免污染同一协程后续请求。

但这里有一个缺口：`session.get(User, sub)` 没有校验 `user.tenant_id == tenant_id`。正常签发不会出问题，但在默认密钥可伪造的前提下，这是“第二道锁也没上”。

### 4.4 API 层

`api/v1/router.py:24-44` 在 `/api/v1` 下挂 19 个 router。路由职责按聚合根划分，权限用 `require_role` 依赖表达：

- 读接口：任意登录角色；
- 写接口：`operator/admin`；
- 用户、审计、工作流发布、视觉删除：`admin`；
- 审批：不只看角色，还要命中节点 `approvers`（`services/run_service.py:430-435`）。

API 层整体偏薄，但有两个例外：`api/v1/vision.py` 737 行、`api/v1/devices.py` 369 行，包含较多编排与清理逻辑，与“API 薄”的约定不一致。

### 4.5 Service 层

Service 是业务事务边界。两个典型片段：

```python
# backend/app/services/auth_service.py:53-63
        user = await self.session.scalar(
            select(User).where(User.email == email, User.status == "active").limit(1)
        )
        # 不区分账号不存在与密码错误，避免泄露账号是否存在。
        if user is None or not verify_password(user.password_hash, password):
            raise Unauthorized("邮箱或密码错误")

        set_tenant_id(user.tenant_id)
        pair = self._issue_pair(user)
        await self._audit_login(user, ip=ip, user_agent=user_agent)
        return pair
```

登录发生在租户上下文之前，所以按 email 全局查；签发后才设置租户；错误信息对“账号不存在/密码错误”统一，避免账号枚举。代价是多租户下 email 唯一约束是 `(tenant_id, email)`（`models/user.py:10`），同一 email 可跨租户存在，登录会命中任意一个——MVP 单租户可接受，但不是多租户设计。

```python
# backend/app/services/run_service.py:189-203
        # flush 只为拿到自增 run.id；仍在同一事务内，节点行随后一起提交。
        await self.session.flush()

        for node in nodes_of(version.dsl):
            self.session.add(
                WorkflowNodeRun(
                    tenant_id=tenant_id,
                    run_id=run.id,
                    node_id=node["id"],
                    node_type=node["type"],
                    status="pending",
                    attempt=1,
                )
            )
        await self.session.commit()
```

运行创建时把**全部节点行**预插为 pending，worker 才能在任意时刻幂等推进/恢复；崩溃遗留的 running 节点靠 `attempt+1` 重试。这是“数据库是唯一事实源”的具体落地。

### 4.6 Repository 层：租户最后一道闸

```python
# backend/app/repositories/base.py:18-22
    def select(self, *where) -> Select:
        stmt = select(self.model).where(self.model.tenant_id == get_tenant_id())
        if where:
            stmt = stmt.where(*where)
        return stmt
```

所有继承 `BaseRepository` 的查询默认带租户；`count` 同样复制该约束（`:32-38`）。`get_tenant_id()` 在缺失时抛 `TenantNotSetError`，宁可报错也不返回全量。系统级跨租户扫描（stale runs、审批超时、node sweeper、vision active tasks）必须显式声明，不走这条默认路径。

### 4.7 Model / Schema

- Model：SQLAlchemy 2.0 typed，`Base/TenantMixin/TimestampMixin` 统一 `tenant_id`、`created_at/updated_at`。核心表：`workflow_runs`、`workflow_node_runs`（含 heartbeat/approval/span_id）、`workflow_versions`、`vision_events`、`agent_runs`、`harness_runs`、`audit_logs`。
- Schema：Pydantic DTO，响应模型刻意不含 `password_hash`、明文密钥；`schemas/common.py` 提供统一 `ok()` 信封与分页类型。

### 4.8 工作流引擎（最核心的 1,400 行）

执行模型是 **BFS 推进 + 节点租约 + 幂等重入**，不是一次性的内存编排。

```python
# backend/app/workflow/engine.py:1238-1266
    async def _mark_running(self, row: WorkflowNodeRun) -> bool:
        """原子抢占节点租约，返回是否成功。

        用一条条件 UPDATE 完成「抢占 + 心跳 + 起算 attempt」：只有节点仍
        ``pending`` / ``running`` / ``failed`` 且心跳为空或已过期时才更新成功。
        心跳仍新鲜意味着另一个 worker 正持有该节点（租约未过期），本次返回
        ``False``，调用方必须以 ``busy`` 让出，绝不能重复调用 LLM 或工具。
        """
        now = self._now()
        stale_before = now - timedelta(seconds=self.stale_after_s)
        statement = (
            update(WorkflowNodeRun)
            .where(
                WorkflowNodeRun.id == row.id,
                WorkflowNodeRun.status.in_(("pending", "running", "failed")),
                or_(
                    WorkflowNodeRun.heartbeat_at.is_(None),
                    WorkflowNodeRun.heartbeat_at < stale_before,
                ),
            )
            .values(
                status="running",
                heartbeat_at=now,
                started_at=func.coalesce(WorkflowNodeRun.started_at, now),
                attempt=case(
                    (
                        WorkflowNodeRun.status.in_(("running", "failed")),
                        WorkflowNodeRun.attempt + 1,
                    ),
                    else_=func.greatest(WorkflowNodeRun.attempt, 1),
                ),
            )
```

关键结论：

- **租约靠条件 UPDATE**，不是 `SELECT ... FOR UPDATE` 长期持锁；worker 崩溃后心跳过期即可被其他 worker 接管。
- **attempt 在同一 UPDATE 内递增**，避免“抢占成功但 attempt 没加”的半状态。
- **审批是暂停并释放 worker**：run/node 同时写 `waiting_approval`，approvers/expires_at/decision 全部落库（`engine.py:896-908`），批准后带 `resume_node_id` 重新入队。
- **取消优先**：`_traverse` 每节点前刷新运行状态，取消先于执行（`engine.py:507-513`）。

已知语义缺口：BFS 对多入边汇合的处理是“任一前驱到达就执行”，不等待全部前驱；end 节点只有恰好一个前驱时才透传输出（`engine.py:662-669`）。当前演示链路是线性/单分支，所以未暴露；如果编辑器允许分支汇合，会丢分支输出。

### 4.9 Agent 编排

`agents/supervisor.py` 用 LangGraph 做 Plan-and-Execute，`Send` 扇出到 device/vision/diagnosis/operations/report 五类领域 Agent，硬上限与派发白名单在代码里。`agents/llm.py` 支持 real/mock/auto，记录 usage/cost，失败返回结构化错误而不是抛裸异常。

设计上值得肯定的是：**Agent 试跑（`base.py`）与工作流节点执行复用同一套 Agent 运行契约与 `agent_runs` 落库**，不是两套并行实现。

### 4.10 工具层

`tools/registry.py` 是固定流水线：`enabled → Agent 绑定 allowlist → permission_scope → input_schema → 超时/重试 → output_schema → tool_call 埋点 → 审计`。

```python
# backend/app/tools/registry.py:327-338
    def _check_permissions(spec: ToolSpec, ctx: ToolContext | None) -> None:
        # 1) Agent 绑定 allowlist：ctx=None 或 agent_tool_ids=None 视为"无绑定"
        if ctx is not None and ctx.agent_tool_ids is not None:
            if spec.tool_id not in ctx.agent_tool_ids:
                raise ToolExecutionError("permission_denied", "该 Agent 未绑定此工具")

        # 2) 工具自身 permission_scope：本期审批类工具一律拒绝
        scope = spec.permission_scope or "read"
        if scope == "approval_required":
            raise ToolExecutionError("approval_required")
        if scope in _DENIED_SCOPES:
            raise ToolExecutionError("permission_denied")
```

第三层是 Agent 权限上限，在 `:341-344`。审批类工具不会被静默执行，而是返回结构化 `approval_required`。

### 4.11 RAG

`rag/retriever.py` 是 pgvector cosine + PostgreSQL 全文 + pg_trgm 三腿，RRF(k=60) 融合，可选 rerank。embedding 默认 Null Provider：不可用就写 NULL 并标记降级，不生成假向量。这与“不伪造数据”一致。

局限：向量腿在未配置 embedding 时实际不参与排序；RAG 的召回质量目前主要靠 FTS + trigram。

### 4.12 设备适配与出站策略

`adapters/policy.py` 对出站目标做 DNS 解析后逐 IP 校验，白名单为空即拒绝：

```python
# backend/app/adapters/policy.py:119-127
    networks = _parse_allowed(allowed_cidrs)
    for ip in addresses:
        if _forbidden(ip):
            _deny(ip, networks)
        if allow_private and _in_networks(ip, _PRIVATE_NETWORKS):
            continue
        if _in_networks(ip, networks):
            continue
        _deny(ip, networks)
```

这段是 fail-closed；链路本地/云元数据永远拒绝。但它是“解析后校验、连接时再解析”，存在 DNS rebinding TOCTOU（`services/device_link_service.py:77-84`）。另外 `vision/snapshot.py:78-87` 把 URI 直接交给 ffmpeg，没有走出站策略——当前生产调用点有限，但这是一个潜在 SSRF/本地文件读取面。

### 4.13 MQTT 接入

`messaging/mqtt/client.py` 的结构是对的：paho 回调线程只把消息拷进有界 asyncio 队列，异步 worker 逐条 dispatch，每个消息独立 session；去重优先 Redis SET NX，Redis 不可用降级进程内 LRU。

问题在失败语义：

- 队列默认 1000，满则 `dropped += 1` 并丢弃（`client.py:193-200`）；
- 上行固定使用 `tenant_default_id`（`client.py:62`），多租户现场无法按 broker/topic 区分；
- 未知节点的心跳/状态直接 IGNORED（`handlers.py:217-219`、`:255-258`），而 edge 只在启动时注册一次——register 丢失后节点不会自愈。

### 4.14 Vision 对接

后端有两条“vision”链路，必须区分：

1. **上传视频 → vision-service 推理**：`services/vision_*.py`，走 HTTP + 共享卷 + 轮询对账。这是当前演示主链路，详见第 6 章。
2. **旧进程内检测**：`app/vision/`（Detector + RuleEngine + snapshot），主要用于 MQTT 事件/演示，`YoloDetector` 只是骨架。

两条链路共用 `vision_events` 表，所以读接口看起来统一，但写入路径完全不同。文档和排障时必须说明是哪一条。

### 4.15 OmniHarness 桥

`app/harness/` 是控制面客户端 + 审批 checkpoint + `harness_task` 节点执行器。租户隔离做法是：控制面 workspace 是全局键，本地先查“是否被其他租户占用”，再把租户前缀编码进 `workspace_id`（`services/harness_service.py:216-229`）。

已知一致性问题：创建是“先外部副作用、后本地落库”（`harness_service.py:229` → `:264-269`），本地插入失败会留下孤儿 run，没有补偿。`harness/workflow.py:87-119` 节点超时也只关闭 HTTP 客户端，不取消远端 run。

### 4.16 观测

结构：`tracer`（采样/emit）→ `collector`（有界队列/攒批/重试/降级）→ `writer`（单事务批量落库）→ `live/SSE`（Redis 实时层）。

```python
# backend/app/observability/writer.py:182-192
        if not records:
            return
        async with self._session_factory() as s:
            async with s.begin():
                for record in records:
                    await self._dispatch(s, record)
        if self._live is not None:
            try:
                await self._live.publish_many(records)
            except Exception:  # 实时层永不影响落库
                logger.debug("obs live publish failed", exc_info=True)
```

正确点：整批一个事务；实时层推在提交之后且失败被吞。风险点：`trace_events.sequence_number` 用 `SELECT max + 1`（`writer.py:387-403`），并发批次可能撞唯一索引；单 worker 顺序写通常不触发。

### 4.17 Celery / worker

- 结果不落库（`task_ignore_result=True`），运行状态以 `workflow_runs` 为准。
- 入队是旁路：broker 故障只返回 False，运行保持 pending，由 stale 扫描重投（`tasks/workflow_tasks.py:72-74`）。
- worker 没有请求租户，唯一允许的跨租户读是“按主键读 run”，随后立即切到 `run.tenant_id`，finally 恢复（`tasks/workflow_tasks.py:90-103`）。
- 跨线程 contextvars 用“快照普通值 + 协程内 set/reset”，不传 Context 对象（`worker.py:154-165`）。

### 4.18 后端审查发现

| 严重度 | 发现 | 位置 | 建议 |
|---|---|---|---|
| Critical | JWT/加密密钥默认值 | `core/config.py:42-45`、`core/crypto.py:26-30` | 启动时校验非默认值，缺失 fail-fast |
| 必须修 | 登出不撤销 refresh token | `api/v1/auth.py:40-49`、`services/auth_service.py:106-117` | refresh rotation 或登出同时 deny refresh jti |
| 必须修 | 登录无限流 | `core/rate_limit.py` 无调用方 | 登录/刷新接入限流与失败计数 |
| 必须修 | `tid` 未与 `user.tenant_id` 比对 | `api/deps.py:35-44` | 校验一致性，不一致 401 |
| 必须修 | 多租户 email 歧义 | `services/auth_service.py:53-55`、`models/user.py:10` | 登录带租户选择/域名，或全局唯一 email |
| Consider | DAG 多入边汇合语义不完整 | `workflow/engine.py:493-554`、`:662-669` | 明确“等待全部前驱”或禁止汇合 |
| Consider | trace_events 序号并发冲突 | `observability/writer.py:387-403` | 改为序列/雪花或按 trace 加锁 |
| Consider | Harness 外部副作用无补偿 | `services/harness_service.py:229`、`:264-269` | 本地失败时 cancel 远端；或先落 intent 再调用 |
| Consider | MQTT 固定默认租户 | `messaging/mqtt/client.py:62` | 按 broker/topic 映射租户 |
| Consider | 审批超时全表加载 | `services/run_service.py:535-541` | SQL 内按 `expires_at` 过滤 + 分页 |
| Consider | SSRF DNS rebinding TOCTOU | `adapters/policy.py:104`、`services/device_link_service.py:77-84` | 连接已解析 IP 或固定解析结果 |
| FYI | API 未 dispose engine | `db.py:12-27`、`main.py:141-160` | 关闭时 `get_engine().dispose()` |
| FYI | DB 异常统一成 401 | `api/deps.py:42-45` | 区分基础设施错误 503 与鉴权错误 401 |
| FYI | 路由偏厚 / 巨型模块 | `api/v1/vision.py`、`workflow/engine.py` 等 | 按节点执行器/租约/收口拆分 |

---

## 5. 前端（web/src）

### 5.1 目录树

```text
web/src/
├─ main.ts                       40   挂载、样式顺序、全局 401 出口
├─ App.vue                       10   el-config-provider + router-view
├─ api/                          10 文件 2,423 行
│  ├─ http.ts                   395  唯一 axios 实例、信封解包、ApiError、401 单飞刷新
│  ├─ tokens.ts                  69  localStorage 令牌读写
│  ├─ types.ts                   12  PageResult<T>
│  ├─ events.ts / platform.ts / runs.ts / workflows.ts
│  ├─ observability.ts          759   Trace/分析/Prompt/设置
│  ├─ vision.ts                 370   视觉任务/结果/模型
│  └─ harness.ts                149   Harness 运行/Trace/checkpoint/回放
├─ router/                      3 文件 487 行
│  ├─ index.ts                  462   31 条路由 + beforeEach/afterEach
│  ├─ access.ts                  12   canAccessRoles（唯一角色判定）
│  └─ redirect.ts                13   sanitizeRedirect（防开放重定向）
├─ stores/                      3 文件 1,046 行
│  ├─ auth.ts                   170   登录态/bootstrap/登出
│  ├─ observability.ts          586   按域拆状态 + 单调令牌
│  └─ vision.ts                 290   任务轮询/退避/artifact 缓存
├─ layouts/AppLayout.vue        460   侧边导航（从路由表推导）+ 顶栏
├─ views/                       15 文件 5,704 行
│  ├─ WorkflowEditor.vue       1,063  Vue Flow 画布 + 校验 + 发布 + 试跑
│  ├─ HarnessInspector.vue       972   运行/Trace/checkpoint/回滚/回放
│  ├─ RunDetail.vue              705   运行详情 + 审批 + 轮询
│  ├─ Devices/Events/Workflows/Runs/... 
│  ├─ observability/            10 文件 4,033 行（Overview/Traces/TraceDetail/Prompts/...）
│  └─ vision/                    6 文件 2,293 行（Detect/Records/TaskDetail/...）
├─ components/                  31 文件 7,725 行
│  ├─ common/                    7 文件（AsyncState/PageHeader/Panel/MarkdownBlock）
│  ├─ observability/            10 文件（SpanTimeline/TrendChart/PromptDiff/SpanInspector）
│  ├─ runs/                      6 文件（TraceDrawer/EvidenceDrawer/审批卡）
│  ├─ vision/                    3 文件（VisionPlayer/DetectionPanel/EventThumb）
│  └─ workflow/                  5 文件（editor-model.ts 740 行纯函数层）
├─ composables/useEventSnapshots.ts  132  鉴权 Blob → objectURL 池
├─ utils/                        6 文件 954 行（vision 几何/traceFilters/status/report）
└─ styles/                       tokens.css（47 个 --ep-*）+ main.css
```

测试：27 个 Vitest spec、217 个 it，扁平目录，无浏览器 e2e。

### 5.2 启动与挂载

```ts
// web/src/main.ts:24-38
window.addEventListener('auth:unauthorized', () => {
  const auth = useAuthStore(pinia)
  auth.reset()

  const current = router.currentRoute.value
  if (current.path === '/login') {
    return
  }

  const redirect = sanitizeRedirect(current.fullPath)
  void router.replace({
    name: 'login',
    query: redirect && redirect !== '/' ? { redirect } : {},
  })
})
```

HTTP 层不知道路由，鉴权失效通过 CustomEvent 解耦到入口；页面不需要各自处理 401 跳转，登录页也不会重复跳转。样式顺序（字体 → tokens → Element Plus → main.css）写在 `main.ts:5-11`，保证变量覆盖生效。

### 5.3 路由与鉴权

全部 31 条路由集中声明，页面依赖 `meta.roles` 与 `canAccessRoles`：

```ts
// web/src/router/index.ts:428-453
router.beforeEach(async (to) => {
  const auth = useAuthStore()

  // 首次导航时完成登录态恢复，之后调用会立即返回
  await auth.bootstrap()

  if (to.meta.public) {
    if (to.path === '/login' && auth.isAuthenticated) {
      return '/'
    }
    return true
  }

  if (!auth.isAuthenticated) {
    const redirect = sanitizeRedirect(to.fullPath)
    return {
      name: 'login',
      query: redirect && redirect !== '/' ? { redirect } : {},
    }
  }

  if (!canAccessRoles(to.meta.roles, auth.role)) {
    return { name: 'forbidden' }
  }

  return true
})
```

角色判定只有一条语义：**未声明 roles 即所有已登录角色可访问**。守卫、侧边导航、Tab 过滤共用 `canAccessRoles`（`router/access.ts:1-12`），不会出现两套规则。`sanitizeRedirect` 拒绝 `//evil.com`（`router/redirect.ts:5-13`），被三处复用。

页面内还有展示级收口（`canWrite`/`canPublish`/`isAdmin`），但它们只防误操作，不是安全边界；真正的权限必须在后端逐接口校验。

### 5.4 传输层：唯一 axios 实例

```ts
// web/src/api/http.ts:304-317
      // 关键节点 2：若刷新已由别的并发请求完成，直接用新令牌重放，
      // 不再触发第二次刷新。
      const currentToken = deps.getAccessToken()
      if (currentToken && currentToken !== bearerTokenOf(config)) {
        return http.request(withBearer(config, currentToken)) as unknown as AxiosResponse
      }

      const refreshToken = deps.getRefreshToken()
      if (!refreshToken) {
        deps.onUnauthorized()
        return Promise.reject(
          new ApiError(401, 401, '登录状态已失效，请重新登录', apiError.traceId),
        )
      }
```

配合 `refreshPromise` 单飞（`http.ts:245-258`）：并发 401 只刷新一次；刷新完成后，其他请求用“旧 Bearer != 当前令牌”判断，直接重放而不是排队再刷。Bearer 注入只有一处（`http.ts:272-278`），页面/api 模块从不直接接触令牌。

已知瑕疵：`ApiError.status` 在 HTTP < 400 时被写成业务码（`http.ts:199`），与注释“status 为 HTTP 状态码”不一致；下游有按 `status === 403/404` 分支的逻辑，未来若后端以 200 + 非 0 业务码返回，会误判。

### 5.5 状态管理

Pinia 只在跨组件/跨路由共享时使用：

- `auth`：令牌 + 用户 + `bootstrap` 单飞；失败即清令牌、置未登录。
- `observability`：按域拆状态，每域一个单调令牌，只允许最新请求写回。
- `vision`：任务轮询、2s 递归 `setTimeout`、失败 4→8→16→30s 退避、终态停表。

```ts
// web/src/stores/observability.ts:211-224
      const [detail, tree, spans, events] = await Promise.all([
        getTrace(traceId),
        getTraceTree(traceId),
        listTraceSpans(traceId),
        listTraceEvents(traceId),
      ])
      if (token !== traceDetailToken) {
        return
      }
      traceDetail.value = detail
      traceTree.value = tree
      traceSpans.value = spans
      traceEvents.value = events
```

三栏所需数据一次并发取齐，避免“树已到但时间线还是上一条 Trace”的中间态；只允许最新一次加载写回。

单页数据（工作流列表、设备、事件）留在页面 `ref`，不上全局，避免状态膨胀。

### 5.6 视图与组件

三个最重的页面：

1. **WorkflowEditor**（1,063 行）：Vue Flow 画布 + 节点检查器 + 校验面板 + 发布/试跑。`components/workflow/editor-model.ts` 是纯函数层（DSL ↔ Flow、稳定序列化、上游推导），已经示范了正确的拆分方式；页面本身仍混合取数、派生状态、领域规则、模板与 600+ 行 scoped CSS。
2. **HarnessInspector**（972 行）：运行/Trace/checkpoint diff/回滚/回放。Live 模式已从 UI 移除，只剩 `DETERMINISTIC_MOCK`，与后端 P4-R5 的 PARTIAL 一致。
3. **RunDetail**（705 行）：运行详情 + 审批 + 3s 轮询；`pollInFlight` 防重入、`stateVersion` 丢弃过期响应。

组件组织按业务域分目录，公共原语只有 7 个且不含业务语义。可视化（SpanTimeline/TrendChart/BarList/PromptDiff）全部自绘，不引图表/diff 库，换取“null 显示未上报”的可控性与零额外包体。

```ts
// web/src/composables/useEventSnapshots.ts:75-86
      const gen = generation
      getEventSnapshot(id)
        .then((blob) => {
          // 先创建再校验代际：过期成果必须立即回收，不能留下悬空 URL。
          const objectUrl = URL.createObjectURL(blob)
          if (gen !== generation) {
            URL.revokeObjectURL(objectUrl)
            return
          }
          urls.set(id, objectUrl)
          states.set(id, 'ready')
        })
```

快照必须带 JWT，所以不能直接用 `<img src>`；这里用鉴权 Blob → objectURL，并做代际回收，组件卸载后到达的结果立即 revoke。

唯一 `v-html` 出口是 `MarkdownBlock.vue:15-26`，模型输出先 `marked.parse` 再 `DOMPurify.sanitize`，XSS 面收敛。

### 5.7 数据真实性与 URL 状态

- UI 层没有 mock 数据源；`ModulePending.vue:26` 明确“不展示模拟统计、模拟列表或占位图表”。
- `null` 有独立语义，统一渲染“未上报”，绝不等于 0（`utils/status.ts`、`Overview.vue:53-60`）。
- Trace 筛选以 URL 为单一事实源（`utils/traceFilters.ts:1-7`），组件只改 URL，watcher 统一发请求；`?span=` 也写回 URL，刷新/分享可还原。
- 全项目没有 SSE/WebSocket；实时性由三处轮询承担（RunDetail 3s、vision 2s、observability 手动刷新）。

### 5.8 前端审查发现

| 严重度 | 发现 | 位置 | 建议 |
|---|---|---|---|
| 必须修 | 31 条路由全静态导入，单 chunk 1.68MB JS + 443KB CSS | `router/index.ts:6-37`；`web/dist/assets/index-CKc8YtQn.js` | 路由级 `() => import()`，Vue Flow 独立 chunk |
| 必须修 | 25k 行无 ESLint/Prettier/提交钩子 | `web/package.json:6-11` | 引入 lint/format 并进 CI |
| Consider | `errorToMessage` 在 21 个文件逐字复制 | 全仓 21 处 | 下沉 `utils/error.ts`，统一带 trace_id |
| Consider | `ApiError.status` 语义混用 | `api/http.ts:199` | 拆 `httpStatus` 与业务 `code` |
| Consider | 轮询不处理后台标签页 | `stores/vision.ts:231`、`views/RunDetail.vue:136` | `visibilitychange` 暂停/恢复 |
| Consider | 快照 objectURL 池只增不减 | `composables/useEventSnapshots.ts:35,84` | LRU 上限或翻页淘汰 |
| Consider | 子导航 Tab 与路由表重复维护 | `observability/ObservabilityLayout.vue:18-26`、`vision/VisionLayout.vue:13-18` | 从 `router.options.routes` 推导 |
| Consider | 巨型单文件 | 上述 6 个 700–1,060 行文件 | 按纯函数层/展示层拆分 |
| Consider | 路由守卫零直接测试 | `web/tests/` 27 spec | 补 `beforeEach` 的 bootstrap/401/403/redirect 用例 |
| Consider | 令牌存 localStorage，index.html 无 CSP | `api/tokens.ts:6-7`、`web/index.html` | 补 CSP/Referrer-Policy；评估 refresh 走 HttpOnly Cookie |
| FYI | `silent` 选项死 API；`meta.description` 过期；两套 `/settings` | `api/http.ts:82-105`、`router/index.ts:382-393` | 清理 |

---

## 6. vision-service

### 6.1 目录树

```text
vision-service/app/
├─ main.py          200   FastAPI 装配、/health、/v1/jobs、错误码→HTTP
├─ config.py        126   Settings、上限、媒体白名单根
├─ auth.py           29   X-Vision-Token（可选，常数时间比较）
├─ schemas.py        57   JobCreate/JobParams/ProbeIn/JobStateOut
├─ model.py         173   ModelRegistry、YOLO 懒加载、预测适配
├─ inference.py     373   视频校验、抽帧、推理、证据、artifact
├─ jobs.py          293   线程池队列、state.json 原子写、取消、恢复
├─ standardize.py   118   vision-result/v1 契约、bbox 归一、canonical hash
└─ evidence.py      108   person 证据截图
```

### 6.2 主链路

```text
web 上传 → backend /vision/tasks
  → VisionTaskService.create_upload（落盘/探针/指纹/原子移动/SAVEPOINT 插入）
  → VisionClient.create_job → POST /v1/jobs
  → JobManager.submit（去重/限流/state.json）
  → 线程池 _run → YoloEngine.run（抽帧/推理/证据）
  → result.json 原子落盘 + 文件 SHA + canonical SHA
  → 任务置 completed
backend VisionSyncPoller（2s）
  → get_job → completed → VisionResultService.ingest（三重校验）
  → 结果行 → 事件行 → completed → 触发工作流
web 轮询任务详情 → 终态后拉 results → 播放器叠加框
```

### 6.3 关键代码

```python
# vision-service/app/jobs.py:103-115
        with self._lock:
            existing = self._states.get(spec.task_uid)
            if existing is not None and existing.get("status") in {
                "pending",
                "running",
                "completed",
            }:
                return dict(existing)
            self._cancel.discard(spec.task_uid)

            pending = sum(1 for s in self._states.values() if s.get("status") == "pending")
            if pending >= max(1, self.settings.max_pending):
                raise InferenceError("queue_full", f"排队任务已达上限 {self.settings.max_pending}")
```

同一 `task_uid` 的 pending/running/completed 直接返回既有状态，避免重复推理；失败/取消允许重新提交为新的 attempt；`max_pending` 防无限排队。

```python
# vision-service/app/jobs.py:269-279
        result_path = self._result_path(task_uid)
        # Result first: the task may only become completed after the artifact is durable.
        self._write_json_atomic(result_path, artifact)
        file_sha = sha256_file(result_path)
        canonical = artifact_digest(artifact)
        summary = artifact.get("summary") or {}
        video = artifact.get("video") or {}
        model = artifact.get("model") or {}
        self._update(
            task_uid,
            status="completed",
```

后端因此不会看到“completed 但结果不存在”的中间态。配合后端 `_read_verified` 的字节 SHA + canonical SHA + schema 三重校验，形成证据链。

### 6.4 审查发现

| 严重度 | 发现 | 位置 | 建议 |
|---|---|---|---|
| 高 | 默认无 token、默认允许任意绝对路径 | `config.py:71,84`、`auth.py:25-26`、`main.py:51-54` | 生产强制 token + 必填媒体白名单 |
| 中 | 模型设备降级未传给 engine | `model.py:105-107`、`inference.py:258` | 设备解析集中在 registry，predict 不接收外部 device |
| 中 | `_states` 无上限；重启把活动任务全判失败 | `jobs.py:34,81-97` | TTL/LRU + 可恢复任务重派发 |
| 中 | 每个进度百分比 fsync | `jobs.py:217-228,52-59` | 进度节流，终态再强制 fsync |
| 中 | 取消是协作式，远端可能继续跑 | `api/v1/vision.py:556-570`、`inference.py:217-222` | 标记“取消中”并继续对账/强制回收 |
| 低 | 几乎无结构化日志 | 全目录仅 `evidence.py:104-107` | 记录 task_uid/状态迁移/耗时/错误码 |
| 低 | 探测与执行重复视频元数据逻辑 | `inference.py:82-108`、`:190-207` | 抽 `read_video_meta` |
| FYI | `host/port` 配置未被使用 | `config.py:61-62` | 删除或真正接线 |

---

## 7. edge-agent

### 7.1 目录树

```text
edge-agent/edge_agent/
├─ main.py           128   CLI、信号、单节点/模拟运行
├─ config.py         106   AgentConfig、env/CLI 覆盖、node_key 校验
├─ topics.py          59   MQTT 主题构造与校验
├─ registry.py        43   注册载荷
├─ heartbeat.py      108   5s 心跳、psutil 指标
├─ mqtt_client.py    227   paho 封装、LWT、重连、outbox 排空
├─ outbox.py         193   SQLite WAL 待发队列
├─ simulator.py      142   多节点模拟
├─ devices/            4   占位（无真实探测）
└─ pipeline/           4   占位（无真实流水线）
```

### 7.2 主链路

```text
启动 → connect → register(QoS1) → 5s 心跳(QoS0)
本地事件 → publish
  ├─ 在线：paho 入队
  └─ 离线/异常：outbox.enqueue（SQLite WAL）
重连 → _on_connect → retained online → 订阅 cmd → flush outbox（按 seq）
控制面 → paho 回调 → 有界 asyncio 队列 → worker dispatch
       → register/heartbeat/status/event/task_ack handlers
       → dedupe（Redis SETNX，失败降级内存）→ 入库
```

### 7.3 关键代码

```python
# edge-agent/edge_agent/outbox.py:90-96
    def _prepare(self, payload: dict | str) -> tuple[str, dict]:
        """返回 (入库文本, 待发 dict)；dict 载荷补全 msg_id/sent_at。"""
        if isinstance(payload, dict):
            enriched = dict(payload)
            enriched.setdefault("msg_id", uuid.uuid4().hex)
            enriched.setdefault("sent_at", to_utc_iso(self._now()))
            return dumps_payload(enriched), enriched
```

`msg_id` 在入库时就固化到 JSON 文本里；重连补发或崩溃后重读，msg_id 不变，服务端按 `(node_key, msg_id)` 去重，支撑“至少一次 + 幂等消费”。

```python
# edge-agent/edge_agent/outbox.py:178-189
        sent = 0
        for message in self.pending(limit):
            try:
                publish(message)
            except Exception as exc:  # noqa: BLE001 - 任何发布异常都要保留消息
                error = str(exc) or exc.__class__.__name__
                self.fail(message.seq, error)
                return FlushResult(sent=sent, remaining=self.count(), error=error)
            self.ack(message.seq)
            sent += 1
        return FlushResult(sent=sent, remaining=self.count(), error=None)
```

这里就是问题 5 的根：`publish` 返回只代表交给了 paho 内存队列（`mqtt_client.py:198-212` 只检查 `rc`），随后立即删行；没有 `wait_for_publish`/PUBACK。进程若在 paho 真正发出前崩溃，消息两端都没有。

### 7.4 审查发现

| 严重度 | 发现 | 位置 | 建议 |
|---|---|---|---|
| 高 | ack 早于 PUBACK，崩溃丢消息窗口 | `outbox.py:178-189`、`mqtt_client.py:198-212` | QoS1 等 PUBACK 再删；或“已发送待确认”状态 |
| 高 | 无 TLS/用户名密码 | `config.py:30-43`、`mqtt_client.py:56-64` | CA/客户端证书；默认拒绝无 TLS 远程 |
| 高 | 冷启动 broker 不可达直接退出 | `main.py:62-64`、`mqtt_client.py:75-82` | `connect_async + loop_start` 或外层重试，失败也写 outbox |
| 高 | 下行命令处理器未注册 | `mqtt_client.py:168-170`；`main.py:57-84` 无 `on_command` | 注册 probe/start/stop/sync handler |
| 中 | 真实设备事件仍是占位 | `devices/__init__.py:4`、`pipeline/__init__.py:4` | 明确产品完成度，不要按“已接入”宣传 |
| 中 | 心跳首次 CPU 0.0、磁盘用 cwd、task_count 恒 0 | `heartbeat.py:49,51,64` | 首次采样丢弃/None；路径配置化 |
| 低 | topic 校验与后端各一份 | `edge_agent/topics.py`、`backend/app/messaging/mqtt/topics.py` | 共享协议常量，防漂移 |

---

## 8. OmniHarness

OmniHarness 是仓库里最“重”的子系统：它不服务 EdgePilot 的主业务，而是一套独立的 Agent 运行时 + 工作区沙箱 + 端云同步 + 录制回放。生产 Python 代码约 18k 行，Go daemon 约 4.3k 行。

### 8.1 目录树

```text
OmniHarness/
├─ runtime/                    8 文件 6,535 行
│  ├─ engine.py               4,176  五步事件溯源执行循环（HarnessRuntime）
│  ├─ governance.py             824  BudgetGuard + ContextCompactor
│  ├─ state_store.py            445  StateStore 协议 + SQLite(WAL)
│  ├─ barge_in.py               399  文本/语音打断路由
│  ├─ idempotency.py            385  非幂等工具 at-most-once
│  ├─ interrupt_api.py          132  独立 interrupt FastAPI（与主控制面重复）
│  └─ models.py                 124  RunState / LLMResponse / HarnessError
├─ workspace/                 13 文件 6,233 行
│  ├─ sync_server.py          2,135  同步网关 + WebSocket + /internal 冲突 API
│  ├─ engine.py               1,178  workspace-engine HTTP 面
│  ├─ sandbox.py                941  Docker 硬化、exec、pgid、回收
│  ├─ swarm_merge.py            443  worktree + merge gate
│  ├─ snapshot.py               432  影子 git 仓库 + checkpoint 账本
│  ├─ sync_store.py             354  revision/applied/conflict/file 索引
│  └─ paths.py / engine_client.py / ledger.py / retry.py
├─ harness_control/            7 文件 2,198 行
│  ├─ service.py                717  run 生命周期编排
│  ├─ production.py             442  生产装配（env → singleton）
│  ├─ workspace_http.py         354  runtime 的 workspace/sandbox 端口
│  ├─ app.py                    329  FastAPI 控制面
│  ├─ tools.py                  226  harness.* 5 个工具
│  └─ models.py                 113  请求/响应模型
├─ cmd/edge-daemon/           14 个 .go 文件 8,746 行（生产 6 / 测试 8）
│  ├─ main.go                   322  装配、config 校验、优雅退出
│  ├─ syncloop/loop.go        1,890  事件→WAL→上行/下行、ACK 重发、冲突
│  ├─ watcher/watcher.go        706  fsnotify + debounce + ignore + overflow
│  ├─ store/store.go            563  bbolt：events/files/acks/meta/conflicts/blocked
│  ├─ reconciler/reconciler.go  395  三方矩阵 + conflict 落地
│  └─ transport/transport.go    391  WS 编解码 + 重连 + 有界队列
├─ eval/                       5 文件 2,991 行
│  ├─ replayer.py             1,475  DETERMINISTIC_MOCK / SANDBOX_LIVE
│  ├─ recorder.py             1,135  异步 TraceRecorder（脱敏/背压）
│  ├─ regression.py             289  baseline vs candidate
│  └─ models.py                  71  严格 SpanRecord
├─ proto/sync_protocol.json      61  JSON Schema 2020-12 同步信封
└─ tests/                      ~26,800 行（runtime/workspace/sync/control/eval/chaos）
```

### 8.2 runtime：五步状态机 + 事件溯源

状态机是显式白名单，不是任意跳转：

```python
# OmniHarness/runtime/engine.py:89-103
_LEGAL_TRANSITIONS: dict[RunState, frozenset[RunState]] = {
    RunState.INIT: frozenset({RunState.PLANNING, RunState.FAILED}),
    RunState.PLANNING: frozenset(
        {
            RunState.EXECUTING_TOOL,
            RunState.WAITING_APPROVAL,
            RunState.COMPLETED,
            RunState.FAILED,
        }
    ),
    RunState.EXECUTING_TOOL: frozenset(
        {RunState.OBSERVING, RunState.INTERRUPTED, RunState.FAILED}
    ),
    RunState.OBSERVING: frozenset(
```

每个 LLM/工具边界都“先 append 事件，再过渡状态，再写快照”，且在同一把 run 锁内：

```python
# OmniHarness/runtime/engine.py:2128-2142
        allowed = _LEGAL_TRANSITIONS.get(previous, frozenset())
        if target not in allowed:
            raise HarnessError(
                "illegal_state_transition",
                f"illegal transition {previous.value} -> {target.value}",
                detail={"from": previous.value, "to": target.value},
            )
        run["status"] = target
        self._statuses[run_id] = target
        await self._append_locked(
            run_id,
            "STATE_CHANGED",
            {"from": previous.value, "to": target.value},
        )
        await self._save_snapshot(run_id)
```

崩溃恢复的关键不变量在工具请求处：

```python
# OmniHarness/runtime/engine.py:1817-1831
                # The request is now durable but its result is not.  Track it
                # before the EXECUTING_TOOL snapshot: a crash that restores
                # that snapshot with an empty tail must still know the tool is
                # ambiguous (D5).
                run.setdefault("unresolved_tool_ids", set()).add(call["id"])
                self._raise_if_stopped(run_id)
                resolution = await self._consume_pending_interrupt(
                    run_id, run, step_index
                )
                if resolution is not None:
                    suspend, restart = resolution
                    if suspend:
                        return self._result(
                            run_id, trace_id, run["status"], started
                        )
```

TOOL_REQUEST 已持久化但结果未知时，先记“悬空 id”。恢复时绝不自动重发非幂等副作用，而是停泊 `WAITING_APPROVAL`，等人工 `skip/retry`。这是 P3-R1 的核心，也是它只能标 PARTIAL 的原因：控制面 HTTP 只转发 `human_input`，`approval` 参数没接线。

预算门禁在外部调用之前完成，且把“已消费 + 未释放预留 + 本次预留”一起判断（`governance.py:207-220`）；超限转成停泊而不是 FAILED。非幂等工具 at-most-once：成功结果永不重放，失败仅显式 force 才重试一次（`idempotency.py:232-245`）。

### 8.3 workspace：沙箱、快照、swarm

沙箱是最小权限执行面：

```python
# OmniHarness/workspace/sandbox.py:201-207
            "pids_limit": limits.pids_limit,
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
            "read_only": True,
            "tmpfs": {"/tmp": _TMPFS_OPTS},
```

再叠加 `network_disabled`、mem/cpu/nofile/disk 限额。`allowlist_proxy` 明确返回 typed `not_implemented`（`sandbox.py:218-222`）。

快照用私有影子 git 仓库（`--git-dir=<meta>/<ws> --work-tree=<ws>`），git 子进程禁读宿主/全局配置、禁交互、禁可选锁：

```python
# OmniHarness/workspace/snapshot.py:63-75
    def _git_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env.update(
            {
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_SYSTEM": os.devnull,
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_OPTIONAL_LOCKS": "0",
            }
        )
        return env
```

swarm 的合并闸门是“先合后验、验不过原子回退”：

```python
# OmniHarness/workspace/swarm_merge.py:406-417
                if verification.exit_code != 0:
                    self._git("reset", "--hard", pre)
                    return self._remember(
                        self._verification_failed(
                            agent_id,
                            branch,
                            pre,
                            verification,
                            message=f"verification command exited {verification.exit_code}",
                        ),
                        head_hash,
                    )
```

每个 agent 独立 `agent/<id>` 分支 + `.harness_worktrees/<ws>/agent-<id>` worktree；merge 用 `--no-ff`，冲突 `merge --abort` + `reset --hard pre`，验证失败同样回滚。目标分支绝不保留未通过沙箱验证的 HEAD。

### 8.4 harness_control：控制面

```python
# OmniHarness/harness_control/app.py:99-112
    async def require_auth(
        authorization: Annotated[
            str | None, Header(alias="Authorization")
        ] = None,
    ) -> None:
        scheme, _, value = (authorization or "").partition(" ")
        try:
            matched = bool(value) and hmac.compare_digest(
                value.encode("utf-8"), expected_token.encode("utf-8")
            )
        except (UnicodeEncodeError, TypeError):
            matched = False
        if scheme.lower() != "bearer" or not matched:
            raise AuthError("invalid or missing bearer token")
```

token 未配置（空串）时任何请求都失败；常数时间比较；编码异常也归为拒绝。创建 run 是“后台任务 + 202 立即返回”，句柄存在进程内字典：

```python
# OmniHarness/harness_control/service.py:111-119
        task = asyncio.create_task(
            self._execute(handle, request, config),
            name=f"harness-run-{run_id}",
        )
        handle.task = task
        task.add_done_callback(
            lambda finished: self._on_task_done(handle, finished)
        )
        return await self._view(handle)
```

**这里有一个运维级缺口**：`_handles` 只在内存（`service.py:80`），`list()` 只遍历内存（`:137-142`），重启后所有 run 从 API 消失；而 `SQLiteStateStore.list_runs` 明明存在（`runtime/state_store.py:424`），service 没有接。run 可能仍在跑，但 GET/resume/cancel 全部 404。

### 8.5 Go edge-daemon：先 WAL 再发网

```go
// OmniHarness/cmd/edge-daemon/syncloop/loop.go:214-228
	eventID, err := newUUID()
	if err != nil {
		l.cfg.Logger.Printf("syncloop: generate event id: %v", err)
		return
	}
	if err := l.cfg.Store.Append(store.Event{
		EventID: eventID,
		Path:    e.Path,
		Op:      e.Op,
		SHA256:  sha,
	}); err != nil {
		l.cfg.Logger.Printf("syncloop: append event for %s: %v", e.Path, err)
		return
	}
	l.sendPath(l.loopContext(), e.Path, eventID, sha, false)
```

append 失败就不发送，保证任何已上报变更都能在断网/崩溃后从 bbolt 重放。`MarkAck` 单事务删 pending + 更新 `files.last_synced_sha256`，且重复 ACK 是 no-op（`store.go:263-276`）。

同步正确性的两条硬约束写进了代码：

- `sendPath` 的 base 只取云端已确认的 `LastSyncedSHA256`（`loop.go:730-733`），绝不用未确认前驱；
- blocked 集合读失败直接拒绝发送（`loop.go:703-716`），不 fail-open。

已知边界：Go 侧只发 full/chunks，不生成/应用 unified diff（P2-R3）；`acks` 桶永久保留、无 prune（R9）；`reconciler.Plan` 与 Python `_plan_sync` 是同一张三方矩阵的两份实现，只能靠测试对齐（R8）。

### 8.6 eval 与协议

- `DETERMINISTIC_MOCK` 用只读 workspace 适配器，rollback 只允许 replay 初始化一次，之后一律拒绝（`replayer.py:690-704`），保证回放不改真实工作区。
- `SANDBOX_LIVE` 仍能用 detached worktree 真实重跑，但控制面直接 `not_implemented`，前端已移除（P4-R5）。
- `proto/sync_protocol.json` 把“按操作类型必填哪些字段”写进 JSON Schema，端/云两侧共用同一份契约，残缺帧在进 engine 前被拒。

### 8.7 OmniHarness 审查发现

| 严重度 | 发现 | 位置 | 建议 |
|---|---|---|---|
| 高 | 控制面重启后 run 全部消失 | `harness_control/service.py:80,137-142`；`state_store.py:424` 未用 | 启动时 `list_runs` 重建句柄/投影，或 GET 回落到 state store |
| 中高 | 事件投影与快照两个状态真相 | `runtime/engine.py:2232-2246`、`:302-309`、`:2520-2524` | PLANNING 走合法边；或统一以事件为准 |
| 中高 | merge 独占租约与同步冲突 | `workspace/engine.py:1119-1125`、`swarm_merge.py:247-261` | 长验证移出租约，或同步请求排队/重试 |
| 中 | JSON 账本无界增长 + 全量重写 | `workspace/ledger.py:61-65`、`engine.py:982-1060` | 按 workspace 分片/定期压缩 |
| 中 | `asyncio.run` 出现在同步函数 | `workspace/engine.py:844,872`、`swarm_merge.py:389` | 改为 async 或独立线程 loop |
| 中 | git 子进程无超时 | `snapshot.py:97-119` | 加 timeout 并按 workspace 告警 |
| 中 | 两套 interrupt API/错误字段 | `runtime/interrupt_api.py:63-129`、`harness_control/app.py:300-324` | 合并为一个入口 |
| 中 | bbolt ACK 桶永久保留 | `cmd/edge-daemon/store/store.go:291-297` | 保留期/压缩策略 |
| 中低 | `/files/batch` 非原子 | `workspace/engine.py:1035-1051` | 失败回滚或限制单 op |
| 中低 | 事件 seq 跨进程不安全 | `runtime/state_store.py:164-168` | `INSERT ... SELECT` 或 IMMEDIATE |
| 低 | `view()` 对未加载 run 全量重放 | `runtime/engine.py:341-347` | 内存缓存 + 定期落投影 |
| 低 | 每个 run 一个 runtime/沙箱，句柄无 TTL | `harness_control/service.py:80,110` | TTL/容量上限 |
| 低 | `write_file` 内容进 argv | `harness_control/tools.py:160-175` | 走 files/batch 或 stdin |

### 8.8 已知 PARTIAL（源码与文档一致）

| 能力 | 缺口 |
|---|---|
| P1-R2 网络隔离 | 只有 `network=none`；`allowlist_proxy` typed `not_implemented` |
| P2-R3 增量 diff | 云端可用 unified_diff；Go daemon 只发/收 full/chunks |
| P3-R1 崩溃恢复 | 停泊 WAITING_APPROVAL；`skip/retry` 仅进程内，HTTP 未接线 |
| P3-R5 打断 | 单测覆盖 task.cancel + 1s + kill pgid；真实 Docker 进程组未进门禁 |
| P3-R10 上下文压缩 | 摘要器用量不计费/不进 trace |
| P3-R11 协议抽象 | 鸭子类型，无独立 Protocol/MCP 适配器 |
| P4-R5 SANDBOX_LIVE | 控制面拒绝，前端已隐藏 |
| P5-R1 harness 工具注册 | 无生产调用者，默认 registry 不含 `harness.*` |
| P5-R2 Inspector | 只读 Trace/Diff 保留；列表 `workspace_commit` 恒 null |

---

## 9. 横向问题

### 9.1 安全

| 层 | 现状 | 缺口 |
|---|---|---|
| 认证 | JWT HS256，access 15min / refresh 7d，Argon2 口令 | 默认密钥；登出不撤销 refresh；登录无限流；`tid` 未与用户租户比对 |
| 授权 | 路由 `require_role` + 审批 `approvers` + 工具三层 | API 层角色校验完整，但前端展示级权限不是边界；多租户 email 歧义 |
| 租户 | ContextVar + Repository 强制过滤 + 跨租户 404 | MQTT 固定默认租户；控制面 workspace 先查后写存在竞态窗口 |
| 密钥 | Fernet 字段加密 | 默认由 `jwt_secret` 派生，等同单点泄露 |
| 出站 | SSRF 白名单 fail-closed | DNS rebinding TOCTOU；ffmpeg URI 未走策略 |
| 容器 | sandbox cap_drop/no-new-privileges/只读根 | 主 Compose 服务全部 root、端口 0.0.0.0、弱口令/匿名 MQTT |
| 前端 | DOMPurify 唯一 `v-html`，redirect 消毒 | localStorage 令牌 + 无 CSP |

### 9.2 数据一致性与交付语义

1. **工作流**：数据库是唯一事实源；节点租约 + attempt + stale 重投；审批落库后释放 worker。语义完整。
2. **MQTT 上行**：edge “至少一次”与 backend “队列满即丢”冲突，两端都认为自己成功。这是端到端最危险的语义缺口。
3. **Vision**：结果先落盘、三重校验、结果→事件→completed 顺序正确；取消是协作式，远端可能继续跑。
4. **Harness**：外部副作用先于本地落库，无补偿；同步 `/files/batch` 非原子。
5. **观测**：批量单事务 + 降级；`trace_events` 序号 `MAX+1` 在并发下可能撞唯一索引。

### 9.3 可观测性

- 后端：structlog JSON、请求 ID、Prometheus HTTP 指标、Trace/Span 全链路、SSE 实时。
- 缺口：`/metrics` 无鉴权且只有 api 一个抓取目标；worker/scheduler/MQTT/Vision 没有指标；观测自身丢弃有计数但没有告警面。
- OmniHarness：错误码稳定、trace 可回放；但 trace 队列满会静默丢 span（有 warning，无指标）。

### 9.4 错误处理约定

- backend：`AppError` + 统一信封 `{code,message,data,trace_id}`；`AppError` 之外的异常落到 500。
- harness_control：`{code,message,detail,trace_id}`；`not_implemented` 默认映射 409（`app.py:37-52,78-79`），语义上 501/422 更准确。
- edge-daemon：错误码 + 结构化日志；工作流/同步两侧有状态码映射。
- 前端：`ApiError` 归一化 + 21 处复制的 `errorToMessage`。

### 9.5 测试体系

| 层 | 规模 | 特点 | 缺口 |
|---|---|---|---|
| backend unit | 44 文件 355 用例 | 纯逻辑，不碰真实依赖 | — |
| backend integration | 54 文件 421 用例 | ASGI + 真实测试库；事务回滚隔离 | Redis 不做命名空间/flush |
| backend e2e | 1 文件 1 用例 | 6 Agent 同 trace | 覆盖面窄 |
| web | 27 spec 217 it | 组件/store/api | 路由守卫零覆盖；无浏览器 e2e |
| vision | 7 文件 48 用例 | 推理/任务/标准化 | 真实 YOLO 需环境变量门控 |
| edge | 1 文件 8 用例 | 假 paho + 临时 SQLite | 无 broker 集成 |
| OmniHarness | 36 文件 600 用例 | runtime/workspace/sync/control/eval/chaos | chaos 四场景需 Docker，默认 pytest 排除 |

工程缺口：CI 只跑 backend；`backend/tests/integration/test_events_api.py:15` 顶层 `from PIL import Image` 而 requirements 未声明 Pillow，按 `main @ c3f7504` 基线 CI 会在收集阶段失败；`make verify` 不启动 api/worker/scheduler，也不跑 web/vision/edge/OmniHarness。（2026-12-08 补写：Pillow 已在 PR-1 分支补入 requirements 并通过 `--collect-only`；CI 覆盖面未扩。）

### 9.6 部署与运维

1. **迁移手工**：`make migrate` 只迁宿主开发库；容器启动不跑迁移，升级先起应用会 500。
2. **健康检查只探活**：`/health` 不查 PG/Redis/Rabbit/MQTT；worker/scheduler/Mosquitto 无健康检查。
3. **单机假设**：固定端口、固定镜像 tag、beat 状态在 `/tmp`、API 进程内启动 MQTT/Vision 轮询（多副本会重复）。
4. **密钥注入不一致**：Makefile 用 `.env.example`；compose 只插值两个变量；`JWT_SECRET` 等硬编码在 environment 块。（2026-12-08 补写：PR-1 已把 `JWT_SECRET`/`SECRET_ENCRYPTION_KEY` 改为 `${VAR:?}` 并合并到 `main`；其余变量仍硬编码。）
5. **离线包不完整**：不含 vision 镜像/权重；vision 构建仍需联网拉 torch；基础镜像浮动 tag。
6. **数据保留/备份手工**：`scripts/retention.py` 需手工执行；`SECRET_ENCRYPTION_KEY` 丢失会导致 `api_key_enc` 不可解。

---

## 10. 总风险登记表

按“上线阻断 → 高 → 中 → 低”排序；同一问题只出现一次，跨模块影响在“影响”列说明。

| # | 级别 | 问题 | 位置 | 影响 | 建议动作 |
|---|---|---|---|---|---|
| 1 | 阻断 | JWT/加密密钥默认值 | `backend/app/core/config.py:42-45`、`core/crypto.py:26-30`、`docker-compose.yml:67-81` | 伪造 token、解密 API Key | 启动校验非默认值，缺失 fail-fast；compose 必填 |
| 2 | 阻断 | 基础设施端口 0.0.0.0 + 弱口令/匿名 | `docker-compose.yml:7-50`、`mosquitto.conf:2` | 同网段直连数据面 | 仅绑回环/内网，强口令，MQTT 认证/TLS |
| 3 | 高 | 登出不撤销 refresh token | `api/v1/auth.py:40-49`、`services/auth_service.py:106-117` | 盗用 refresh 7 天有效 | refresh rotation / 登出同时 deny |
| 4 | 高 | 登录无限流 | `core/rate_limit.py` 无调用方 | 在线撞库 | 登录/刷新接入限流 |
| 5 | 高 | access token `tid` 未校验用户租户 | `api/deps.py:35-44` | 租户越权纵深缺失 | 校验 `user.tenant_id == tid` |
| 6 | 高 | edge outbox ack 早于 PUBACK | `edge_agent/outbox.py:178-189` | 崩溃窗口丢消息 | 等 PUBACK 或“待确认”状态 |
| 7 | 高 | backend MQTT 队列满即丢 | `messaging/mqtt/client.py:193-200` | 端到端事件丢失 | 持久化 ingress / 应用层 ack |
| 8 | 高 | 健康检查只探活；迁移手工 | `app/main.py:168-170`、`Makefile:18-19` | 故障不可见；升级 500 | readiness + migrate job |
| 9 | 高 | edge 无 TLS/凭据、冷启动即退出 | `edge_agent/config.py:30-43`、`main.py:62-64` | 明文传输；现场掉线不自愈 | TLS/凭据；connect_async 重试 |
| 10 | 高 | OmniHarness 控制面重启丢 run | `harness_control/service.py:80,137-142` | 运行中 run 无法管理 | 启动 rehydrate/list_runs 回落 |
| 11 | 中高 | 多租户 email 登录歧义 | `services/auth_service.py:53-55`、`models/user.py:10` | 登录到错误租户 | 租户选择/域名；全局唯一 email |
| 12 | 中高 | DAG 多入边汇合不等待全部前驱 | `workflow/engine.py:493-554,662-669` | 分支输出丢失/提前执行 | 明确语义或禁止汇合 |
| 13 | 中高 | 事件投影 vs 快照双真相 | `runtime/engine.py:2232-2246,302-309` | 状态/恢复语义分叉 | 统一事件为准 |
| 14 | 中高 | merge 长时间独占 workspace 租约 | `workspace/engine.py:1119-1125` | 同步 409，500ms 预算失守 | 验证移出租约/排队 |
| 15 | 中 | 前端单 chunk 1.68MB、无懒加载 | `web/src/router/index.ts:6-37` | 首屏慢 | 路由级动态 import |
| 16 | 中 | 前端无 lint/format | `web/package.json:6-11` | 质量漂移 | ESLint/Prettier + CI |
| 17 | 中 | 观测序号并发冲突 | `observability/writer.py:387-403` | 整批重试/丢弃 | 序列/雪花/按 trace 加锁 |
| 18 | 中 | Harness 外部副作用无补偿 | `services/harness_service.py:229,264-269` | 孤儿 run | intent + 补偿 |
| 19 | 中 | SSRF DNS rebinding / ffmpeg URI | `adapters/policy.py:104`、`vision/snapshot.py:78-87` | 绕过白名单/本地文件读取 | 连接已解析 IP；ffmpeg 走策略 |
| 20 | 中 | `/files/batch` 非原子 | `workspace/engine.py:1035-1051` | 部分写入 | 回滚或限制单 op |
| 21 | 中 | vision-service 默认无 token/无白名单 | `vision-service/app/config.py:71,84` | 任意路径推理 | 生产强制配置 |
| 22 | 中 | vision `_states` 无上限 / 重启全失败 | `vision-service/app/jobs.py:34,81-97` | 内存增长/任务丢失 | TTL + 可恢复重派 |
| 23 | 中 | CI 只跑 backend 且 Pillow 缺失 | `.github/workflows/ci.yml`、`tests/integration/test_events_api.py:15` | 门禁失效 | 补依赖、拆 job、对齐 verify |
| 24 | 中 | Redis 测试无隔离 | `backend/tests/conftest.py:142-148` | 键污染 | 测试 DB/前缀 + flush |
| 25 | 低 | redis denylist fail-open | `core/token_denylist.py:50-53` | Redis 故障期旧 token 可用 | 高风险部署改 fail-closed |
| 26 | 低 | 审计默认 commit | `services/audit_service.py:29,62-63` | 意外提交业务事务 | 默认 `commit=False` |
| 27 | 低 | 巨型模块/路由偏厚 | `workflow/engine.py` 等、`api/v1/vision.py` | 维护成本 | 按职责拆分 |
| 28 | 低 | 死资产/死配置 | `docker/worker.Dockerfile`、`vision config.host/port`、`http.silent` | 误导维护 | 删除或接线 |

### 10.1 修复执行对账（2026-12-08 补写）

本节记录基于 `main @ c3f7504` 的三个独立分支。**三条分支已合并到 `main`**（PR-1 `fdd913a`、PR-2 `7c02ba2`、PR-3 `2c622a7`）并已推送到 `origin`（`main = ae4cc9a`）；下文保留分支视角，便于对照每条修复的来源与验证范围。

| 分支 | 提交 | 改动 | 验证 |
|---|---|---|---|
| `fix/mvp-backend-security-parity` | `c3f7504..c9913dd`（10） | 17 文件，+502/−45 | 新增测试 22 passed；目标回归子集 28 passed；`pytest --collect-only` 962 项；Compose 带 env-file 0 / 不带 1 |
| `fix/mvp-control-rehydrate` | `c3f7504..4102137`（4） | 6 文件，+663/−17 | `tests/harness_control/` 92 passed |
| `fix/mvp-repo-truthfulness` | `c3f7504..9ba4f28`（2） | `README.md` +22 行 | 只改 README；最终审查 Approve |

#### 已关闭/部分关闭的审查项

| 审查项 | 处置 | 证据与边界 |
|---|---|---|
| #1 密钥默认值 | **分支已修** | `validate_secret_settings` 拒绝空/默认/占位/公开 demo key/非法 Fernet；`crypto.py` 删除 JWT 派生；`create_app` 与 worker 双入口；worker 用 `SystemExit(1)` 穿透 Celery `Signal.send` 的 `except Exception` |
| #3 登出不撤销 refresh | **分支已修** | `LogoutRequest.refresh_token` 可选；按 `typ` 校验后分类型 clamp TTL；旧客户端不传时 refresh 仍有效至自然过期（明确残留窗口） |
| #5 `tid` 未校验用户租户 | **分支已修** | `deps.py` 比对 `user.tenant_id == tid`，不一致 reset 后统一 401 |
| #23 Pillow/CI 收集 | **部分关闭** | `requirements.txt` 补 `pillow>=10.4`；README 相关陈述同步。CI 仍只跑 backend，覆盖缺口仍在 |
| #10 控制面重启丢 run | **只读可见已修** | `runs.trace_id` 投影 + `get_run`/`list_runs` 回退；非终态孤儿投影为 `INTERRUPTED`；终态原样；读路径零写入；单进程假设写入 docstring。**不恢复运行、不重建子进程、控制动作仍 404**，P3-R1 保持 PARTIAL |
| #28 死资产 | **部分处置** | README 口径已修；`docker/worker.Dockerfile` 因 `git grep` 仍有 3 条受控文档引用，按零引用门禁保留；`silent` 仅记为审查债，未改前端 |

#### 未关闭的审查项（截至本补写）

#2 基础设施端口/弱口令、#4 登录限流、#6 edge outbox 早于 PUBACK、#7 backend MQTT 满队列丢弃、#8 健康检查只探活/迁移手工、#9 edge 无 TLS/冷启动退出、#11–#22、#24–#27 均未在本批处理。`#23` 只关闭了“测试收集失败”，CI 覆盖面未扩；`#28` 只做了口径与保留决策，没有删除死资产。

#### 关键裁决与代价

1. **三个分支并行、独立 worktree**：源码不相交；代价是若 README 区域判断错误会产生冲突，实际 `merge-tree` 为 0。
2. **worker fail-fast 改为 `SystemExit(1)`**：Celery 信号层会吞普通 `Exception`；代价是未来校验若抛非 `RuntimeError`，仍需扩大捕获。
3. **公开 demo Fernet key 加入禁用集**：示例值不能直上生产；代价是本地 `make app` 必须覆盖两个密钥。
4. **README Pillow 5 处、README §11、`docs/runbook.md` 1 处超原计划同步**：这些行被代码变更变成假话；代价是文档范围略扩，无运行风险。
5. **TTL clamp 测试改用 2×上限 token**：原测试即使删掉 `min` 也会通过；代价是测试改动，无实现风险。
6. **PR-2 的 `list()` 合并竞态修复**：投影合并时同时排除当前 `_handles`；代价是最新创建的 run 可能延后一次 list 才出现，不能把“缺席”当删除。
7. **PR-3 三条事实性 Minor 合并前修**：`/api/v1/harness/*`、`HARNESS_CONTROL_TOKEN`、PARTIAL 列表标注“非穷举”；代价是多一个文档提交。

#### 验证边界（不要把分支结果当成全量门禁）

- **未跑 backend 全量**：只跑新增测试与 `test_workflows_api.py`、`test_heartbeat.py`、`test_audit_and_rate_limit.py` 子集。
- **未跑 OmniHarness `tests/runtime`、`tests/workspace`、`tests/chaos`**：只跑 `tests/harness_control/`。
- **未跑 web、vision-service、edge-agent 测试**：本批未改这些模块，但也没有重新证明它们。
- **合并兼容性**：两两 `git merge-tree --write-tree` 均 exit 0；这不等于运行时回归通过。

#### 合并记录与后续验证

1. 合并顺序：`fix/mvp-backend-security-parity` → `fix/mvp-control-rehydrate` → `fix/mvp-repo-truthfulness`；三次 `--no-ff` 均无冲突，merge commit 为 `fdd913a`、`7c02ba2`、`2c622a7`。
2. 合并后仍需补跑 backend 全量一次（或与 `main@c3f7504` 的失败集合对比），确认密钥校验没有炸穿未覆盖的测试夹具；本批只跑了新增测试与目标子集。
3. `.worktrees/mvp-*` 保留到推送完成；spec/plan 与本文档在主工作树仍为未跟踪文件，需单独提交后才进入远程历史。

### 10.2 修复后的风险形态

- **#1 从“默认可伪造”降为“部署必须显式配置”**：`ENV=test` 仍是完整豁免，误设可绕过；黑名单是精确匹配，`" "`、`ChangeMe`、`secret123` 仍能通过。文档已从“弱值一律拦截”改为“已知默认/占位值拦截”。
- **#3 的残留窗口仍在**：旧客户端不传 refresh 时，登出后 refresh 可用到自然过期；refresh rotation 未实现。
- **#10 只解决“看不见”，不解决“管不了”**：重启后 run 可读，但 resume/cancel/approve 仍 404；另一个 worker 仍在跑时，本进程会显示 `INTERRUPTED`（已知假阴性）。
- **#28 的死资产仍在**：`worker.Dockerfile` 保留；要么后续清掉 3 条历史文档引用再删，要么显式接线。

---

## 11. 演进路线（建议）

### P0：上线前必须完成（1–2 周）

> **2026-12-08 补写**：第 1 项已在 `fix/mvp-backend-security-parity` 完成；第 2 项只完成“登出撤销 refresh + `tid` 校验”，登录限流仍未接线；第 5 项只补了 Pillow，CI 覆盖面未扩。第 3、4 项未动。

1. 密钥治理：启动时拒绝默认 `JWT_SECRET`/派生 Fernet；compose 用 required 变量；补密钥轮换说明。
2. 认证闭环：登出撤销 refresh、登录限流、`tid` 与用户租户一致性校验。
3. 交付语义：edge outbox 等 PUBACK；backend MQTT 队列满改为背压或持久化 ingress；补“注册丢失自愈”（心跳按 node_key 幂等创建或重连重发 register）。
4. 运维基线：readiness（PG/Redis/Rabbit/MQTT/模型）、migrate job、Compose 端口收窄与口令/TLS。
5. CI 修复：Pillow/requirements-dev，至少覆盖 backend + web + Go；`make verify` 与 CI 对齐。

### P1：1–2 个月

1. OmniHarness 控制面 rehydrate（`list_runs` 接回 service），否则重启即失管。
2. 多租户登录模型：租户选择/域名，或把 email 改为全局唯一；MQTT 按 broker/topic 映射租户。
3. 工作流 DAG 汇合语义：明确“等待全部前驱”或在校验器禁止多入边；补端到端用例。
4. 一致性：Harness 创建补偿、`/files/batch` 原子化、观测序号改为无冲突方案。
5. 前端：路由懒加载 + Vue Flow 独立 chunk；ESLint/Prettier；补路由守卫测试；错误工具函数下沉。

### P2：3–6 个月

1. 拆分巨型模块：`workflow/engine.py` 按“租约/节点执行器/收口/观测”拆；`api/v1/vision.py` 下沉 service。
2. 可扩展性：Vision 轮询并发化 + 连接池；审批超时 SQL 过滤；OmniHarness 账本分片/压缩；bbolt ACK 保留策略。
3. 安全纵深：出站连接固定解析 IP；ffmpeg URI 策略；前端 CSP + refresh HttpOnly 评估；容器非 root/digest 固定/镜像扫描。
4. 产品闭环：edge 真实设备探测/采集管线与下行命令 handler；Vision 取消的强制回收；真实 LLM `/models/{id}/test`。
5. 可观测性：worker/scheduler/PG/Redis/MQ 指标；trace 丢弃指标与告警；Grafana 面板补齐。

---

## 12. 附录

### 12.1 关键文件索引

| 主题 | 文件 |
|---|---|
| 应用入口/生命周期 | `backend/app/main.py` |
| 鉴权/租户 | `backend/app/api/deps.py`、`backend/app/core/tenancy.py`、`backend/app/core/security.py` |
| 租户收口 | `backend/app/repositories/base.py` |
| 工作流引擎 | `backend/app/workflow/engine.py`、`validator.py`、`expression.py` |
| Agent 编排 | `backend/app/agents/supervisor.py`、`base.py`、`llm.py` |
| 工具流水线 | `backend/app/tools/registry.py` |
| 观测 | `backend/app/observability/{tracer,collector,writer,propagation,sse}.py` |
| MQTT | `backend/app/messaging/mqtt/{client,handlers,dedupe,topics}.py` |
| Vision 对接 | `backend/app/services/vision_{client,task_service,sync,result_service,storage}.py` |
| 前端入口/路由 | `web/src/main.ts`、`web/src/router/index.ts`、`router/access.ts` |
| 前端传输 | `web/src/api/http.ts`、`tokens.ts` |
| 前端状态 | `web/src/stores/{auth,observability,vision}.ts` |
| 视觉推理 | `vision-service/app/{main,jobs,inference,model,standardize}.py` |
| 边缘 Agent | `edge-agent/edge_agent/{main,mqtt_client,outbox,heartbeat}.py` |
| Harness 运行时 | `OmniHarness/runtime/{engine,governance,state_store,idempotency}.py` |
| Harness 工作区 | `OmniHarness/workspace/{engine,sandbox,snapshot,swarm_merge,sync_server}.py` |
| Harness 控制面 | `OmniHarness/harness_control/{app,service,production,tools}.py` |
| Go daemon | `OmniHarness/cmd/edge-daemon/{main.go,syncloop/loop.go,store/store.go,watcher/watcher.go}` |
| 部署 | `docker/compose/docker-compose.yml`、`docker/api.Dockerfile`、`Makefile` |

### 12.2 术语

| 术语 | 含义 |
|---|---|
| 租户（tenant） | 数据隔离边界；由 JWT `tid` 注入 ContextVar，Repository 强制过滤 |
| 运行（run） | 一次工作流执行实例；`workflow_runs` + 全部 `workflow_node_runs` |
| 节点租约 | 用条件 UPDATE + 心跳抢占节点执行权，防重复调用 LLM/工具 |
| WAITING_APPROVAL | 审批挂起态；落库 approvers/expires_at，批准后带 `resume_node_id` 重投 |
| 停泊（park） | OmniHarness 崩溃/预算超限时进入待人工决策状态，不自动重发副作用 |
| worktree | 影子 git 仓库下每个 agent 的独立工作树；merge 是唯一汇聚点 |
| 影子仓库 | 与 workspace 分离的私有 git-dir，用于 checkpoint/branch/rollback |
| 三方矩阵 | 本地/云端/基线三方版本比较，决定 upload/download/conflict |
| outbox | edge 侧 SQLite WAL 待发队列，支撑离线补发与至少一次 |
| PARTIAL | 能力已接线但边界未闭合，不按 DONE 计 |

### 12.3 相关文档

| 文档 | 用途 |
|---|---|
| `README.md` | 本地部署、演示、账号、已知缺口 |
| `docs/architecture.md` | 既有架构描述 |
| `docs/api.md` / `docs/er.md` | API 与数据模型 |
| `docs/runbook.md` | 运维手册（备份、保留、故障） |
| `docs/offline-install.md` | 离线安装 |
| `docs/specs/2026-12-04-omniharness-design.md` | P1–P5 设计与能力矩阵 |
| `docs/specs/2026-12-07-omniharness-p1-p5-critical-repair-spec.md` | 止血批次冻结规格 |
| `docs/plans/2026-12-07-omniharness-p1-p5-critical-repair-plan.md` | 八任务实施计划 |
| `docs/reviews/2026-12-07-omniharness-p1-p5-critical-repair-review.md` | 止血批次复审报告 |
| `docs/specs/2026-12-08-mvp-backend-security-parity-spec.md` | PR-1 安全一致性规格 |
| `docs/plans/2026-12-08-mvp-backend-security-parity-plan.md` | PR-1 实施计划 |
| `docs/specs/2026-12-08-mvp-control-rehydrate-spec.md` | PR-2 控制面可见性规格 |
| `docs/plans/2026-12-08-mvp-control-rehydrate-plan.md` | PR-2 实施计划 |
| `docs/specs/2026-12-08-mvp-repo-truthfulness-spec.md` | PR-3 仓库口径规格 |
| `docs/plans/2026-12-08-mvp-repo-truthfulness-plan.md` | PR-3 实施计划 |

---

## 13. 结论

EdgePilot 的代码不是“靠演示脚本撑起来的”：租户上下文、不可变版本、节点租约、事件溯源、沙箱硬化、结果证据链，这些都是需要经验才会做的设计。它的问题也不是“架构错了”，而是**默认值、失败路径、多租户一致性和运维闭环没有跟上主链路的完成度**。

如果只做一件事：先把密钥与认证闭环（第 1–5 项）做掉，因为它们是“一行配置就能击穿全部租户隔离”的问题。如果只做第二件事：把 edge → backend 的交付语义补成真正的至少一次，因为这是唯一会在正常业务中静默丢数据的地方。其余问题按第 11 章路线增量偿还即可，不需要推翻现有架构。

### 13.1 补写：当前执行状态

截至 2026-12-08，审查结论没有变，但“最紧急的四项”里已有三项完成并合并到 `main`：

- 密钥治理、登出撤销 refresh、`tid` 租户校验：`fix/mvp-backend-security-parity`（10 提交，新增测试 22 passed，merge `fdd913a`）。
- 控制面重启后的只读可见性：`fix/mvp-control-rehydrate`（4 提交，`tests/harness_control/` 92 passed，merge `7c02ba2`）；只解决“看得见”，不解决“续跑”。
- README 口径与死资产处置：`fix/mvp-repo-truthfulness`（2 提交，只改 README；`worker.Dockerfile` 因 3 条文档引用保留，merge `2c622a7`）。

仍未关闭的核心风险是 **edge→backend 交付语义**（outbox 早于 PUBACK、MQTT 满队列丢弃）、**登录限流**、**健康检查/迁移闭环**、**基础设施端口与弱口令**。这些都不在本批三个分支里。

下一步不是继续加功能，而是：补跑一次 backend 全量与合并后冒烟，然后按第 11 章继续。详细对账、验证边界与裁决见 §10.1。

