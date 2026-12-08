<div align="center">

# EdgePilot

**面向工业视觉、IoT 与边缘计算的 AI Agent 管理与工作流编排平台**

视频文件真实 YOLO11n CPU 推理 · LangGraph 多 Agent 编排 · 人工审批 · 全链路 Trace · 单机离线部署

[中文](./README.md) · [English](./README.en.md) · [GitHub About 文案](.github/ABOUT.md)

</div>

---

## 1. 项目定位与核心价值

EdgePilot 是一个本地优先、可离线部署的边缘智能平台。它把 **边缘节点接入 → 设备事件采集 → 视觉 AI 推理 → 事件生成 → Agent 研判 → 工作流执行 → 人工审批 → 结果追踪** 串成一条可运行、可审计、可回溯的链路。

```mermaid
flowchart LR
    N["边缘节点 / 设备"] --> E["设备事件"]
    V["视频文件上传"] --> Y["YOLO11n CPU 推理"]
    Y --> VE["视觉事件 + 快照"]
    E --> P["统一事件中心"]
    VE --> P
    P -. "手动研判" .-> A["Agent 研判"]
    P -- "人工触发 / 视觉事件自动触发" --> W["工作流编排<br/>Agent / 工具 / 条件"]
    W --> H{"人工审批"}
    H -- "通过" --> R["报告 / 处置结果"]
    H -- "驳回" --> X["结束 / 重试"]
    R --> T["Trace / Inspector"]
    W --> T
    A --> T
```

它重点解决以下问题：

- **边缘节点与设备分散**：节点注册、心跳、离线检测、设备台账分散在多个系统，缺少统一视图。
- **设备事件接入不统一**：MQTT 上行、视频上传、演示数据各自为政，事件格式、去重与查询方式不一致。
- **Agent 与业务工作流割裂**：Agent 只会聊天，无法进入有节点、有分支、有审批的业务流程。
- **视觉结果难转化为业务事件**：检测框停留在算法输出，无法生成可筛选、可联动、可追踪的事件。
- **AI 执行过程不可观测**：LLM 调用、工具执行、RAG 检索、工作流节点缺少统一的 Trace/Span 语义。
- **离线环境交付困难**：内网无法拉取镜像与模型，服务依赖重、启动链路长。

### 真实性声明（先看这一节）

本文档按当前仓库代码描述能力，不把设计目标写成已完成功能：

| 类别 | 当前事实 |
|---|---|
| **真实实现** | 上传视频后由独立 `vision-service` 加载 Ultralytics 预训练 `yolo11n.pt` 做 CPU 推理；工作流 DSL、条件分支、人工审批、异步执行与恢复；Trace/Span/Event；MQTT 事件接入；SQLite Outbox 断网补发；JWT + RBAC；Prometheus 指标 |
| **Mock / 演示数据** | Compose 演示栈固定 `LLM_MODE=mock`，Agent 文本来自确定性夹具；`seed_demo.py` 生成的节点、设备、事件和截图显式标记为演示数据；Mock LLM 延迟不代表真实大模型性能 |
| **部分实现** | Agent 工具注册与工作流 `tool` 节点可用，但 LLM 自主 tool-calling 未接入；知识库字面/trigram 检索可用，向量腿与重排 Provider 当前为空实现；MQTT 下行命令控制面可发布，edge-agent 尚未注册命令处理器 |
| **未实现 / 规划** | RTSP 实时视频流推理、GPU 推理镜像、Kubernetes 多节点调度、Replay/评测闭环、真实 LLM 性能评测 |

> 关键词：边缘计算 · 工业视觉 · AI Agent 编排 · 多智能体协作 · 可观测性 · Trace/Span · LLMOps · YOLO11n · 离线部署

### 架构与边界（先看这一节）

EdgePilot 与 OmniHarness 是两个独立交付物：EdgePilot 是业务控制面（FastAPI + Vue + Celery + MQTT + Vision），OmniHarness 是独立的 Agent 运行时底座（事件溯源 runtime + workspace 沙箱 + 端云同步 + 录制回放）。默认 `HARNESS_ENABLED=false`，`/api/v1/harness/*` 返回 404（需登录），二者未合并进主链路；只有显式开启并配置控制面地址与凭据（`HARNESS_CONTROL_URL` / `HARNESS_CONTROL_TOKEN`）后才通过代理调用。

OmniHarness 当前仍为 PARTIAL 的主要边界（只列用户可见项）：

- 网络隔离只有 `network=none`，`allowlist_proxy` 返回 `not_implemented`；
- Go edge-daemon 只收发 full/chunks，不生成/应用 unified diff；
- 崩溃后停泊 `WAITING_APPROVAL`，`skip/retry` 仅进程内可用，HTTP 未接线；
- `SANDBOX_LIVE` 回放被控制面拒绝，Inspector 已隐藏入口；
- `harness.*` 工具没有生产调用者，默认 registry 不含它们；
- Inspector 列表的 `workspace_commit` 恒为 null。

主干已知生产缺口（不在本仓库首页伪装为已解决）：

- 登录/刷新限流已实现但未挂到路由；
- edge-agent outbox 在 paho 入队后即 ack，早于 PUBACK；
- backend MQTT 有界队列满时直接丢弃；
- `/health` 只探活，不检查 PG/Redis/RabbitMQ/MQTT。

`edge-agent/edge_agent/devices/` 与 `pipeline/` 仍是占位包，不提供真实设备探测、截图或采集流水线。

## 2. 核心功能总览

