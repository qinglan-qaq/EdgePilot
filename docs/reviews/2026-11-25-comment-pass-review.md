# EdgePilot 注释与流程文档批次审批报告

| 项目 | 内容 |
|---|---|
| 评审方式 | addy-review（正确性 / 可读性 / 架构 / 安全 / 性能） |
| 评审范围 | `203e11f..d5a0bd1`，共 6 个提交 |
| 评审对象 | 33 个文件，+1782 / -44 行 |
| 当前工作树 | `d5a0bd1`；已跟踪文件无未提交修改 |
| 评审日期 | 2026-11-25 |
| 最终结论 | **Verdict: Request changes** |

## 0. 审批摘要

这批提交的目标是“给关键流程补注释、补前端视角的使用说明”，不改变运行行为。实际变更也符合这个目标：

- 33 个文件中没有测试文件；
- 所有被删除的代码行都是旧注释或旧 docstring，没有删除可执行逻辑；
- 新增内容全部是 Python docstring、行内注释、TypeScript JSDoc、Vue 注释和 `docs/user-flows.md`；
- Python 文件全部通过 `py_compile`；同一工作树的既有测试为后端 481 passed、edge 8 passed、前端 84 passed 且 build 成功。

但“逐项确保无误”没有完全做到。逐文件对照当前实现后，确认有 9 处注释/文档与代码不一致，其中 3 处不是单纯措辞问题，而是新注释把当前并未完整实现的行为写成了既有保证：

1. **跨进程恢复采集模式**：注释说 worker 仍按原采集模式落库，实际 `_restore_context` 完全忽略 `capture_mode`，worker 使用自己进程的配置。这是安全相关的不实保证。
2. **pending 运行自动重投**：注释和文档说 scheduler 会兜底扫描 pending，实际 `find_stale_runs` 只扫描 `running`。broker 故障或 Celery 关闭时，pending 运行会一直停住。
3. **RunDetail 路由切换保护**：注释说 `stateVersion` 能识别路由切换，实际有效 id 切换时 watcher 不递增版本号，旧轮询仍可能短暂覆盖新路由的数据。

因此本批文档不能直接放行。建议先修正下面 9 项，再重新提交审批；其中第 1、2 项需要先决定是“修代码”还是“改文案”，第 3 项建议直接补上路由 id 校验。

## 1. 发现（按影响排序）

### Critical: 注释声称跨进程沿用采集模式，但恢复链路没有实现

**位置**

- `backend/app/observability/propagation.py:200`（新增注释：租户与采集模式一并带上，跨进程后仍按原租户与原模式落库）
- `backend/app/observability/propagation.py:238-245`（`TraceContext` 确实带上了 `capture_mode`）
- `backend/app/observability/propagation.py:369-378`（恢复时构造 `RemoteTrace`，没有传 `capture_mode`）
- `backend/app/observability/propagation.py:338-346`（`RemoteTrace` 根本没有 `capture_mode` 字段）
- `backend/app/observability/tracer.py:46`（`Tracer.emit` 使用 `self.capture_mode`，即当前进程配置）

**证据**

`_restore_context` 只恢复了 trace_id、root_span_id、tenant_id、name、source：

```python
remote_trace = RemoteTrace(
    trace_id=ctx.trace_id,
    root_span_id=ctx.root_span_id or "",
    tenant_id=ctx.tenant_id,
    name=ctx.name,
    source=ctx.source,
)
```

全仓检索 `capture_mode` 后，除了 `TraceContext` 的序列化/反序列化，没有任何恢复路径把它应用到 `RemoteTrace` 或 `Tracer.emit`。worker 真正脱敏时读取的是 worker 进程的 `OBS_CAPTURE_MODE`。

**影响**

- 正常情况下 API 与 worker 使用同一份环境变量，所以行为看起来一致；
- 一旦两个进程配置不同，例如 API 为 `REDACTED`、worker 为 `FULL`，worker 会把本应按 `REDACTED` 处理的内容按 `FULL` 落库；
- 新注释会让读者误以为“原 trace 的采集模式在跨进程后仍被强制沿用”，从而高估安全边界。这与“FULL 只在明确授权时使用”的约束相冲突。

