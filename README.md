<div align="center">

# EdgePilot

**面向工业视觉与边缘计算的 AI Agent 编排与可观测平台**

[中文](./README.md) · [English](./README.en.md) · [GitHub About 文案](.github/ABOUT.md)

</div>

---

## 项目简介

EdgePilot 是一个可离线部署的边缘智能运维平台，把「边缘设备接入 → 视觉识别 → 事件产生 → 多 Agent 协作研判 → 人工审批 → 报告产出」做成一条能跑通、能追溯的完整链路。

它不是又一个 Agent 演示玩具。平台里跑的是**真实推理**：上传视频后由 YOLO11n 做检测，目标框与置信度来自模型输出；每一步执行都产出 Trace/Span，可以在页面上逐层展开看到耗时、token、工具调用与检索记录。推理服务不可达时接口明确报错，**不用 Mock 检测结果兜底**。

典型用途是让运维团队在一个控制台里回答三个问题：设备还在不在线、这次告警到底是不是真的、Agent 的处理过程有没有偏离预期。

**它适合谁**：需要把 AI 能力落到工业现场、又要求数据不出内网、每一步可审计的团队。

> 关键词：边缘计算 · 工业视觉 · AI Agent 编排 · 多智能体协作 · 可观测性 · Trace/Span · LLMOps · YOLO11n · 离线部署

## 核心能力

- **真实视觉推理** — 预训练 YOLO11n 检测，任务进度可查，播放器叠加目标框，事件自动生成
- **六类 Agent 协作** — 调度 / 设备 / 视觉 / 诊断 / 运维 / 报告，按角色配置与版本发布
- **工作流编排** — DSL 校验、草稿与不可变发布版本、条件 / 审批 / 结束节点、审批恢复
- **全链路可观测** — Trace/Span 树、10 个 Inspector Tab、LLM 与工具与 RAG 的 token、耗时、成本
- **边缘接入** — 节点心跳与离线扫描、MQTT 下行命令、断网 SQLite outbox 补发
- **知识库检索** — 文档分块入库、字面与向量混合检索（向量腿可选接入）
- **多租户与审计** — admin/operator/viewer 三角色、JWT 刷新、跨租户隔离、审计日志
- **离线优先** — 镜像、离线包与数据保留策略齐备，不依赖外网

## 界面预览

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

## 5 分钟跑通

前置：Docker Desktop（Linux 容器）、Python 3.11、Node.js 22 + npm。

```bash
# 1) 启动基础服务并迁移
cp -n docker/compose/.env.example docker/compose/.env
docker compose -f docker/compose/docker-compose.yml --profile app up -d \
  postgres redis rabbitmq mosquitto
docker compose -f docker/compose/docker-compose.yml --profile app run --rm api \
  alembic upgrade head
docker compose -f docker/compose/docker-compose.yml --profile app up -d --build

# 2) 初始化演示账号与数据（幂等）
export SEED_PASSWORD='edgepilot-demo'
python backend/scripts/seed_users.py
python backend/scripts/seed_demo.py
python backend/scripts/seed_workflow_demo.py --run

# 3) 启动前端
cd web && npm ci && npm run dev
```

打开 <http://127.0.0.1:5173>，使用 `admin@edgepilot.local` / `edgepilot-demo` 登录。
API 文档在 <http://127.0.0.1:8000/docs>。

首次 `npm ci` 与镜像构建会超过 5 分钟；已缓存依赖时按上述步骤可直接跑通。
Windows Git Bash 下若 `make` 不可用，使用上面的 compose 命令即可。

### 快速验证

| 想看的 | 去哪看 |
|---|---|
| 平台整体数据 | **概览** — Agent、工作流、运行、事件、节点、设备的实时汇总 |
| Agent 协作链路 | **运行追踪** — 节点时间线、审批与报告输出 |
| 单次执行细节 | **AI Observability → Trace 查询** — span 树与 10 个 Inspector Tab |
| 真实视觉推理 | **视频识别** — 上传视频看检测框与事件生成 |
| 事件与检索 | **事件中心** / **知识库** — 事件筛选与分块检索 |

## 功能范围

| 领域 | 已交付 |
|---|---|
| 平台底座 | FastAPI 模块化单体、Celery worker/beat、Postgres+pgvector、Redis、RabbitMQ、Mosquitto |
| 多租户与权限 | admin/operator/viewer、JWT + refresh、租户隔离（跨租户 404）、审计日志 |
| 边缘接入 | 节点注册/5s 心跳/离线扫描、设备、事件、MQTT 下行命令、SQLite outbox 断网补发 |
| Agent | Supervisor + device/vision/diagnosis/operations/report 六类角色、发布版本、试跑 |
| 工作流 | DSL 校验、草稿/发布不可变版本、条件/审批/结束节点、Celery 执行与审批恢复 |
| 知识库 | 文档解析/分块、pgvector + 全文/trigram 混合检索、重排 |
| 可观测 | Trace/Span/Event、SSE、10 个 Inspector Tab、8 个观测页面、Analytics SQL 聚合 |
| 视觉识别 | 预训练 YOLO11n 真实推理、任务进度、签名视频播放 + 目标框、事件生成、工作流/Agent 研判联动、模型许可登记 |
| LLM/工具/RAG 观测 | token/耗时/成本（缺失即不可用）、工具权限/重试/错误、检索记录、LangGraph 回调 |
| Prompt | 模板/不可变版本、发布/回滚、Playground、版本对比、执行记录 |
| 运维 | Prometheus `/metrics`、Grafana 看板（observability profile）、保留清理、离线包 |
| 安全 | 密钥 Fernet 加密、日志脱敏、采集模式 OFF/METADATA/REDACTED/FULL、观测故障隔离 |

