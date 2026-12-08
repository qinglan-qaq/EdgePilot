# MVP 仓库口径与死资产实施计划（PR-3）

> **For agentic workers:** 只改 README；死资产删除必须先过零引用门禁。

**Goal:** 让 README 顶部说清 EdgePilot/OmniHarness 边界、PARTIAL 与生产缺口；按引用检索结果决定是否删除 `docker/worker.Dockerfile`。

**Architecture:** 纯文档改动；检索命令的结果即处置依据。

**Tech Stack:** Markdown、rg/git grep。

**Spec:** `docs/specs/2026-12-08-mvp-repo-truthfulness-spec.md`（权威）

## Global Constraints

- 分支：`fix/mvp-repo-truthfulness`，基线 `c3f7504`。
- 禁止修改任何 `.py` / `.go` / `.ts` / `.vue` 业务源码。
- 不把任何 PARTIAL 写成 DONE；不写“全量测试全绿/边缘采集已上线/实时沙箱回放”。
- `worker.Dockerfile` 仅在受控文件零引用时删除；当前已知 3 条文档引用 → 预期不删。

---

### Task 1: README 架构与边界段

**Files:**
- Modify: `README.md`（`### 真实性声明` 之后、`## 2. 核心功能总览` 之前）

- [ ] **Step 1: 读取 40–60 行确认插入点**

```bash
sed -n '40,60p' README.md
```

- [ ] **Step 2: 插入固定文案（21 行，逐字来自 spec §5.1）**

```markdown
### 架构与边界（先看这一节）

EdgePilot 与 OmniHarness 是两个独立交付物：EdgePilot 是业务控制面（FastAPI + Vue + Celery + MQTT + Vision），OmniHarness 是独立的 Agent 运行时底座（事件溯源 runtime + workspace 沙箱 + 端云同步 + 录制回放）。默认 `HARNESS_ENABLED=false`，`/harness/*` 返回 404，二者未合并进主链路；只有显式开启并配置 `HARNESS_CONTROL_URL` 后才通过代理调用。

OmniHarness 当前仍为 PARTIAL 的边界：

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

- [ ] **Step 3: 核对行数与措辞**

```bash
git diff -U0 README.md | grep -c '^+'   # 含 +++ 头，减去 1 后应 ≤ 25
grep -n "全量测试全绿\|边缘采集已上线\|实时沙箱回放" README.md
```
第二条应无输出。

- [ ] **Step 4: 提交**
```bash
git add README.md
git commit -m "docs(readme): state EdgePilot and OmniHarness boundaries"
```

---

### Task 2: 死资产引用检索与处置

**Files:**
- 可能删除：`docker/worker.Dockerfile`
- 不修改任何其他文件

- [ ] **Step 1: 检索（两种口径）**

```bash
rg -n --hidden -g '!.git' -g '!node_modules' -g '!.worktrees' "worker\.Dockerfile" .
git grep -n "worker.Dockerfile"
```

- [ ] **Step 2: 判定**

- 当前 `git grep` 命中 3 条（`docs/plans/...:63,1419`、`docs/specs/...:509`）。
- 非零 → **不删除**；在报告里记录命令与命中行。

- [ ] **Step 3: 若实施时结果变为零**

才执行：
```bash
git rm docker/worker.Dockerfile
git commit -m "chore(docker): remove unused worker Dockerfile"
```
并在报告中贴出零引用输出。

---

### Task 3: silent 审查债记录与最终校验

- [ ] **Step 1: 检索**

```bash
rg -n "silent" web/src
```
预期只有 `web/src/api/http.ts:82,84,102`；不改前端。

- [ ] **Step 2: 最终校验**

```bash
git diff --name-only
git diff --name-only | grep -E '\.(py|go|ts|vue)$'
git log --oneline c3f7504..HEAD
```
第二条必须无输出；第一条只允许 `README.md`（以及满足条件时的 Dockerfile 删除）。

- [ ] **Step 3: 报告**

交付报告包含：`git diff`、`rg`/`git grep` 原命令与结果、`silent` 审查债、未改源码声明。