| 模块 | 已实现并可在本地演示 | 状态与边界 |
|---|---|---|
| **Edge Node** | 节点注册、5s 心跳、LWT 离线状态、15s 未心跳置离线、节点列表与命令审计 | 已实现；MQTT 链路与 edge-agent 为真实实现，演示节点/设备为模拟数据，未接入真实 PLC/工业设备 |
| **Device & Event** | 设备台账、事件列表/筛选/详情/快照、MQTT 上行消费、按 `(tenant_id, dedup_key)` 幂等 | 已实现；RTSP 仅做探测/单帧抓图，HTTP/Modbus 未实现；无连接配置 UI |
| **Agent Center** | Supervisor + 5 个领域 Agent（device/vision/diagnosis/operations/report）、发布版本快照、试跑、结构化输出与证据约束 | 已实现；Agent 页面当前只读，版本快照不参与实际执行 |
| **Workflow** | DSL 校验、草稿/不可变发布版本、start/agent/tool/condition/approval/end 节点、Celery 执行、审批恢复、超时扫描 | 已实现 |
| **Knowledge Base** | PDF/Markdown/TXT 解析、400–600 字符分块、PostgreSQL 全文 + trigram 检索、RRF 融合 | 部分实现；embedding 与 reranker 当前为空 Provider，向量腿不参与融合 |
| **Vision Center** | 视频上传、按帧步长抽帧、YOLO11n CPU 推理、检测框播放器、帧 JSON、签名 URL + Range、事件生成、快照、任务删除 | 已实现；输入仅为视频文件，不是 RTSP 实时流 |
| **AI Observability** | Trace/Span/Event、SSE、10 个 Inspector Tab、LLM/工具/检索记录、Analytics SQL 聚合、Prompt 版本 | 已实现；LangGraph 回调已有实现但主链路未接线，FULL 采集模式当前无管理员门禁 |
| **Prompt Management** | 模板、不可变版本、发布/回滚、Playground、版本对比、执行记录 | 已实现；Agent 执行仍读取 Agent 自身 `system_prompt`，不读取已发布 Prompt 版本 |
| **Deployment** | Docker Compose 多服务、`app`/`vision`/`observability` profile、健康检查、Prometheus/Grafana、离线包脚本 | 已实现；离线包默认不包含 vision 镜像与权重 |

### 界面预览

截图取自本地演示环境（演示数据 + 真实推理），窗口 1440×900。

| 概览 | 运行追踪 |
| :---: | :---: |
| ![概览](docs/images/overview.png) | ![运行追踪](docs/images/runs.png) |
| Agent / 工作流 / 运行 / 事件 / 节点 / 设备实时汇总 | 七节点链路：视觉 → 条件 → 审批 → 报告，含跳过分支 |

| Trace 详情 | 视频识别 |
| :---: | :---: |
| ![Trace 详情](docs/images/trace.png) | ![视频识别](docs/images/vision.png) |
| Span 树与时间线，审批节点占整条链路 99% 耗时 | 检测帧、目标数与置信度均来自后端 artifact 汇总 |

| 事件中心 | 知识库 |
| :---: | :---: |
| ![事件中心](docs/images/events.png) | ![知识库](docs/images/knowledge.png) |
| 按级别 / 类型 / 状态后端筛选，含去重键与 payload | 分块检索；当前为字面相似度，界面上标注未接入向量 |

## 3. 系统架构

```mermaid
flowchart LR
    subgraph Edge["边缘侧"]
        EA["edge-agent<br/>注册 / 心跳 / SQLite Outbox"]
        CAM["摄像头 / 设备"]
    end

    subgraph Control["控制面（Docker Compose）"]
        WEB["Vue 3 前端<br/>dev :5173"]
        API["FastAPI 主 API<br/>:8000"]
        WORKER["Celery Worker"]
        BEAT["Celery Beat"]
        PG[("PostgreSQL 16<br/>+ pgvector :5433")]
        REDIS[("Redis :6379")]
        MQ[("RabbitMQ :5672")]
        MQTT[("Mosquitto :1883")]
    end

    subgraph Vision["视觉推理（vision profile）"]
        VS["vision-service<br/>FastAPI :8001"]
        YOLO["Ultralytics YOLO11n<br/>CPU"]
        DATA[("vision_data<br/>视频 / artifact / 快照")]
    end

    subgraph Obs["可观测（observability profile）"]
        PROM["Prometheus :9090"]
        GRAFANA["Grafana :3000"]
    end

    CAM -. "RTSP 探测 / 单帧抓帧<br/>平台侧，实验性" .-> API
    EA -- "MQTT QoS1 上行" --> MQTT
    MQTT --> API
    API --> PG
    API --> REDIS
    API -- "任务投递" --> MQ
    MQ --> WORKER
    WORKER --> PG
    BEAT --> WORKER
    WEB -- "/api/v1" --> API
    API -- "内网 HTTP<br/>X-Vision-Token" --> VS
    VS --> YOLO
    VS --> DATA
    API --> DATA
    PROM -- "抓取 /metrics" --> API
    GRAFANA --> PROM
```

### 组件职责与通信方式

| 组件 | 默认端口 | 职责 | 主要通信 |
|---|---|---|---|
| **Vue 3 前端** | 5173（dev） | 管理控制台，覆盖概览、Agent、工作流、运行、节点、设备、事件、知识库、视觉、可观测 | HTTP `/api/v1`，Vite 代理到 `127.0.0.1:8000` |
| **FastAPI 主 API** | 8000 | REST、SSE、MQTT 上行消费、Vision 任务对账、`/health`、`/metrics` | 访问 PG/Redis/RabbitMQ；内网 HTTP 调用 vision-service |
| **PostgreSQL + pgvector** | 宿主机 5433 → 容器 5432 | 业务表、观测表、`vector(1024)` 列与 HNSW/GIN 索引 | SQLAlchemy 2.0 async + asyncpg |
| **Redis** | 6379 | 设备消息去重、Token denylist、Trace 实时状态 | 异步 Redis 客户端 |
| **RabbitMQ** | 5672 / 15672 | Celery broker；工作流、采集、通知队列 | AMQP |
| **Mosquitto** | 1883 | 边缘节点上行事件、控制面下行命令 | MQTT QoS1；默认匿名仅适合本地 |
| **Celery Worker** | — | 执行工作流节点、审批恢复、采集任务 | 从 RabbitMQ 消费，写 PostgreSQL |
| **Celery Beat** | — | 审批超时扫描、僵死运行重投 | 周期任务投递到 RabbitMQ |
| **edge-agent** | — | 注册、心跳、事件采集、SQLite Outbox、断网补发 | MQTT；SQLite WAL |
| **vision-service** | 8001（Compose 仅绑定回环） | 视频探测、抽帧、YOLO11n 推理、artifact 与 evidence 写入 | 内网 HTTP；共享 `vision_data` 卷 |
| **YOLO11n** | — | 80 类 COCO 目标检测，默认 CPU | 由 vision-service 进程内加载 |
| **Prometheus / Grafana** | 9090 / 3000 | 指标抓取与看板 | Prometheus 拉取 `/metrics` |

### 为什么 Vision Service 独立部署

- **依赖隔离**：PyTorch、Ultralytics、OpenCV 体积大、版本敏感。主 API 镜像只保留 FastAPI/SQLAlchemy/LangGraph 等业务依赖，降低构建与升级复杂度。
- **故障隔离**：`api` 不依赖 `vision` 启动。视觉服务不可达时，`/vision/*` 返回明确的不可用/降级状态，Agent、工作流、事件等其它模块继续工作。
- **可选启用**：`vision` 使用独立 Compose profile，只有需要视觉推理时才启动；权重放在命名卷，不打进镜像。
- **资源边界**：推理进程默认单 worker、CPU，避免长任务抢占总 API 的事件循环与内存。