## 视觉识别（Vision Center）

**模块定位**：把「上传视频 → 真实 YOLO11n 推理 → 播放器叠加目标框 → 事件/任务查询 → 工作流或 Agent 研判」做成一条可在本地或单机离线环境运行的闭环。后端只保存任务汇总、结果指针与事件；帧级结果在 artifact JSON 中，视频文件在共享存储卷中，均不入库。命中 person 的帧另写 `evidence/frame-XXXXXXXX.jpg` 作为事件快照（单任务上限 200 张），事件行只保存相对路径。

**真实推理边界**：

- 只使用 Ultralytics 预训练 `yolo11n` 权重做检测；**不做训练、微调、优化、导出**，默认 CPU 推理，GPU 不是运行前提。
- 框与置信度来自真实推理；推理服务不可达、权重缺失或结果文件损坏时，请求明确失败（如 `vision_service_unavailable`、`artifact_corrupted`）或模型报 `degraded`/`model_unavailable`，**不使用 Mock 检测结果兜底**。
- Mock 输出（例如 Mock LLM 研判文本）不计入视觉识别验收；视觉验收以真实视频的真实检测结果为准。

**本地启动（两个进程）**：

```bash
# 1) 权重（首次；不提交仓库）与演示视频
cd vision-service && python scripts/fetch_model.py && cd ..
python backend/scripts/fetch_vision_sample.py

# 2) 推理服务
cd vision-service
python -m uvicorn app.main:app --host 127.0.0.1 --port 8001   # /health 应返回 ok
# 另开终端，backend 以 VISION_SERVICE_URL=http://127.0.0.1:8001 启动

# 3) 登记模型元数据（幂等）
cd backend && python scripts/seed_vision_demo.py
```

**Docker 启动（`--profile vision`）**：

```bash
docker compose -f docker/compose/docker-compose.yml \
  --profile app --profile vision up -d --build

# 权重不在镜像内：复制进运行中的容器后必须 reload，/health 才会 ready
docker compose -f docker/compose/docker-compose.yml cp \
  vision-service/weights/yolo11n.pt vision:/app/weights/yolo11n.pt
curl -X POST -H "X-Vision-Token: $VISION_SERVICE_TOKEN" \
  http://127.0.0.1:8001/v1/models/reload
```

推理服务仅监听 `127.0.0.1:8001`；`api` 不依赖 `vision`，未启动时 `/vision/*` 返回明确的不可用/降级结果，其它模块不受影响。

**许可与商业使用**：模型为 **AGPL-3.0**。两条授权路径：(1) 遵守 AGPL-3.0 义务；(2) 购买 Ultralytics Enterprise License。**不默认授予商业使用权限**：闭源商用、对外提供网络服务或分发前，请自行评估并取得授权。模型页 `/vision/models` 与 `vision_models.commercial_use_notice` 固定展示同一提示。

规格与验收细节见 [Vision spec](./docs/specs/2026-11-26-edgepilot-vision-spec.md)；交付说明见 [Vision delivery](./docs/specs/2026-11-26-edgepilot-vision-delivery.md)。

## 架构

```mermaid
flowchart LR
    Edge[edge-agent] --> MQTT[(Mosquitto)]
    MQTT --> API[FastAPI :8000]
    API --> PG[(Postgres :5433)]
    API --> Redis[(Redis)]
    API --> MQ[(RabbitMQ)]
    MQ --> Worker[Celery worker]
    Web[Vue 3] --> API
    Prom[Prometheus] --> API
    Grafana --> Prom
```

- 分层：`api → services → repositories → models`；路由不直接写 SQL。
- 观测链路：`Tracer.emit → 脱敏 → EventCollector 批量 → BatchWriter`；写库失败只告警，不影响业务返回。
- `trace_id` 为 W3C 32 位十六进制，`span_id` 为 16 位；ID 只做关联，页面展示的是实际执行时间与内容。

详见 [架构说明](./docs/architecture.md) 与 [数据模型](./docs/er.md)。

## 测试

```bash
cd backend && REDIS_URL=redis://localhost:6379/0 python -m pytest -q   # 882 passed, 1 skipped
cd edge-agent && python -m pytest -q       # 8 passed
cd web && npm test                          # 200 passed（24 files）
cd web && npm run build                    # 类型检查 + 产物
```