**建议**

二选一，不能保留现状：

1. **优先修代码**：在 `RemoteTrace` 或独立 contextvar 中保存 `ctx.capture_mode`，`Tracer.emit` 解析模式时优先使用当前 trace 携带的模式，并补一个跨进程测试（payload 模式与 worker 配置不同，断言以 payload 为准）。
2. **如果产品决定采集模式只由进程配置决定**：删除 payload 中未消费的 `capture_mode`，并把注释改成“worker 使用自身进程的采集模式”，同时在使用流程文档里明确这一点。

> 说明：这个代码缺口不是本批注释引入的，但本批新增注释把它写成了已实现的保证，因此不能带着这句话放行。

---

### pending 运行不会被 scheduler 自动重投，注释与文档的“扫描兜底”不成立

**位置**

- `backend/app/services/run_service.py:223`（“运行仍保持 pending 可被重新投递”）
- `backend/app/tasks/workflow_tasks.py:43`（“调用方保持 pending 由扫描兜底”）
- `backend/app/services/run_service.py:620`（`find_stale_runs` 只筛 `status == "running"`）
- `docs/user-flows.md:250`（“run 保持 pending 可重新投递”）
- `docs/user-flows.md:281`（“scheduler 周期扫描非终态且心跳过期的运行并重新投递”）
- `docs/user-flows.md:836`（排错表：“试跑一直 pending …… scheduler 是否重投”）

**证据**

`find_stale_runs` 的查询条件只有：

```python
.where(WorkflowRun.status == "running")
```

beat 中注册的兜底任务 `workflow.requeue_stale_runs` 调用的就是 `find_stale_runs`；全仓没有第二个扫描 pending 的任务。`create` 里 `enqueue_workflow_run(run.id)` 的返回值也没有被处理。

**影响**

- broker 暂时不可用、或 `celery_enabled=false` 时，创建接口仍返回 200，运行保持 `pending`；
- 因为没有 pending 扫描，它会一直 pending，直到人工重新投递或另行修复；
- 文档把“人工可重投”写成了“scheduler 自动兜底”，排错表还会引导用户去等 scheduler，掩盖真实故障。

**建议**

二选一：

1. **修代码**：让 stale 扫描同时覆盖超过宽限期的 `pending`（例如创建超过 60 秒仍为 pending），并保留现有 running 逻辑；补一个“broker 失败后下一轮扫描可重新入队”的测试。
2. **改文档**：明确 pending 不会自动重投，broker/Celery 故障需要人工处理；同时把 `run_service.create` 和 `enqueue_workflow_run` 的两处“扫描兜底”改成真实行为。

---

### LangGraph 回调并不写入 llm_calls / tool_calls，注释把数据来源记错了

**位置**

- `backend/app/observability/callback/langgraph_cb.py:122-123`（“llm → llm span + llm_calls，tool → tool span + tool_calls”）

**证据**

`langgraph_cb.py` 中没有 `record_llm_call` 或 `record_tool_call` 调用。`_start_llm` 只负责打开或复用 span、写入模型名和 prompt 数量；`_start_tool` 只负责打开或复用 span、写入工具名和入参。真正的 `llm_calls` / `tool_calls` 由 `LLMClient` / `ToolRegistry` 在业务侧写入当前 span，回调只是把 span 挂到正确的父子关系上。

**影响**

- 读者会以为“接入 LangGraphCallback 就能得到 llm_calls/tool_calls”，从而误判分析页数据来源；
- 排查“为什么 llm_calls 为空”时会检查错层。

**建议**

把这两行改成类似：

```text
chain → workflow/node span；llm/tool → 对应类型的 span（业务侧已有同类型
span 时复用）。llm_calls / tool_calls 由 LLMClient / ToolRegistry 写入当前
span，本回调不直接生成子记录。
```