### 分层约定

- 后端分层：`api → services → repositories → models`；路由不直接拼 SQL。
- 观测链路：`Tracer.emit → 脱敏 → EventCollector 批量队列 → BatchWriter`；写库失败只告警并降级，不影响业务返回。
- `trace_id` 为 W3C 32 位十六进制，`span_id` 为 16 位；ID 只做关联，页面展示实际执行时间与内容。
- 业务表带 `tenant_id`，由请求级中间件与 ContextVar 注入；跨租户读取返回 404，不泄露资源是否存在。

详见 [架构说明](./docs/architecture.md) 与 [数据模型](./docs/er.md)。

## 4. Vision Center：真实视觉推理

### 4.1 能力边界

Vision Center 当前只接受 **视频文件上传**，完成“上传 → 抽帧 → YOLO11n 推理 → artifact → 事件 → 工作流/Agent 联动”的闭环。

- 使用 Ultralytics 预训练 `yolo11n.pt`；**不训练、不微调、不做算法优化、不导出模型**。
- 默认 **CPU 推理**；Docker 镜像安装 CPU-only torch，GPU 不是运行前提。
- 推理服务是独立 FastAPI 服务，通过 `X-Vision-Token` 做服务间鉴权。
- 帧级检测结果保存为 JSON artifact；PostgreSQL 只保存任务摘要、汇总和文件指针。
- 视频、artifact、快照保存在共享卷 `vision_data`，不入库。
- 推理服务不可达、权重缺失或 artifact 损坏时，任务明确失败或服务明确 `degraded`，**不使用 Mock 检测结果兜底**。
- **不是 RTSP 实时摄像头推理**。`backend/app/adapters/rtsp.py` 只负责设备探测与单帧抓图，不接入 YOLO 推理链路。

### 4.2 处理链路

```mermaid
flowchart LR
    A["浏览器上传视频"] --> B["POST /api/v1/vision/tasks"]
    B --> C["后缀/魔数/大小校验<br/>SHA-256 + 写入共享卷"]
    C --> D["vision-service POST /v1/jobs"]
    D --> E["按 frame_stride 抽帧"]
    E --> F["YOLO11n CPU 推理"]
    F --> G["result.json<br/>vision-result/v1"]
    F --> H["evidence/*.jpg<br/>person 快照"]
    G --> I["后端轮询对账"]
    I --> J[("vision_tasks / vision_results<br/>摘要 + 指针")]
    I --> K["视觉事件<br/>person ≥ 0.6"]
    K --> L["按名称自动触发工作流"]
    K --> M["手动触发 Agent 研判"]
    J --> N["签名 URL + HTTP Range 播放"]
    I --> O["视觉 Trace<br/>upload/inference/events/trigger"]
```

### 4.3 关键实现

| 环节 | 实现 |
|---|---|
| **上传与去重** | 流式写临时文件、SHA-256、后缀与魔数校验、大小/时长上限；任务指纹由租户、视频哈希、模型版本、置信度、采样参数和 zones 组成，`(tenant_id, dedup_key)` 唯一约束兜底 |
| **抽帧** | 按原始帧序号步长采样：`stride = max(requested_stride, ceil(frame_count / target_samples))`；默认目标 900 帧，硬上限 2000 帧，`frame_stride ≤ 300` |
| **推理** | `yolo11n`，`imgsz=640`、`iou=0.45`、`max_det=100`、默认 `conf=0.6`，设备 `cpu` |
| **artifact** | `vision-result/v1`：模型、视频元数据、采样参数、逐帧 `frame_id/timestamp_ms/detections`、summary；写入时先写临时文件再原子替换 |
| **入库** | 后端校验 artifact 文件 SHA、canonical SHA、schema 与 frames 非空；先写结果，再写事件，最后置 `completed` |
| **事件规则** | 仅 `person` 且置信度 ≥ `VISION_EVENT_CONF`（默认 0.6）；每帧取最高置信度 person；默认 5s 冷却；配置 `zones` 时生成 `security.zone_intrusion` |
| **事件去重** | `vision:{task_uid}:{event_type}:{frame_id}:{class_id}`，区域事件追加 `:zone:{zone_id}`；PostgreSQL `ON CONFLICT DO NOTHING` |
| **快照** | 对采样帧中 person ≥ 0.6 的检测画框写 JPEG；单任务上限 200 张；事件行只保存相对路径 |
| **视频播放** | HMAC-SHA256 签名 URL，绑定租户、任务、视频 SHA 与过期时间，默认 TTL 3600s；支持单段 `Range`，越界/多段返回 416 |
| **删除** | `DELETE /vision/tasks/{uid}` 仅 admin；删除视频、artifact、快照，保留任务摘要与结果行，写审计 `vision.cleanup`；运行中任务需先取消 |

### 4.4 与 Agent / Workflow / Trace 的关系

- **Trace**：任务结果入库后补记一条 `source=vision_task` Trace，包含 `vision.upload`、`vision.inference`、`vision.events`、`vision.trigger` 四段；`vision_tasks.trace_id` 落库。
- **Workflow**：任务 `completed` 且存在视觉事件、`VISION_TRIGGER_ENABLED=true` 时，按 `VISION_TRIGGER_WORKFLOW_NAME` 精确查找已发布工作流并自动创建运行；任务级唯一索引保证不重复触发。
- **Agent**：视觉任务/事件研判是 **手动接口** `POST /vision/tasks/{uid}/analyze` 或 `POST /vision/events/{id}/analyze`，不会在任务完成后自动调用 Agent；Agent Trace 与视觉 Trace 独立，通过 `agent_trace_id` 链接。
- **事件中心**：`payload.source=video_upload` 的事件可跳回视觉任务，并携带 `frame`、`t` 深链参数。

### 4.5 本地启动 Vision Service

视觉服务依赖较重，建议单独虚拟环境：

```bash
cd vision-service
python -m venv .venv
# Windows Git Bash
source .venv/Scripts/activate
pip install -r requirements.txt
pip install --index-url https://download.pytorch.org/whl/cpu torch torchvision

# 首次下载权重（不提交仓库）
python scripts/fetch_model.py
```