> 后端用例需要可达的 Redis，未设置 `REDIS_URL` 时默认连 6379；若本机把 Redis 发布到其他端口
> （例如端口冲突时），按实际映射设置 `REDIS_URL`。
> 前端 `npm test` 在并行执行时，个别依赖计时器的用例可能抖动；串行执行（`--no-file-parallelism`）稳定通过。

交付指标（实测，Mock 与真实 LLM 分开标注）：

| 指标 | 实测 | 目标 |
|---|---|---|
| 事件端到端 p95 | 6.11ms | < 1.5s |
| 6 Agent 协作 p95（Mock） | 154.43ms | < 3s |
| 6 Agent 协作 p95（真实 LLM） | 未测（无 Key） | < 25s |
| 断网 5 分钟事件完整率 | 100%，重复 0 | 100%，重复 0 |

复现命令与限制见 [评测报告](./docs/eval.md)。

## 文档

| 文档 | 内容 |
|---|---|
| [architecture.md](./docs/architecture.md) | 组件、分层、数据流、跨进程追踪、部署形态 |
| [er.md](./docs/er.md) | 数据表、约束/索引、迁移链、保留策略 |
| [api.md](./docs/api.md) | 全部 `/api/v1` 路由、权限、信封、错误码 |
| [runbook.md](./docs/runbook.md) | 启停、迁移、seed、日志、备份、故障排查 |
| [demo-script.md](./docs/demo-script.md) | 10–15 分钟演示流程与讲解边界 |
| [offline-install.md](./docs/offline-install.md) | 离线包生成、校验、导入、升级/回滚 |
| [eval.md](./docs/eval.md) | 指标实测、质量门禁、未测边界 |
| [docs/plans](./docs/plans) / [docs/specs](./docs/specs) | 需求、设计与实施计划 |

## 配置与安全

- 生产必须覆盖 `JWT_SECRET`、`POSTGRES_PASSWORD`、`SECRET_ENCRYPTION_KEY`、`GRAFANA_ADMIN_PASSWORD`；示例值仅用于本地。
- 模型密钥只存 `api_key_enc`（Fernet），API 响应与日志不回显明文。
- 生产默认 `OBS_CAPTURE_MODE=REDACTED`；查看完整 prompt/工具参数需管理员权限且写审计。
- provider 未返回 token/成本时标记「不可用」，绝不估算。
- 客户端不直连数据库；所有访问经 `/api/v1`。
- MQTT 默认匿名仅适合本地；生产需启用认证/TLS。

## 已知边界

- 不做 Replay 与评测闭环（实验管理、LLM judge、标注）。
- 视觉只做预训练 YOLO11n 推理；不做模型训练/微调/优化/导出、GPU torch、K8s 多节点调度。
- 视觉事件快照来自 vision-service 的 evidence JPEG（person ≥ 0.6、单任务上限 200 张）；`GET /events/{id}/snapshot` 对视频上传事件按 `VISION_STORAGE_DIR` 解析，作业目录清理后返回 404，不伪造占位图。
- 视觉任务在结果入库时补记一条 `source=vision_task` Trace（upload/inference/events/trigger 四段），`vision_tasks.trace_id` 落库；工作流与 Agent 仍是独立 Trace，用链接串联。
- `DELETE /vision/tasks/{uid}`（admin）删除视频、artifact 与截图，保留任务摘要并写审计 `vision.cleanup`；运行中的任务需先取消，批量清理仍走 `scripts/vision_cleanup.py`。
- API 状态值 `running` 等价于需求文档中的 `processing`（不改库值）；后端、推理服务与上传页默认置信度均为 0.6（滑杆范围 0.05–0.95），可下调查看低分框。
- 前端已接入视觉快照、视觉 Trace、帧 JSON 与任务删除：事件中心抽屉和任务详情事件列表展示快照图片（无快照/已清理/无权限有明确文案），事件列表列只显示「有/无」；任务详情可跳转视觉 Trace、查看当前帧 JSON，并支持 `?frame=&t=` 深链定位；Records 与详情页的删除按钮仅 admin 可见，记录页展示失败原因与处理耗时。不做事件列表内联缩略图、目标级裁剪或下载。
- 前端仅「系统设置」仍为占位页；概览、Agent 管理、节点、设备、事件中心、知识库均已接入真实接口。
- 知识库当前未接入 embedding，向量腿不参与融合；中文全文检索在 `simple` 配置下不生效，实际命中来自 trigram 相似度。
- 大数据量下的 Trace 首屏/导出优化、运行级实时事件、证据 Markdown 自动定位留待后续迭代。
- 平台侧适配层要求平台能直连设备网络：当前仅 RTSP（视频），HTTP/Modbus 计划在 PR3；不能穿透时需把适配层下沉到边缘（不在本 PR）。
- 探测与抓帧依赖运行环境内的 ffmpeg/ffprobe：缺失时 `POST /devices/{id}/probe` 返回 `data.error_code = codec_unsupported`，`POST /devices/{id}/capture` 返回 `capture_failed`。
- PR1 没有连接配置 UI，连接通过 `PUT /devices/{id}/connections/{protocol}` 配置。