---

### Nit: 空审批意见仍会写入空字符串

**位置**

- `backend/app/services/run_service.py:381`（“空字符串不会写入审批记录”）
- `backend/app/services/run_service.py:441`（`decided["comment"] = comment`，无条件赋值）
- `docs/user-flows.md:324`（“空意见不写空白字符串”）
- `web/src/views/RunDetail.vue:245`（前端把输入框内容原样传给 `approveRun`）

**证据**

后端没有对 `comment` 做 `strip()` 或“空值不写”的判断；`ApprovalDecisionIn.comment` 允许空字符串；前端也没有把空串转成 `undefined`。因此 `{"comment": ""}` 会被原样写进 `node.approval`。

**影响**

- 审批记录里出现 `comment: ""`，与文档描述不一致；
- 不影响主流程，但会让“审批意见是否填写”的判断多一种空值形态。

**建议**

在写 `decided` 前做 `comment = (comment or "").strip()`，只有非空才写入；或者把文档改成“允许空字符串”。如果选择修代码，补一个空意见的断言。

---

### Nit: Collector 的“重试 3 次”实为 3 次尝试（2 次重试）

**位置**

- `backend/app/observability/collector.py:22`（“写入失败重试 3 次”）
- `backend/app/observability/collector.py:142-156`（`for attempt in range(3)`，`attempt == 2` 时丢弃）
- `docs/user-flows.md:396`（流程图“重试 3 次”）

**证据**

循环只有 3 次：

- 第 1 次是首次写入；
- 第 2、3 次才是重试；
- 第 3 次失败后直接丢弃，不再等待。

`retry_delays` 默认 `(0.2, 1.0)`，也正好对应两次重试的等待。

**影响**

运维会按“首次 + 3 次重试 = 4 次尝试”理解，实际是 3 次尝试。对排障和容量评估有轻微误导。

**建议**

统一改成“最多尝试 3 次（首次 + 2 次重试）”，或“失败重试 2 次”。同时更新 `docs/user-flows.md:396`。

---

### Nit: Writer 的 upsert 理由不是“open/close 都可能先到”

**位置**

- `backend/app/observability/writer.py:262`（“span.open 与 span.close 都可能先到，因此用 upsert”）

**证据**

同一 span 的 `span.open` 与 `span.close` 由同一调用线程按顺序 emit，collector 是单消费者 FIFO，batch writer 也是单循环顺序写入，因此正常路径不会出现 close 早于 open。真正需要 upsert 的原因是 `span.open` 可能因为队列满被丢弃，导致 close 单独到达；也可能是 open 先落库、close 后到时需要更新。

**影响**

注释把 upsert 的必要性归因于不存在的乱序场景，后续维护者可能据此做出错误的并发假设。

**建议**

改成“span.open 可能因队列丢弃而缺失，close 也可能晚于 open 到达，因此不能假设 open 一定存在”，或直接写“open/close 任意顺序或缺失都要能落库”。

---

### Nit: 使用流程文档把 Trace 查询接口写成了 POST

**位置**

- `docs/user-flows.md:853`（`POST /observability/traces/{id}/...`）

**证据**

`backend/app/observability/api/traces.py` 中 trace 详情、tree、spans、events、stream、span 详情全部是 `@router.get`，没有 POST。

**影响**

读者按文档发 POST 会收到 405，增加无效排障。

**建议**

改成 `GET /observability/traces/{id}/...`，并保持与上一行 `GET /runs/{id}` 的方法一致。

---

### Nit: “所有接口均需 Bearer 令牌”不成立

**位置**

- `docs/user-flows.md:864`

**证据**

- `POST /auth/login` 无鉴权依赖；
- `POST /auth/refresh` 无鉴权依赖；
- `GET /api/v1/ping` 无鉴权依赖；
- `POST /auth/logout` 和 `GET /auth/me` 才需要令牌。

**影响**