启动两个进程时，**必须让后端与 vision-service 指向同一个存储根**，否则后端读不到 artifact。先激活上面的 `vision-service/.venv`，再在仓库根目录执行：

```bash
# 终端 1：vision-service（仓库根目录执行）
VISION_JOBS_DIR=backend/var/vision/jobs \
VISION_MEDIA_ROOTS=backend/var/vision \
python -m uvicorn app.main:app --app-dir vision-service --host 127.0.0.1 --port 8001

# 终端 2：主 API（仓库根目录执行；使用后端虚拟环境）
cd backend
VISION_SERVICE_URL=http://127.0.0.1:8001 \
VISION_STORAGE_DIR=./var/vision \
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

本地 uvicorn 启动前需显式提供 `JWT_SECRET` 与 `SECRET_ENCRYPTION_KEY`（或 `ENV=test`，仅用于测试）；否则启动校验会拒绝。

`GET http://127.0.0.1:8001/health` 返回 `status=ok` 且 `model.load_status=ready` 才算就绪；权重缺失或加载失败时返回 HTTP 200 + `degraded`，不会假装 ready。

### 4.6 Docker 启动 Vision Service

```bash
docker compose -f docker/compose/docker-compose.yml \
  --profile app --profile vision up -d --build

# 权重不在镜像内：复制进运行中的容器后必须 reload
docker compose -f docker/compose/docker-compose.yml cp \
  vision-service/weights/yolo11n.pt vision:/app/weights/yolo11n.pt
curl -X POST http://127.0.0.1:8001/v1/models/reload

# 若设置了 VISION_SERVICE_TOKEN：
curl -X POST -H "X-Vision-Token: $VISION_SERVICE_TOKEN" \
  http://127.0.0.1:8001/v1/models/reload
```

Compose 只把 `8001` 发布到宿主机回环地址；`api` 不依赖 `vision`，未启动时 `/vision/*` 返回明确的不可用/降级结果。

### 4.7 一次真实推理的实测样例

2026-12-01 在本机 Docker 环境用 OpenCV 示例视频 `vtest.avi`（8.1MB、79.5s、10fps）执行一次 `target_samples=120` 的任务：

| 项 | 结果 |
|---|---|
| 采样帧 | 114 |
| 检出目标 | 838 |
| 生成视觉事件 | 15 |
| CPU 推理耗时 | 19.295s |
| 输出 | `result.json` + `evidence/frame-*.jpg`，模型 `yolo11n-0ebbc80d4a76`，device `cpu` |

这是单任务示例，不是吞吐/并发基准；不同硬件、视频分辨率、采样数会显著改变耗时。

### 4.8 许可与商业使用

模型为 **AGPL-3.0**。两条授权路径：

1. 遵守 AGPL-3.0 义务（包括对外提供网络服务时的源码开放等要求）；
2. 向 Ultralytics 购买 Enterprise License。

**不默认授予商业使用权限**：闭源商用、对外提供网络服务或分发前，请自行评估并取得授权。模型页与 `vision_models.commercial_use_notice` 会展示许可提示；两者文案不完全相同，以 Ultralytics 官方许可为准。本 README 不构成法律意见。

规格与验收细节见 [Vision spec](./docs/specs/2026-11-26-edgepilot-vision-spec.md)；交付说明见 [Vision delivery](./docs/specs/2026-11-26-edgepilot-vision-delivery.md)。

## 5. Agent 与 Workflow 运行机制

### 5.1 Agent 角色分工

| Agent 类型 | 职责 | 备注 |
|---|---|---|
| **supervisor** | 任务规划、派发、汇总、预算控制 | 不直接调用数据工具；只能派发给 5 个领域角色；上限 6 次调用、2 次重规划、60k token、60s |
| **device** | 设备状态、节点在线情况 | 输出结构化结论，事实结论必须带 evidence |
| **vision** | 视觉事件与画面研判 | 输入任务摘要/事件，不把逐帧 artifact 全量喂给 LLM |
| **diagnosis** | 告警原因分析 | 输出结构化诊断 |
| **operations** | 运维指标与处置建议 | 输出结构化建议 |
| **report** | 汇总报告与证据引用 | 报告中的证据可回链到事件/运行 |

Agent 通过 API/种子脚本注册；发布时写入不可变的 `agent_versions` 快照。**当前执行链路使用 Agent 行的实时 `config`，不使用已发布快照**，因此“发布 v2 后又修改配置但未重新发布”会出现运行标记版本与实际配置不一致的问题，属于已知限制。

### 5.2 工具注册与调用

- 内置工具注册在 `backend/app/tools/builtin/`，当前 9 个，覆盖设备状态、视觉事件、知识库检索等。
- 工具执行器负责启用检查、权限检查、输入/输出 Schema 校验、超时、重试、tool span 与副作用审计。
- 工具的实际调用入口是 **工作流 `tool` 节点**，不是 Agent 自主 tool-calling。
- Agent 与工具的绑定关系可以建模、发布和查询，但当前工作流执行未把 `agent_tool_ids` 传入工具上下文，绑定 allowlist 不会在执行时强制生效。这是后续要补的权限闭环。

### 5.3 Workflow DSL 与执行

工作流由 `nodes[] + edges[]` 组成，支持 `start`、`agent`、`tool`、`condition`、`approval`、`end` 六类节点。条件节点按 `when=true/false` 选择后继边。

```mermaid
flowchart LR
    S(["start"]) --> V["agent<br/>视觉分析"]
    V --> C{"condition<br/>事件是否 high/medium"}
    C -- "true" --> A["approval<br/>人工审批"]
    C -- "false" --> E1(["end<br/>证据不足"])
    A --> R["agent<br/>生成报告"]
    R --> E2(["end<br/>报告完成"])
```

执行机制：

1. `POST /workflows/{id}/runs` 创建 `workflow_runs` 与全部 `workflow_node_runs`，尽力投递 Celery。
2. 引擎按 DSL 推进节点；Agent 节点调用 Supervisor/领域 Agent，工具节点调用注册表。
3. `approval` 节点将运行置 `waiting_approval`，固化审批人与过期时间，释放 worker。
4. operator/admin 审批后，运行从 `resume_node_id` 重新入队，只继续未完成部分。
5. Celery Beat 每 60s 扫描审批超时，每 30s 重投僵死运行；节点级执行有租约、心跳、超时与取消检查。
6. 首次运行创建 Trace，恢复时复用 `trace_id/root_span_id`；Agent 运行写 `agent_runs` 并关联同一 Trace。

