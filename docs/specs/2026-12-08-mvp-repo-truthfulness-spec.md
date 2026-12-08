# MVP 仓库首页口径与死资产清理规格（PR-3）

- 分支：`fix/mvp-repo-truthfulness`
- 基线：`main @ c3f7504`
- 关联审查：`docs/reviews/2026-12-08-edgepilot-full-project-review.md` §5.8、§8.8、§9.6、§10 第 6/7/8/28 项、§12.3
- 状态：待实施；本 PR **只改文档，不改任何业务源码**

## 1. 背景

全项目审查发现三类“文档口径与代码事实不一致”的问题：

1. README 顶部没有说明 EdgePilot 与 OmniHarness 是两个独立交付物，容易让读者以为主链路默认包含 Agent 运行时；OmniHarness 的 PARTIAL 边界与主干生产缺口也没有集中在首页。
2. `docker/worker.Dockerfile` 被审查标为“未被 compose 引用的死资产”。是否删除必须先做引用检索，不能凭审查结论直接删。
3. 前端 `silent` 选项是已声明但无调用方的死 API；本 PR 只记录为审查债，不改传输层。

本 PR 不修代码、不修 Compose、不改测试，只让仓库首页说真话。

## 2. 目标与非目标

### 目标

1. 在 `README.md` 顶部 120 行内新增一段不超过 25 行的“架构与边界”说明：
   - 明确 EdgePilot（业务控制面）与 OmniHarness（独立运行时底座）尚未默认合并主链路；
   - 列出 OmniHarness 的 PARTIAL 边界；
   - 列出主干已知生产缺口；
   - 标明 `devices/` 与 `pipeline/` 仍是占位。
2. 用 `rg` 全仓检索 `docker/worker.Dockerfile`：
   - 仅当零引用时删除；
   - 有引用则不动，并在交付报告中说明原因。
3. 用 `rg` 检索前端 `silent` 选项：只记录审查债，不改 `web/`。

### 非目标（明确不做）

- 不改任何 `.py` / `.go` / `.ts` / `.vue` 业务源码。
- 不实现 `devices/`、`pipeline/`，不伪造边缘采集能力。
- 不改 Compose、Dockerfile 内容（删除是唯一例外，且必须满足零引用）。
- 不改 CI、测试、Makefile。
- 不把任何 PARTIAL 写成 DONE，不写“全量测试全绿”“边缘采集已上线”“支持实时沙箱回放”。

## 3. 硬约束（逐条执行）

1. 禁止改业务逻辑。
2. 删除 `docker/worker.Dockerfile` 的前置条件：`rg` 在**受版本控制的文件**中零引用；任一引用存在即不删。
3. `silent` 只记入交付报告的“审查债”，不动 `web/src/api/http.ts`。
4. 先读真实文件再改，不准凭行号盲改。
5. 只允许修改 `README.md`（以及必要时删除 `docker/worker.Dockerfile`）。
6. 新增文字不得与现有“真实性声明”表冲突；如冲突，以代码事实为准并修正表述。

## 4. 现状事实（已核对）

- README 顶部结构：`# EdgePilot`（第 3 行）→ `## 1. 项目定位与核心价值`（15）→ `### 真实性声明（先看这一节）`（45）→ `## 2. 核心功能总览`（58）→ `## 3. 系统架构`（91）。
- `git grep -n "worker.Dockerfile"` 当前有 **3 条受控引用**：
  - `docs/plans/2026-11-25-edgepilot-platform-plan.md:63`
  - `docs/plans/2026-11-25-edgepilot-platform-plan.md:1419`
  - `docs/specs/2026-11-25-edgepilot-architecture.md:509`
- `rg -n "silent" web/src` 当前只有定义处：
  - `web/src/api/http.ts:82` 注释
  - `web/src/api/http.ts:84` `ApiRequestConfig.silent?`
  - `web/src/api/http.ts:102` `RetriableConfig.silent?`
  - 无任何调用方。
- `edge-agent/edge_agent/devices/__init__.py` 与 `pipeline/__init__.py` 均为占位 docstring，明确“当前不提供任何假实现”。
- Compose 的 worker 使用 api 镜像 + command（`docker-compose.yml:103-106`），不引用 `worker.Dockerfile`；但文档仍有引用。

## 5. 设计

### 5.1 README 新增段落

插入位置：`### 真实性声明（先看这一节）` 的表格与关键词行之后、`## 2. 核心功能总览` 之前（约第 56–57 行之间）。

内容（21 行，含标题与空行，满足 ≤25 行）：

```markdown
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
```

硬性要求：

- 不改现有“真实性声明”表，除非发现与上述文字直接矛盾；矛盾时以代码为准改表。
- 不新增“已实现/已完成”措辞；上述 PARTIAL 六条必须与 `docs/specs/2026-12-04-omniharness-design.md:2676-2696` 一致。
- 不写“全量测试全绿”。当前事实是：后端目标子集/OmniHarness 子集通过，但 backend 全量存在环境/顺序 flaky，CI 只跑 backend。