读者会误以为登录/刷新也要先带 Bearer，和实际接入方式冲突。

**建议**

改成“除 `/auth/login`、`/auth/refresh`、`/api/v1/ping` 外，均需 Bearer 令牌”。

### Nit: RunDetail 的 stateVersion 未覆盖“有效 id 路由切换”这一场景

**位置**

- `web/src/views/RunDetail.vue:199`（注释：“用 stateVersion 识别……路由切换”）
- `web/src/views/RunDetail.vue:202-219`（`poll` 捕获 `id` 后只比较 `stateVersion`，没有比较当前 `runId`）
- `web/src/views/RunDetail.vue:334-343`（有效 id 的 watcher 只清空选中节点并调用 `load()`，没有递增 `stateVersion`）

**证据**

`watch(runId, ...)` 只在 `id === null` 时递增 `stateVersion`；从 `/runs/1` 切到 `/runs/2` 时不会递增。`load()` 用 `loadToken` 保护自己的响应，但 `poll()` 没有使用 `loadToken`，也没有在 `await getRun(id)` 后检查 `id !== runId.value`。因此旧的轮询可能在新的 `load()` 完成前返回并 `applyRun`，短暂把上一条运行的数据画到新路由上；新加载完成后才会纠正。

**影响**

- 不影响后端数据，也不会长期显示错误结果；
- 但注释声称 `stateVersion` 能识别路由切换，实际存在一个短暂的旧数据覆盖窗口。

**建议**

在 `watch(runId)` 的有效 id 分支里先 `stateVersion += 1` 再 `load()`，或在 `poll` 的响应处理里增加 `if (id !== runId.value) return`。如果补测试，覆盖“旧 poll 在途时切换 runId”的场景。

---

## 2. 逐项核对

图例：✅ 与当前代码一致；⚠️ 部分不一致，见对应发现；❌ 不成立。

### 2.1 后端注释