草稿版本为 `0`，已发布版本不可变且从 `1` 递增；发布前执行 DSL 校验（结构、起止节点、可达性、环、表达式引用、Agent/Tool 存在性）。

## 6. AI Observability：可观测性

```mermaid
flowchart LR
    CODE["业务代码<br/>Tracer.emit"] --> REDACT["Redaction<br/>按 capture mode"]
    REDACT --> QUEUE["EventCollector<br/>内存队列"]
    QUEUE --> WRITER["BatchWriter"]
    WRITER --> PG[("traces / spans / trace_events<br/>llm_calls / tool_calls<br/>retrieval_records")]
    WRITER --> REDIS[("Redis LiveLayer")]
    PG --> SSE["Trace SSE"]
    PG --> ANA["Analytics SQL 聚合"]
    ANA --> UI["观测页面 / Inspector"]
    SSE --> UI
```

平台记录的内容：

| 数据 | 说明 |
|---|---|
| **Trace / Span / Event** | W3C 32 位 trace_id、16 位 span_id；父子关系、状态、耗时、错误、attempt、workflow/node 关联 |
| **Agent 输入输出** | 受 `OBS_CAPTURE_MODE` 控制：`OFF` / `METADATA` / `REDACTED` / `FULL` |
| **LLM 调用** | provider、model、耗时、finish_reason；token 与成本只使用 provider 实际返回值，缺失即标记不可用，不估算 |
| **工具调用** | 工具名、输入参数、输出结果、错误、重试次数、Schema |
| **RAG 检索** | 查询、检索腿、召回文档、RRF 融合结果、rerank 结果与错误 |
| **Prompt** | 模板、版本、变量、渲染后的 messages；Prompt 执行记录独立保存 |
| **Workflow** | 运行、节点状态、审批、恢复、输出、报告证据 |
| **Vision** | `vision_tasks.trace_id` 关联四段视觉 Span；Agent/Workflow 使用独立 Trace 并通过链接串联 |

前端 Inspector 共 10 个懒加载 Tab：**概览、输入、输出、模型、工具、检索、Prompt、事件、错误、元数据**。数据缺失时显示“不可用/未上报”，不生成占位内容。

**真实数据与 Mock 数据必须分开看：**

- Compose 演示栈 `LLM_MODE=mock`，Agent 文本、token/成本可能来自夹具或标记为不可用；`bench_six_agents.py` 的延迟是 Mock 编排开销，不是真实大模型延迟。
- 视觉检测框、置信度、事件来自真实 YOLO11n 推理；`seed_demo.py` 生成的 200 条事件和 20 张截图明确标记为演示数据，不冒充真实设备读数。
- 观测写入故障隔离：队列满只丢弃并计数；写库连续失败降级到 `METADATA`，不向业务抛异常。

## 7. 技术选型与设计理由

| 技术 | 使用场景 | 选型原因 |
|---|---|---|
| **Vue 3 + TypeScript + Element Plus** | 前端管理控制台 | 组件化页面开发、类型约束、企业后台组件齐全 |
| **Vue Flow** | 工作流可视化编辑 | 节点/连线交互成熟，适合 DSL 编辑器 |
| **FastAPI** | 后端 API | 异步接口、Pydantic 校验、OpenAPI 文档、与异步 SQLAlchemy 配合 |
| **PostgreSQL 16** | 业务与观测数据 | 关系数据、事务、JSONB、统一存储业务与 Trace |
| **pgvector** | 知识库向量列与 HNSW 索引 | 与业务库同库部署，减少组件；当前 embedding 未接入，向量腿未启用 |
| **Redis** | 去重、Token denylist、Trace 实时状态 | 低延迟键值操作，适合短生命周期状态 |
| **RabbitMQ + Celery** | 工作流异步执行、审批恢复、周期扫描 | 任务队列与重试语义清晰，worker 可水平扩展 |
| **MQTT / Mosquitto** | 边缘节点上行与下行 | 轻量、适合弱网设备；QoS1 + 应用层去重 |
| **SQLite Outbox（edge-agent）** | 断网事件缓冲 | 边缘侧零外部依赖、WAL 持久化、按 seq 补发 |
| **LangGraph** | Supervisor 多 Agent 编排 | 有状态图、`Send` 扇出、预算与重规划控制 |
| **YOLO11n / Ultralytics** | 视觉目标检测 | 预训练模型开箱可用，CPU 可跑；不训练、不微调 |
| **Docker Compose** | 多服务本地/单机部署 | 组件拓扑清晰，profile 隔离可选服务，离线包可复制 |
| **Fernet + JWT + Argon2** | 密钥加密、认证、口令哈希 | 标准库件组合，满足离线部署的基础安全需求 |

## 8. 本地部署与快速演示

### 8.1 环境依赖

| 依赖 | 已验证版本/说明 |
|---|---|
| Docker Desktop | Linux 容器；本机 Docker 29.9.3 |
| Python | 3.11（本机 3.11.7） |
| Node.js / npm | Node 22（本机 22.20.0 / npm 10.9.3） |
| ffmpeg / ffprobe | 可选；设备探测/抓帧需要，缺失时对应接口返回 `codec_unsupported` / `capture_failed` |
| 磁盘 | 视觉权重约 5.6MB，视频与 artifact 另计；首次镜像构建需要数 GB |

### 8.2 配置环境变量

```bash
cp -n docker/compose/.env.example docker/compose/.env
```

> **密钥注入（重要）**：`JWT_SECRET` 与 `SECRET_ENCRYPTION_KEY` 已改为 `${VAR:?}` 插值，**两个变量必须显式提供**，未设置或空值会让 `docker compose` 直接失败；只有 `ENV=test` 才豁免应用启动校验。Compose 只拦截缺失/空值，已知默认/占位值和非法 Fernet 格式由应用启动校验拒绝。即使只起基础依赖也要带 `--env-file docker/compose/.env.example`，因为 Compose 在服务选择之前就对整份文件做插值。其余变量（`POSTGRES_PASSWORD`、`DATABASE_URL`、`LLM_MODE` 等）仍未接入插值，复制 `.env.example` 不会覆盖。

后续 compose 命令使用 `docker/compose/.env`；先复制并填入两个真实密钥，否则应用会按设计启动失败。

### 8.3 安装后端依赖

```bash
python -m venv .venv
source .venv/Scripts/activate        # Windows Git Bash
# PowerShell: .\.venv\Scripts\Activate.ps1

python -m pip install -r backend/requirements.txt
```

Pillow 已包含在 `backend/requirements.txt`（>=10.4），无需单独安装。