### 5.2 死资产检索与处置

执行（两条等价命令，至少跑 `rg`；`rg` 不可用时用 `git grep`）：

```bash
rg -n --hidden -g '!.git' -g '!node_modules' -g '!.worktrees' "worker\.Dockerfile" .
git grep -n "worker.Dockerfile"
```

判定：

- 当前 `git grep` 命中 3 条（见 §4），**不满足零引用**。
- 说明：总审查把它标为“死资产”，指的是 **Compose 零引用**；受控文档仍有 3 条历史引用，所以按本 PR 的删除门禁不能删。两者不矛盾。
- 处置：**不删除** `docker/worker.Dockerfile`；在交付报告里记录“3 条文档引用，删除条件未满足，保留为审查债”。
- 如果实施时检索结果变为 0（例如文档引用被其他 PR 清掉），才允许 `git rm docker/worker.Dockerfile`，并在报告中贴出检索输出。
- 不得为了让条件成立去改 `docs/plans` 或 `docs/specs` 的历史文档。

### 5.3 `silent` 选项

执行：

```bash
rg -n "silent" web/src
```

判定：

- 当前只有 `web/src/api/http.ts` 的注释与两个类型成员，**零调用方**。
- 处置：不改前端；在交付报告“审查债”一节记录：
  `ApiRequestConfig.silent / RetriableConfig.silent` 无调用方，属于死 API；后续要么落地“静默请求”语义，要么删除。
- 不写进 README（首页不适合记录单个前端类型细节）。

### 5.4 占位包

- `edge-agent/edge_agent/devices/__init__.py`、`pipeline/__init__.py` 保持原样。
- 只在 README 新增段落最后一行说明“仍是占位包”，不写任何实现计划日期或“即将上线”。

## 6. 验收标准

1. `README.md` 顶部 120 行内出现“架构与边界”段，新增行数 ≤25（用 `git diff -U0 README.md | grep -c '^+'` 核对，扣除 diff 头）。
2. 段落包含：
   - EdgePilot / OmniHarness 未默认合并主链路；
   - 六条 OmniHarness PARTIAL；
   - 四条主干生产缺口（限流、outbox/PUBACK、MQTT 丢队列、/health 仅探活）；
   - `devices/` 与 `pipeline/` 占位。
3. `git diff --name-only` 只包含 `README.md`（外加满足条件时的 `docker/worker.Dockerfile` 删除）。
4. `git diff --name-only | grep -E '\.(py|go|ts|vue)$'` 输出为空。
5. 交付报告包含：
   - `git diff`；
   - `rg`/`git grep` 原命令与完整结果；
   - `silent` 审查债记录；
   - 明确声明未修改任何 `.py/.go/.ts/.vue`。

## 7. 风险与回滚

| 风险 | 影响 | 缓解 |
|---|---|---|
| 新段落与既有真实性声明重复/矛盾 | 读者困惑 | 先读 45–57 行，保留既有表，只补缺口；矛盾处以代码为准 |
| 误删 `worker.Dockerfile` | 破坏文档引用 | 必须先过零引用门禁；当前结果非零，禁止删除 |
| README 段落超过 25 行 | 违反任务约束 | 固定文案 21 行，实施时用行数命令核对 |
| 把 PARTIAL 写成 DONE | 口径失真 | 逐条对照设计文档 2676–2696 行 |

回滚：只 revert README 的单个提交；本 PR 不触碰运行时代码，回滚无数据风险。

## 8. 与总审查文档的对账

| 总审查条目 | 本 PR 处置 | 备注 |
|---|---|---|
| §5.8 FYI `silent` 死 API | 只记录审查债 | 不改 `web/src/api/http.ts` |
| §9.6 #5 离线包不含 vision | 只在 README 缺口段体现 | 不改打包脚本 |
| §10 #6/#7/#8 edge outbox、MQTT 丢队列、/health 仅探活 | 写进 README 缺口段 | 不修代码 |
| §10 #28 `worker.Dockerfile` 死资产 | **不删除** | 受控文档仍有 3 条引用，删除门禁未通过 |
| §10 #15/#16 前端打包/lint | **不修** | 不在本 PR 范围 |
| §8.8 OmniHarness PARTIAL 六项 | 逐条写入 README | 不改任何 PARTIAL 状态 |

结论：本 PR 只统一首页口径，不改变任何能力状态。

## 9. 提交建议

1. `docs(readme): state EdgePilot and OmniHarness boundaries`
2. 若满足零引用条件才追加：`chore(docker): remove unused worker Dockerfile`

提交信息中附 `rg` 检索结果摘要（有引用/零引用）。