| 文件 | 核对内容 | 结论 | 证据/备注 |
|---|---|---|---|
| `backend/app/observability/api/prompts.py` | 预览不写执行记录、真实执行角色、渲染失败返回 200 + `response=None`、LLM 错误仍 200 | ✅ | 预览分支在 `:246-248`；角色校验在 `:250-251`；渲染失败在 `:253-263`；`llm_error` 在 `:291` |
| `backend/app/observability/callback/langgraph_cb.py` | chain/llm/tool span 映射、异常隔离、interrupt/resume 事件 | ⚠️ | span 映射和异常隔离成立；`llm_calls` / `tool_calls` 归因错误，见发现 3 |
| `backend/app/observability/capture.py` | 非法配置回退 REDACTED、全局 OFF 硬开关、降级压到 METADATA | ✅ | `resolve_mode` 的 `:21-28` |
| `backend/app/observability/collector.py` | 非阻塞入队、批量攒批、重试与降级、恢复退出 | ⚠️ | 其余成立；“重试 3 次”措辞不准，见发现 5 |
| `backend/app/observability/prompt/version_manager.py` | 发布/回滚只改 `active_version`、不写版本内容、租户校验 | ✅ | `publish` 在 `:194-208`；`rollback` 直接复用 `publish` |
| `backend/app/observability/propagation.py` | Trace ID 校验、同 trace parent、租户与采集模式跨进程 | ❌ | ID/parent/租户成立；采集模式没有恢复，见发现 1 |
| `backend/app/observability/redaction.py` | FULL 原样、METADATA 清 BODY_FIELDS、REDACTED 递归脱敏、ID/计数保留 | ✅ | `redact_record` 与 `_scrub` 的实现一致 |
| `backend/app/observability/services/analytics_service.py` | 默认 24h、UTC、72h 分桶阈值 | ✅ | `DEFAULT_WINDOW` / `HOURLY_BUCKET_MAX`，`resolve_window` 在 `:94-101` |
| `backend/app/observability/services/trace_service.py` | span 树、orphan、兄弟排序 | ✅ | `build_tree` 在 `:44-59` |
| `backend/app/observability/span.py` | 只能结束一次、close 携带子记录、恢复父上下文 | ✅ | `SpanHandle.finish` / `TraceHandle.close` 与描述一致 |
| `backend/app/observability/sse.py` | Last-Event-ID 补发、Redis 订阅、15s 心跳、trace.close 收尾 | ✅ | `stream_trace_events` 在 `:54-124`；`HEARTBEAT_SECONDS = 15` |
| `backend/app/observability/tracer.py` | emit 丢包/降级、trace/span ID 长度、根 span 立即 open | ✅ | `_hex32` / `_hex16`；`start_trace` 在 `:88-134`；但采集模式消费见发现 1 |
| `backend/app/observability/writer.py` | 单事务、级联子记录、提交后推 Redis、聚合统计 | ⚠️ | 其余成立；upsert 理由不准，见发现 6 |
| `backend/app/services/auth_service.py` | 同错误防枚举、登录后设租户、审计失败不影响登录、refresh 校验类型/jti/数据库角色 | ✅ | `login` 在 `:53-63`；`refresh` 在 `:82-104`；`AuditService.write` 吞异常 |
| `backend/app/services/run_service.py` | create 的发布版本校验/同一事务/pending 兜底；decide 的锁顺序/审批人/空意见；cancel 的状态与收口 | ⚠️ | 其余成立；pending 兜底见发现 2，空意见见发现 4 |
| `backend/app/tasks/workflow_tasks.py` | Celery 关闭返回 False、注入 `__trace__`、运行不存在不建 trace | ⚠️ | 其余成立；pending“扫描兜底”见发现 2 |
| `backend/app/tools/registry.py` | 统一 tool span、权限/输入/输出校验、重试、成功后才审计 | ✅ | `execute` / `_execute_inner` 在 `:203-312`；审计在 `:307` |
| `backend/app/workflow/engine.py` | 加锁读取、租户/上下文恢复、终态幂等、pending→running、审批挂起、重试/取消 | ✅ | `run` 在 `:180-230`；`_run_inner` 在 `:254-337`；`_execute_approval` 在 `:860-905` |

### 2.2 前端注释

| 文件 | 核对内容 | 结论 | 证据/备注 |
|---|---|---|---|
| `web/src/api/http.ts` | 解包 `code === 0`、非信封透传、单飞刷新、二次 401 不再刷新 | ✅ | `unwrapResponse` 在 `:182-193`；刷新分支在 `:212+` |
| `web/src/layouts/AppLayout.vue` | logout 清本地、`loggingOut` 防重复 | ✅ | `handleLogout` 与注释一致 |
| `web/src/router/index.ts` | bootstrap、/login 重定向、redirect、403 | ✅ | `beforeEach` 的分支顺序与注释一致 |
| `web/src/stores/auth.ts` | fetchMe 读最新 token、login 回滚、bootstrap 共享 Promise、logout 尽力通知 | ✅ | 四个方法的注释与实现一致 |
| `web/src/stores/observability.ts` | 单调令牌、失败清空、四请求并发、selectedSpan 防止旧响应覆盖 | ✅ | `loadTraces` / `loadTraceDetail` / `selectTraceSpan` |
| `web/src/utils/traceFilters.ts` | 空值/非法数字不发送、布尔只发 true、URL 可逆 | ✅ | `buildTraceListParams` 在 `:117-172`；`buildTraceRouteQuery` 在 `:175+` |
| `web/src/views/Login.vue` | trim、站内 redirect、ApiError 展示 | ✅ | `handleSubmit` 与 `sanitizeRedirect` 一致 |
| `web/src/views/RunDetail.vue` | 3 秒轮询、终态停表、`stateVersion`、`pollInFlight`、审批/取消整体替换 | ⚠️ | 轮询/停表/整体替换成立；有效 id 路由切换的保护不完整，见发现 9 |
| `web/src/views/WorkflowEditor.vue` | 只读拒绝连线、保存快照/离页提示、发布先保存、400 拉校验、JSON 对象输入 | ✅ | `:563-583`；`onBeforeRouteLeave` 在 `:611`；`canPublish` 仅 admin |
| `web/src/views/observability/Overview.vue` | 24h 不传参、其他只传 `start_from` | ✅ | `rangeQuery` 与实现一致 |
| `web/src/views/observability/Playground.vue` | 预览/执行区分、角色拦截、JSON 对象变量、渲染失败 200 + null | ✅ | `canExecute` 在 `:24-26`；`run` 的分支与后端一致 |
| `web/src/views/observability/Prompts.vue` | 发布/回滚只切 active_version、二次确认、刷新列表和详情 | ✅ | `confirmSwitch` 与 version_manager 一致 |
| `web/src/views/observability/TraceDetail.vue` | URL `?span=` 恢复、trace 变化丢弃旧结果、同 span 不重复请求 | ✅ | `load` 在 `:76-89`；`selectSpan` 在 `:99-106` |
| `web/src/views/observability/Traces.vue` | URL 即事实源、同 query 显式 reload、变化用 replace | ✅ | `navigateQuery` 在 `:117-123` |