### 8.4 启动基础服务、迁移与主应用

```bash
# 1) 基础服务
docker compose -f docker/compose/docker-compose.yml --env-file docker/compose/.env.example --profile app up -d \
  postgres redis rabbitmq mosquitto

# 2) 数据库迁移
docker compose -f docker/compose/docker-compose.yml --profile app run --rm api \
  alembic upgrade head

# 3) API / Worker / Scheduler
docker compose -f docker/compose/docker-compose.yml --profile app up -d --build

# 4) 健康检查
curl -s http://127.0.0.1:8000/health
```

`/health` 返回 `{"status":"ok","env":"dev"}`。API 文档在 <http://127.0.0.1:8000/docs>，注意不是 `/api/v1/health`。

### 8.5 初始化演示账号与数据

```bash
export SEED_PASSWORD='edgepilot-demo'

# 幂等创建 admin/operator/viewer
python backend/scripts/seed_users.py

# 2 节点、4 相机、200 条演示事件、3 篇知识文档、20 张 DEMO 截图
python backend/scripts/seed_demo.py

# 发布演示 Agent/工作流，并跑通一次「审批 → 报告」
python backend/scripts/seed_workflow_demo.py --run
```

已实测 `seed_workflow_demo.py --run` 会生成 7 节点运行，节点状态包含 `succeeded` 与 `skipped` 分支，并输出可追溯 Trace。

> 演示快照目录说明：`seed_demo.py` 默认把截图写到当前工作目录下的 `var/`。如果 API 运行在容器内且没有挂载该目录，种子快照在事件中心可能 404；真实上传视频生成的快照位于共享 `vision_data` 卷，不受影响。需要完整演示快照时，建议用真实上传，或自行把 `backend/var` 挂载进 `api`。

### 8.6 启动 Vision Service

```bash
# 首次下载权重（约 5.6MB）
cd vision-service && python scripts/fetch_model.py && cd ..

# 启动 vision profile
docker compose -f docker/compose/docker-compose.yml \
  --profile app --profile vision up -d --build

# 权重不在镜像内：复制进容器并 reload
docker compose -f docker/compose/docker-compose.yml cp \
  vision-service/weights/yolo11n.pt vision:/app/weights/yolo11n.pt
curl -X POST http://127.0.0.1:8001/v1/models/reload

# 确认 ready
curl -s http://127.0.0.1:8001/health
```

若设置了 `VISION_SERVICE_TOKEN`，reload 请求需要加 `-H "X-Vision-Token: $VISION_SERVICE_TOKEN"`。

登记模型元数据（幂等）：

```bash
python backend/scripts/seed_vision_demo.py
```

### 8.7 启动前端

```bash
cd web
npm ci
npm run dev
```

打开 <http://127.0.0.1:5173>。Vite 将 `/api` 代理到 `127.0.0.1:8000`，可通过 `VITE_PROXY_TARGET` 覆盖。

### 8.8 测试账号与权限

| 账号 | 角色 | 权限 |
|---|---|---|
| `admin@edgepilot.local` | admin | 用户/Agent/工作流发布、视觉任务删除、全部管理 |
| `operator@edgepilot.local` | operator | 触发运行、审批、上传视觉任务 |
| `viewer@edgepilot.local` | viewer | 只读查询 |

密码均为执行 `seed_users.py` 时设置的 `SEED_PASSWORD`（示例为 `edgepilot-demo`）。账号落在 `TENANT_DEFAULT_ID` 对应租户。

### 8.9 5 分钟快速体验路径

> 首次 `npm ci`、镜像构建和模型下载会超过 5 分钟；依赖已就绪时按以下路径可在约 5 分钟内走完。

1. **登录平台**：<http://127.0.0.1:5173>，使用 `admin@edgepilot.local` / `edgepilot-demo`。
2. **查看平台状态**：概览页看 Agent、工作流、运行、事件、节点、设备汇总；进入「节点」「设备」确认 2 个演示节点与 4 台演示设备。
3. **查看工作流**：进入「工作流」→「园区周界巡检（演示）」，查看 7 节点 DSL；或直接到「运行追踪」打开 `seed_workflow_demo.py --run` 生成的运行。
4. **上传视频做真实推理**：进入「视频识别」→ 上传 `vision-service/var/samples/vtest.avi`（可先执行 `python backend/scripts/fetch_vision_sample.py` 下载）；等待任务完成。
5. **查看检测框与视觉事件**：任务详情播放器叠加检测框，右侧目标面板按置信度排序；事件列表展示快照与 frame 深链。
6. **查看 Agent / Workflow 结果**：任务详情查看自动触发的工作流运行；需要 Agent 研判时点击「研判」，或在对应 API 手动触发。
7. **查看完整链路**：进入「AI Observability → Trace 查询」，打开视觉 Trace 或工作流 Trace；在 Inspector 的 10 个 Tab 查看输入输出、模型、工具、检索、Prompt、错误与元数据。

### 8.10 常见问题

| 现象 | 排查 |
|---|---|
| `docker compose` 启动后 API 不健康 | `docker compose ps`；查看 `docker compose logs api`；确认 8000 端口未被占用 |
| 本机 5432 已被占用 | Compose 把 PG 映射到宿主机 **5433**；后端默认也连 5433，不要改成 5432 |
| 后端测试连接失败 | 测试库为 `edgepilot_test`，由 `docker/postgres/init/01-create-test-db.sql` 首次初始化创建；已有旧卷时可手动 `CREATE DATABASE edgepilot_test` |
| 后端测试收集报 `No module named 'PIL'` | 先 `pip install -r backend/requirements.txt`（已含 Pillow>=10.4） |
| Vision `/health` 为 `degraded` | 权重缺失或未加载：复制 `yolo11n.pt` 到 `vision_weights` 卷后 `POST /v1/models/reload` |
| 视觉任务 `vision_service_unavailable` | 确认 `vision` profile 已启动、`VISION_SERVICE_URL` 指向正确地址、token 一致 |
| 视觉任务 `artifact_missing` / `artifact_corrupted` | 本地双进程时检查 `VISION_JOBS_DIR` 与 `VISION_STORAGE_DIR` 是否指向同一目录；artifact 是否被清理 |
| 视频播放 403 | 签名 URL 过期（默认 1 小时）；重新打开任务详情获取新 URL |
| 设备探测/抓帧失败 | 检查运行环境是否有 `ffmpeg`/`ffprobe`，以及设备网段是否在 `DEVICE_ALLOWED_CIDRS` 内 |
| 前端 `npm test` 偶发超时 | 并行执行时个别计时器用例可能抖动；串行 `npm test -- --no-file-parallelism` 更稳定 |