### 2.3 使用流程文档

| 章节 | 核对内容 | 结论 | 证据/备注 |
|---|---|---|---|
| 0.1 角色矩阵 | viewer/operator/admin 的读写/发布/审批/Playground/设置权限 | ✅ | 与 `require_role`、审批 service、Prompt 路由一致 |
| 0.2 页面地图 | 25 张表、已实现/占位页面、`/observability/settings` 只读 | ✅ | 迁移共 25 张表；设置接口仅 admin GET |
| 1–3 登录/骨架/工作流 | 登录、路由守卫、编辑器、发布权限 | ✅ | 与前端 store/router/editor 及工作流路由一致 |
| 4 试跑 | 创建 pending、节点预插、worker 执行、3 秒轮询 | ⚠️ | 主体成立；pending 自动重投不成立，见发现 2 |
| 5 审批 | approvers 白名单、管理员不隐式、超时收口、恢复不重跑 | ⚠️ | 主体成立；空意见描述不成立，见发现 4 |
| 6 运行详情 | 轮询、审批后整体替换、失败保留旧数据 | ✅ | 与 `RunDetail.vue` 一致 |
| 7 观测管道 | 脱敏、批量、级联、Redis、SSE、降级 | ⚠️ | 主体成立；重试次数措辞不准，见发现 5 |
| 8–14 可观测页面 | 概览/查询/详情/工具/模型/Agent/Prompt/Playground/设置 | ✅ | 与对应页面和 API 路由逐项对照 |
| 15 能力边界 | P8 评测表与回放不在本期 | ✅ | 与当前迁移和路由一致 |
| 16 端到端场景 | 三条链路与前面章节一致 | ✅ | 未引入新的独立断言 |
| 17 横切与排错 | 租户隔离、旁路、症状表 | ⚠️ | pending 排错项不成立，见发现 2 |
| 18 页面→接口 | 页面与主要接口对应 | ⚠️ | trace 方法与“所有接口需 Bearer”两处不准，见发现 7、8 |

## 3. 五轴评审

### 正确性

- 注释的总体结构、`Args/Returns/Raises`、关键节点编号都可读，绝大多数事实与代码一致；
- 9 处不一致已逐条列出，其中 3 处是“文档承诺了代码没有完整做到的行为”，不能仅当作措辞问题；
- 没有发现注释导致的运行时行为变化；删除行全部是旧注释/docstring。

### 可读性

- Google 风格 docstring 使用一致，前端 JSDoc 与项目现有风格一致；
- “关键节点”编号让长流程可快速定位，尤其是 engine、writer、collector、RunDetail；
- 个别绝对化措辞（“绝不”“永远”“都可能”）在没有代码保证时容易过度承诺，建议在修正时一起收敛。

### 架构

- 注释放在实际分层位置：API、service、repository/engine、observability 管道、前端 store/view，没有把实现细节写到错误的层；
- `docs/user-flows.md` 按“前端操作 → 请求 → 后端服务 → 数据/观测”组织，与项目分层一致；
- 没有新增模块、没有跨层调用、没有重复模块，也没有跨表外键。

### 安全

- 已验证生产默认 `obs_capture_mode = "REDACTED"`、Prompt 真实执行角色限制、设置仅 admin、审批角色白名单、审计失败不影响业务；
- 主要安全问题是发现 1：新注释声称跨进程沿用采集模式，但代码没有实现，可能让 `FULL` 在 worker 侧绕过原 trace 的 `REDACTED` 约束；
- diff 中没有出现真实密钥；文档只描述脱敏规则，没有泄露凭据。

### 性能

- 本批没有可执行代码变更，因此没有新增运行期开销；
- 文档中的性能口径（3 秒轮询、15 秒心跳、72 小时分桶、批量写入）与代码一致；
- 没有发现会改变队列、事务或查询行为的改动。

## 4. 验证记录

| 验证项 | 结果 | 说明 |
|---|---|---|
| `git diff --stat 203e11f..d5a0bd1` | 33 files, +1782/-44 | 6 个提交，全部为注释/文档 |
| 测试文件变更 | 0 | `git diff --name-only ... \| grep test` 无结果 |
| 删除行审计 | 全部为旧注释/docstring | 没有删除可执行语句 |
| `py_compile`（18 个后端文件） | 通过 | 本轮重新执行 |
| 后端 pytest | 481 passed，312.04s | 同一工作树上一轮全量结果 |
| edge pytest | 8 passed | 同一工作树上一轮结果 |
| 前端 Vitest | 84 passed | 同一工作树上一轮结果 |
| 前端 build | 通过 | 同一工作树上一轮结果 |
| 当前 `git status` | 仅有未跟踪的 `docs/specs/*` 与 `vision-service/` | 不属于本批，未纳入评审，也未提交 |

## 5. 约束复核

| 约束 | 结论 |
|---|---|
| 监控失败不得影响 Agent 业务 | 注释描述与 `_safe` / try-except 实现一致；本批未改行为 |
| 生产默认 REDACTED/METADATA | 默认值确认；但跨进程恢复见发现 1 |
| 完整 Prompt/工具参数查看需权限并审计 | Prompt 执行角色、审批角色、设置 admin 均已核对 |
| 密钥只来自环境，日志脱敏 | 本批未新增密钥；脱敏规则与文档一致 |
| 无 token/cost 时标 unavailable，不估算 | `cost_unavailable_count` 与前端“未上报”口径一致 |
| 回放默认不真实执行设备控制 | 文档明确回放属 P8，本期未实现 |
| 不伪造数据 | 文档要求空态/不可用，不补造；代码未新增数据 |
| 前端不直连数据库 | 本批未改数据访问路径 |
| 不重复模块、不跨表外键 | diff 未新增模块或外键 |
| 每表租户隔离，跨租户 404 | 文档与现有 service/repository 查询一致 |

## 6. 审批结论

**Verdict: Request changes**

放行条件：

1. 决定采集模式的跨进程语义：实现恢复，或删除误导性注释与未消费字段；
2. 决定 pending 的兜底语义：把 pending 纳入 stale 扫描，或把注释/文档改成“不会自动重投”；
3. 修正 LangGraph 回调对 `llm_calls` / `tool_calls` 的归因；
4. 修正空审批意见、collector 重试次数、writer upsert 理由、RunDetail 路由切换保护这四处措辞（或同步修代码）；
5. 修正文档的 trace 请求方法和 Bearer 适用范围。

上述 1、2 项如果选择“修代码”，建议各补一个回归测试；如果选择“改文档”，则只改文字并在提交信息中明确“文档与现有行为对齐”。完成后再提交一次审批，预期可以转为 `Verdict: Approve`。