## 9. 测试与性能数据

### 9.1 测试环境

| 项 | 值 |
|---|---|
| 日期 | 2026-12-01 |
| 宿主 | Windows 11（10.0.26300），Docker Desktop Linux 容器，Docker 29.9.3 |
| Python / Node | Python 3.11.7；Node 22.20.0 / npm 10.9.3 |
| 数据库/中间件 | PostgreSQL 16 + pgvector（5433）、Redis 7、RabbitMQ 3.13、Mosquitto 2 |
| LLM | Compose 演示栈 `LLM_MODE=mock`，无真实 API Key |
| 视觉 | `yolo11n.pt`，CPU，`imgsz=640` |

### 9.2 测试结果

| 套件 | 命令 | 结果 |
|---|---|---|
| 后端 | `(cd backend && python -m pytest -q)` | **883 passed, 2 skipped**（约 5 分钟） |
| 后端 e2e | `(cd backend && python -m pytest -q -m e2e)` | 1 个验收用例，验证一次 Supervisor 请求产生 6 条 `agent_runs` / 6 个 agent span 同 Trace |
| edge-agent | `(cd edge-agent && python -m pytest -q)` | **8 passed** |
| vision-service | `(cd vision-service && ./.venv/Scripts/python -m pytest -q)` | **47 passed, 1 skipped** |
| 前端 | `(cd web && npm test)` | **205 passed（24 files）** |
| 前端构建 | `(cd web && npm run build)` | 通过；主包约 1.68MB，Vite 提示 chunk 体积警告 |

说明：

- 后端测试需要可达的 PostgreSQL 测试库与 Redis；Compose 首次初始化会创建 `edgepilot_test`。
- `backend/requirements.txt` 已声明 Pillow（>=10.4）；安装依赖后即可完整收集后端测试和运行 `seed_demo.py`。
- vision-service 的 1 个 skipped 是真实 YOLO11n 推理门控用例；设置 `RUN_REAL_YOLO=1` 且本地有权重/示例视频时才会执行。
- 多租户权限（跨租户 404、viewer 403）、断网 Outbox 补发、视觉任务/事件/删除/触发均有对应集成测试。
- CI 只跑后端且只安装 `requirements.txt`；Pillow 已随 requirements 安装，但 CI 仍未覆盖 vision-service 与 web job。

### 9.3 性能与基准

| 指标 | 本次实测 | 口径 | 限制 |
|---|---:|---|---|
| 事件端到端 p95 | **8.47ms** | 100 条 QoS1 事件，20 条/秒，MQTT publish → `vision_events.received_at` | 事件为 `simulated=true` 的基准数据；不含视觉推理与浏览器 SSE 渲染 |
| 6 Agent 协作 p95（Mock） | **213.30ms** | `POST /agents/{supervisor}/test` 完整响应，20 次，全部 succeeded | `LLM_MODE=mock`；只代表编排与持久化开销，不代表真实大模型延迟 |
| 6 Agent 协作 p95（真实 LLM） | 未测 | 需要 provider API Key 与网络 | 禁止用 Mock 数字替代 |
| 断网 5 分钟事件完整率 | **100.00%，重复 0** | edge-agent 真实 Outbox + broker 不可达分支，2 节点 × 5fps × 300s = 3000 条 | 进程内等效演练，不是物理断网 5 分钟墙钟测试 |
| 视觉单任务示例 | 114 帧 / 838 目标 / 15 事件 / 19.295s | `vtest.avi` 8.1MB、79.5s、`target_samples=120`、CPU | 单任务示例，不是吞吐/并发基准 |

> `docs/eval.md` 记录的 2026-11-26 数据为事件 p95 6.11ms、Mock 6 Agent p95 154.43ms；本次复测为 8.47ms / 213.30ms，差异属于环境抖动。两组数字都只应作为本机参考，不能外推为生产性能。事件端到端耗时 **不等于** 视觉推理耗时；Mock LLM 耗时 **不等于** 真实大模型性能。

复现命令与限制见 [评测报告](./docs/eval.md)。

## 10. 项目限制与 Roadmap

### 10.1 Known Limitations（当前明确未完成/不完整）

**视觉与推理**

- 不支持 RTSP 实时摄像头推理；视觉输入仅为视频文件上传。RTSP 适配器只做设备探测与单帧抓图。
- 不提供 GPU 推理镜像；代码有 `VISION_DEVICE=cuda/auto` 配置，但 Docker 安装 CPU-only torch，GPU 不是可用前提。
- 不做模型训练、微调、优化、导出；不做 Replay/评测闭环、LLM judge、标注平台。
- 没有 Kubernetes 多节点调度；当前是 Docker Compose 单机部署。

**Agent、工具与知识库**

- LLM 自主 tool-calling 未接入；工具只在工作流 `tool` 节点执行；Agent 工具绑定 allowlist 尚未在执行时强制。
- Agent 发布版本快照存在，但实际执行读取活体 `Agent.config`；Prompt 模板版本也未接入 Agent 执行链路。
- 知识库未接入 embedding，向量腿不参与融合；reranker Provider 为空实现，“重排”尚未实际执行。
- `.docx` 解析未实现；中文全文检索在 `simple` 配置下效果有限，实际命中主要来自 trigram 相似度。

**边缘与部署**

- MQTT 下行命令控制面可发布并写审计，但 edge-agent 未注册命令处理器，边缘执行未闭环。
- HTTP/Modbus 设备驱动未实现，仅 RTSP/file/simulated；PR1 没有连接配置 UI，需通过 `PUT /devices/{id}/connections/{protocol}` 配置。
- MQTT 上行固定使用默认租户，边缘链路不是多租户；登录 email 全局查询，跨租户同名 email 有歧义。
- 多租户隔离是应用层 `tenant_id` 过滤，不是数据库 RLS。
- 保留清理是脚本 `scripts/retention.py`，不是 Celery Beat 自动任务。
- 离线包默认不包含 `edgepilot-vision:local` 镜像与权重，需要单独保存/导入。
- compose 已插值 `JWT_SECRET`、`SECRET_ENCRYPTION_KEY`、`VISION_SERVICE_TOKEN`、`GRAFANA_ADMIN_PASSWORD`；其余变量仍需 override 或修改 compose 注入。
- 后端依赖已声明 Pillow；CI 目前只跑后端，未覆盖 vision/web/edge-agent/OmniHarness。
- `/metrics` 无鉴权；`OBS_CAPTURE_MODE=FULL` 下任意已登录用户可读取完整 prompt/工具参数，未做管理员门禁与查看审计。
- 签名视频 URL 的 query string 可能进入 Uvicorn 访问日志；生产需关闭/过滤访问日志。

**前端缺口**

- 「系统设置」`/settings` 仍是占位页；`/observability/settings` 只读，不提供持久化写入。
- Agent 页面只读，不提供创建、编辑、发布、工具绑定 UI。
- 视觉上传页 zones 只有原始 JSON 文本域，没有多边形编辑器；前端允许 `.flv/.wmv`，后端白名单不包含这两种后缀。
- 任务详情不展示 Agent output 内容；事件列表只加载第一页 20 条；事件级研判、手动 trigger 的 API 已存在但前端未接按钮。
- 没有 Playwright/Cypress 浏览器 e2e；Web 测试为 Vitest 组件/单元测试。

### 10.2 Roadmap（建议顺序）

1. **工程门禁**：补 vision-service 与 web 的 CI job；修复 compose 环境变量注入；收紧 `/metrics` 与 FULL 观测权限。
2. **视觉闭环**：RTSP 拉流与实时抽帧、GPU 镜像、任务失败自动重试与更细的帧级进度。
3. **Agent 能力**：LLM tool-calling、Agent 工具绑定强制执行、发布版本快照实际生效、Prompt 版本接入执行。
4. **知识库**：接入真实 embedding 与 reranker，补齐 `.docx` 解析与向量检索评测。
5. **边缘闭环**：edge-agent 注册下行命令处理器，补齐 HTTP/Modbus 驱动与连接配置 UI。
6. **规模化**：Kubernetes 多节点调度、并发工作流压测、Replay/评测闭环。

## 11. 安全与许可证

### 11.1 认证、权限与租户

- **JWT**：access token 默认 15 分钟，refresh token 默认 7 天；登出把 access 的 `jti` 写入 Redis denylist；可选携带 `refresh_token` 时同时吊销，旧客户端不传时 refresh 仍有效至自然过期。
- **RBAC**：`admin` / `operator` / `viewer` 三角色；用户管理、Agent 写/发布/试跑、工作流发布、视觉删除等仅 admin，运行触发/审批为 operator/admin，viewer 只读。
- **租户隔离**：所有业务查询带 `tenant_id`，跨租户读取返回 404；当前是应用层过滤，没有数据库 RLS。
- **口令**：Argon2 哈希；`seed_users.py` 强制 `SEED_PASSWORD`，不在仓库写死密码。
- **审计**：登录、用户、工作流发布/运行/审批/超时、知识库、节点命令、设备探测、视觉清理等写审计；Agent 发布/更新当前未写审计。

### 11.2 密钥、日志与观测数据

- 模型 provider 的 API Key 只存 `api_key_enc`（Fernet），API 响应与日志不回显明文；生产必须提供 `SECRET_ENCRYPTION_KEY`。
- 观测采集模式：`OFF` / `METADATA` / `REDACTED` / `FULL`。生产默认 `REDACTED`；脱敏作用于观测记录与 Prompt 执行记录，不是全局应用日志过滤器。
- provider 未返回 token/成本时标记“不可用”，绝不估算。
- 客户端不直连数据库；所有业务访问经 `/api/v1`。

### 11.3 视频与文件访问

- 视频播放使用 HMAC-SHA256 签名 URL，绑定租户、任务、视频文件 SHA 与过期时间；支持 HTTP Range，过期/篡改统一 403。
- 事件快照接口需要登录；无快照、越界、文件不存在统一 404，不伪造占位图。
- 视觉任务删除仅 admin，删除视频/artifact/快照并写审计；运行中任务需先取消。

### 11.4 离线部署注意事项

- 生产必须覆盖 `JWT_SECRET`、`POSTGRES_PASSWORD`、`SECRET_ENCRYPTION_KEY`、`GRAFANA_ADMIN_PASSWORD`；示例值仅用于本地。
- compose 已插值 `JWT_SECRET`、`SECRET_ENCRYPTION_KEY`、`VISION_SERVICE_TOKEN`、`GRAFANA_ADMIN_PASSWORD`；其余变量仍需通过 override 或修改 compose 注入。
- MQTT 默认匿名仅适合本地；生产需启用认证/TLS，并限制 1883 暴露范围。
- Vision 端口默认只绑定 `127.0.0.1:8001`；局域网调试时再放开，并启用 `X-Vision-Token`。
- 签名视频 URL 可能进入访问日志；生产应关闭/过滤 Uvicorn access log 或改为 Header 鉴权。
- `/metrics` 当前无鉴权；生产应在反向代理层限制来源或增加鉴权。
- 离线包默认不包含 vision 镜像与权重，需单独携带并校验 SHA。

### 11.5 许可证

- **Ultralytics YOLO11n**：**AGPL-3.0**。商业部署前应评估 AGPL 合规义务（包括对外提供网络服务时的源码开放要求），或向 Ultralytics 取得适用的商业授权。本 README 不构成法律意见。
- 仓库当前**没有根目录 `LICENSE` 文件**；各第三方组件遵循其自身许可证。对外分发前请补齐项目许可证声明与第三方 notices。

## 12. 文档索引

| 文档 | 内容 |
|---|---|
| [architecture.md](./docs/architecture.md) | 组件、分层、数据流、跨进程追踪、部署形态 |
| [er.md](./docs/er.md) | 数据表、约束/索引、迁移链、保留策略 |
| [api.md](./docs/api.md) | 全部 `/api/v1` 路由、权限、信封、错误码 |
| [runbook.md](./docs/runbook.md) | 启停、迁移、seed、日志、备份、故障排查 |
| [demo-script.md](./docs/demo-script.md) | 10–15 分钟演示流程与讲解边界 |
| [offline-install.md](./docs/offline-install.md) | 离线包生成、校验、导入、升级/回滚 |
| [eval.md](./docs/eval.md) | 指标实测、质量门禁、未测边界（部分测试数字早于当前 HEAD） |
| [vision spec](./docs/specs/2026-11-26-edgepilot-vision-spec.md) | 视觉中心规格与验收细节 |
| [vision delivery](./docs/specs/2026-11-26-edgepilot-vision-delivery.md) | 视觉交付说明与边界 |
| [docs/plans](./docs/plans) / [docs/specs](./docs/specs) | 需求、设计与实施计划 |
