# EdgePilot 视觉中心（Vision Center）复审报告

| 项目 | 内容 |
|---|---|
| 评审方式 | addy-review（正确性 / 可读性 / 架构 / 安全 / 性能） |
| 评审范围 | `d5a0bd1..91d9e31`，18 个提交；107 个文件，+24345 / -75 行 |
| 评审对象 | Vision Center 全链路：后端 API / 服务 / 模型 / 迁移、vision-service、Web 页面与播放器、Docker / CI / 文档 |
| 当前工作树 | `91d9e31`；已跟踪文件无未提交修改，仅 `docs/reviews/` 未跟踪 |
| 评审日期 | 2026-11-26 |
| 最终结论 | **Verdict: Request changes** |

## 0. 复审摘要

这 18 个提交把“上传视频 → 抽帧推理 → 结果落盘 → 播放器叠框 → 事件 → 工作流 / Agent 研判”整条链路做出来了，分层和边界总体清楚：后端负责任务、存储、签名、事件与联动，vision-service 只负责推理与作业状态，前端按 2 秒轮询和终态停止。租户隔离、角色校验、HMAC 视频链接、artifact 原子写与哈希校验、任务级工作流幂等、清理审计这些关键约束都能在代码里找到对应实现，不是只写在文档里。

本地验证是绿的：后端 **700 passed / 1 skipped**，vision-service **37 passed / 1 skipped**，前端 **131 passed / 20 files**，`vue-tsc --noEmit` 通过。交付文档写的后端 701 / 推理 38 / 前端 131 = 870，与本地结果的差异正好是两个 `RUN_REAL_YOLO=1` 门控用例（跳过 → 通过），数字本身能对上。

但本次复审确认了 1 个发布阻断项、3 个与规格或交付声明不一致的实现问题，以及若干可改进项：

1. **CI 在测试收集阶段就会失败**：测试文件顶层 `from PIL import Image`，而 `backend/requirements.txt` 没有 Pillow，CI 只安装这份依赖。本地 Anaconda 预装了 Pillow，所以本地绿、远端红。这个缺陷早于本批 18 个提交，但本批交付声称“870 全部通过”，CI 从未真正验证过这 870 个用例。
2. **区域入侵规则只检查全帧最高置信度的 person**：区域内次高置信度的人会被漏掉，而且现有单测把这个行为固化成了“正确”。
3. **签名视频 URL 会进入 uvicorn 访问日志**：应用代码没有主动打印 URL，但默认访问日志会记录完整 query string，与交付文档“URL 不写日志”的声明不符。
4. **任务详情主动删除 `sampled_every_n_frames`**：规格 §6.1 要求详情标注抽帧步长，前端也没有任何展示，用户无法知道实际是每 N 帧抽一帧。

因此本批不能直接按“已完成、可验收”放行。建议先修 CI 与上面 3 个契约偏差，再处理 `event_count` 重放一致性与规格自相矛盾的问题。

## 1. 发现（按影响排序）

### Critical: CI 测试收集必然失败 —— Pillow 未在依赖中声明（既有问题，阻断本次交付）

**位置**

- `backend/tests/integration/test_events_api.py:15`（模块顶层 `from PIL import Image`）
- `backend/requirements.txt`（全文没有 Pillow）
- `.github/workflows/ci.yml:57-67`（只安装 `backend/requirements.txt`，然后 `pytest tests -q`）
- `backend/app/vision/snapshot.py:44-51`（截图降级占位图也依赖 Pillow）

**证据**

CI 的安装步骤只有：

```yaml
- name: Install dependencies
  run: pip install -r backend/requirements.txt
```

`backend/requirements.txt` 里没有任何能传递安装 Pillow 的包（fastapi、pydantic、sqlalchemy、openai、langchain-core、celery、redis、structlog、paho-mqtt、httpx、pytest 等都不依赖 Pillow）。而 `test_events_api.py` 的导入发生在模块顶层，pytest 收集该文件时会直接抛 `ModuleNotFoundError`，整个 CI 步骤以非零码退出。

本地之所以是绿的，是因为解释器是 `F:\Anaconda\python.exe`，预装了 **Pillow 12.3.0**，不是 `pip install -r requirements.txt` 的结果。

历史归属：`from PIL import Image` 是 `928cf48`（feat(vision): 视觉规则、截图降级与事件 API）引入的，该提交是 `d5a0bd1` 的祖先，因此**这不是本批 18 个提交的回归，而是长期存在的 CI 配置缺陷**。但它直接推翻了本批“870 通过 / 0 失败”的交付结论——CI 从未在干净环境里跑过这批用例。

同一份工作流还只跑后端：vision-service 的 38 个用例、web 的 131 个用例和 `vue-tsc` 都不在 CI 中。即使补上 Pillow，CI 也只覆盖 701 个后端用例。

**影响**

- GitHub Actions 在收集阶段失败，任何以 CI 为准的合并 / 发布门禁都过不了；
- 本地全绿会误导验收者，把“本机额外装了 Pillow”当成“依赖已声明”；
- 交付文档的测试总数没有远端证据支撑。

**建议**

1. 新增 `backend/requirements-dev.txt`（Pillow + 测试工具），CI 同时安装运行时与开发依赖；如果希望镜像更小，不要把仅测试用的 Pillow 塞进 `requirements.txt`。
2. 注意 `snapshot.py` 的降级路径也依赖 Pillow：缺 Pillow 时占位图会失败并返回 `path=None`（有兜底，但文档承诺的占位图不存在）。要么把 Pillow 声明为真实运行时依赖，要么把注释改成“无 Pillow 时不做占位图”。
3. 给 CI 补 `vision-service`（`pytest`）与 `web`（`npm test -- --run`、`vue-tsc --noEmit`）两个 job，否则“870”仍然只是本地数字。

---

### 区域入侵规则只用全帧最高置信度 person，会漏掉区域内的次高置信度目标

**位置**

- `backend/app/services/vision_event_service.py:147-181`（先取 `best`，区域判断复用 `best`）
- `backend/tests/unit/test_vision_rules_events.py:274-293`（`test_zone_uses_highest_confidence_person_only` 明确断言“区域内次高置信度的人不产生事件”）
- `docs/specs/2026-11-26-edgepilot-vision-spec.md:194`（规则 B：person 的 bbox 中心落在多边形内且置信度达标）

**证据**

```python
persons = [... class_name == "person" and conf >= threshold]
best = max(persons, key=confidence)
...
for zone in zones:
    center = center_of(best["bbox"])
    if not point_in_polygon(center, polygon):
        continue
    ...
```

规格规则 A（第 183 行）明确写了“每帧最多取置信度最高的 person 生成一条”，规则 B 没有这个限制，只要求“person 的 bbox 中心点落在多边形内，且置信度达标”。实现把 A 的取最高逻辑复用到了 B。

现有单测把错误行为写成了期望：一帧里 0.95 的人在区域外、0.72 的人在区域内，测试断言只产生 `vision.detection`、不产生 `security.zone_intrusion`。因此测试套件不会发现这个偏差，反而会阻止正确修复。

**影响**

- 同一画面有多个目标时，只要区域外有一个置信度更高的目标，区域内的人侵事件就不会生成；
- 每个 zone 的独立冷却也因此失效——命中判断根本没走到冷却；
- 这是安防场景的核心规则，漏报比误报更难被发现。

**建议**

- 区域判断改为遍历 `persons`：对每个 zone，找出“中心落在多边形内且置信度达标”的 person，按 zone 冷却决定是否生成；`best` 只用于 `vision.detection`。
- `dedup_key` 已含 `zone_id`，同一帧多人命中同一 zone 仍只生成一条，唯一约束不会被打破。
- 把 `test_zone_uses_highest_confidence_person_only` 改成正确语义：区域外高置信度 + 区域内次高置信度 → 应产生一条 zone 事件，且 `confidence`/`bbox` 取区域内那个人。
- 补一条“同帧两人分别命中两个 zone”的用例，确认每 zone 各一条。

---

### 签名视频 URL 会进入 uvicorn 访问日志，与“URL 不写日志”的交付声明不符

**位置**

- `backend/app/api/v1/vision.py:179-192`（`_signed_video_url` 把 `token` / `expires` 放在 query string）
- `docker/api.Dockerfile:22`（`uvicorn app.main:app ...`，未关闭访问日志）
- `docs/specs/2026-11-26-edgepilot-vision-delivery.md:382`（“签名视频 URL……URL 不写日志”）

**证据**

浏览器请求的是：

```
GET /api/v1/vision/tasks/<uid>/video?token=<payload>.<sig>&expires=<ts>
```

uvicorn 默认开启 access log，会把完整的 request target（含 query string）写进访问日志；本仓库没有 `--no-access-log`，也没有对 `uvicorn.access` 的日志过滤器。应用自身的 logger 确实没有打印 URL（`vision_client.py` 也没打），所以“代码里不打印”成立，但“部署后不落日志”不成立。

**影响**

- token 默认 1 小时有效，绑定租户 + 任务 + 文件 SHA；拿到日志的人可以在有效期内重放该视频；
- 交付文档把“URL 不写日志”列为已完成的安全属性，与实际部署行为不符；
- 日志通常比数据库更容易被扩散（采集、转发、工单附件）。

**建议**

- 在 `uvicorn.access` 上安装 `logging.Filter`，对 `/vision/tasks/*/video` 的路径参数做 `token=...` 脱敏；或在网关 / 反向代理层关闭该路径的访问日志；
- 如果不想依赖日志过滤，可以改为“用 `Authorization` 头 + fetch Range”而不使用 `<video src>`，但这会显著增加播放器复杂度，优先选日志脱敏；
- 补一个测试或至少一条部署检查清单，确认访问日志里不出现 `token=`。

---

### 任务详情主动删除 `sampled_every_n_frames`，前端也没有展示，与规格 §6.1 冲突

**位置**

- `backend/app/api/v1/vision.py:368-373`（详情返回前 `pop` 掉 `processed_frames` 与 `sampled_every_n_frames`）
- `web/src/views/vision/TaskDetail.vue:341-374`（汇总只展示处理帧数、检测数、峰值置信度、推理耗时等）
- `docs/specs/2026-11-26-edgepilot-vision-spec.md:152`（超过 900s 仍允许完成，但抽帧步长自动放大，并在任务详情标注 `sampled_every_n_frames`）
- `docs/specs/2026-11-26-edgepilot-vision-delivery.md:421`（只解释了“详情不返回逐帧 `processed_frames`”，没有解释为什么连步长也删掉）

**证据**

```python
item = _task_item(task, result)
# 只移除任务级计数器（processed_frames / sampled_every_n_frames），让详情
# 载荷不携带任何帧级统计；...
item.pop("processed_frames", None)
item.pop("sampled_every_n_frames", None)
```

`VisionTaskOut` 本身包含 `sampled_every_n_frames`（`backend/app/schemas/vision.py:55`），模型上也确实在完成时写入（`vision_result_service.py:152-154`）。列表接口保留该字段，但详情把它删掉，前端也从未读取它。

自动步长并不只在“超过 900s”时发生：只要 `estimated_frames / VISION_TARGET_FRAMES > 1`，后端就会把步长放大（例如 60s@30fps = 1800 帧 → 步长 2）。这时用户看到的仍是“处理帧数 900”，却不知道视频只抽了每 2 帧中的 1 帧。

**影响**

- 用户和验收者无法判断采样密度，容易把“900 帧的检测结果”理解为“整段视频逐帧检测”；
- 与“不得伪造 / 必须清晰标注未实现能力”的约束冲突；
- 交付文档的“已知偏差”没有覆盖这一点，读起来像是刻意设计，实际是规格要求被实现删掉了。

**建议**

- 详情保留 `sampled_every_n_frames`，并在汇总区增加“抽帧步长：每 N 帧”和“采样帧数 / 视频总帧数”；
- 如果确实不想在详情返回 `processed_frames`，至少单独保留步长字段，二者不是一回事；
- 补后端详情测试（completed 任务的 `sampled_every_n_frames` 不为空）和前端展示测试；
- 同步更新交付文档 §10.4，说明哪些字段被刻意隐藏、原因是什么。

---

### Consider: `event_count` 在“事件已入库、结果未回写”的崩溃重放后会归零或偏小

**位置**

- `backend/app/services/vision_result_service.py:104-133`
- `backend/app/services/vision_event_service.py:191-197`（`generate` 只返回“本次新增行数”）

**证据**

```python
existing = await self.repo.get_result(task.tenant_id, task.id)
event_count = int(existing.event_count or 0) if existing is not None else 0
...
created_events = await vision_event_service.generate(self.session, task, artifact)
if created_events > 0 or event_count == 0:
    result.event_count = created_events
```

`generate` 使用 `ON CONFLICT DO NOTHING ... RETURNING id`，返回的是**本次新增**的事件数，不是任务的事件总数。

- 首次入库：`existing` 为空 → `event_count=0` → `created_events=N` → 写入 N，正确；
- 正常重放：`existing.event_count=N` → `created_events=0` → 条件为假 → 保留 N，正确；
- 崩溃窗口：事件已 commit，但 `result.event_count` 的回写还没 commit。重放时 `existing.event_count=0`、`created_events=0` → 条件为真 → 把 0 写回。此时 `vision_events` 里有 N 行，详情 / 列表 / 概览却显示 0；
- 如果未来出现“部分事件已入库”的路径，条件为真时会把总数写成“本次新增数”，同样偏小。

**影响**

- 任务详情、识别记录、概览的事件数与事件列表不一致；
- 事件本身没有丢，但用户会认为“有事件记录、没有事件数”，排查时容易误判；
- 这个窗口很窄，但重放/幂等是视觉事件的核心契约，值得用数据库计数兜底。

**建议**

- 在 `generate` 之后按 `(tenant_id, task_id)` 做一次 `COUNT(*)`，直接写入 `result.event_count`；这样首次、重放、崩溃恢复都是幂等的；
- 或者 `result.event_count = existing_count + created_events`，但要保证 `existing_count` 本身可信，COUNT 更稳；
- 补一个集成测试：预先插入事件且 `event_count=0`，再次 ingest，断言计数等于事件表行数。

---

### Consider: 规格内部与实现互相矛盾（>900s、时间戳、>2000 帧）

**位置**

| 主题 | 规格写法 | 实现 / 交付写法 |
|---|---|---|
| 视频超过 900s | `spec.md:152`：仍允许完成，自动放大抽帧步长，并在详情标注 | `spec.md:923`：超过直接拒绝 `422 video_too_long`；`vision-service/app/inference.py` 的 probe 也是直接拒绝；`delivery.md:375` 写 422 |
| `timestamp_ms` | `spec.md:761`：`round(frame_id * 1000 / fps)` | `vision-service/app/inference.py:218-225`：优先 `CAP_PROP_POS_MSEC`，取不到才按 FPS 回退；`delivery.md:377` 明确“PTS 优先” |
| 超过 2000 采样帧 | `spec.md:762`：由后端限制步长 | `vision-service/app/inference.py:231-234`：达到 `max_samples` 直接抛 `frame_limit_exceeded` |

**影响**

- 规格是验收和后续修改的依据，三处矛盾会让“按规格实现”和“按实现验收”得出不同结论；
- 第 1 条尤其容易误导：实现会在 probe 阶段拒绝超长视频，但规格另一节说允许完成；
- 第 2 条会让排查时间轴的人按公式算出一个与 artifact 不一致的值；
- 第 3 条把“后端保证不超上限”写成了既成事实，实际是推理侧抛错。

**建议**

- 以当前实现 + 用户约束为准，统一改规格：900s 直接 422；时间戳 PTS 优先、FPS 回退；2000 是硬上限，达到即失败并有明确错误码；
- 如果产品确实希望在 900s 以上“降采样完成”，那要改的是实现和验收用例，而不是只改文档；
- 在规格里补一句“PTS 异常时时间戳可能非单调”，并说明事件生成侧会按 `timestamp_ms` 排序（`vision_event_service.py:140-143`），避免读者以为 artifact 顺序一定单调。

---

### Optional: `/results` 每次全量读文件、双重哈希并在 Python 侧过滤

**位置**

- `backend/app/api/v1/vision.py:411-449`
- `backend/app/services/vision_storage.py:214-254`
- `web/src/api/vision.ts:146`、`:311-315`（前端固定 `limit=2000`）

**证据**

每个结果请求都会：

1. `read_artifact` 读完整文件并计算**文件字节**的 SHA-256；
2. 路由再用 `artifact_digest` 计算一次 canonical JSON 的 SHA-256；
3. 把全部帧加载进内存，在 Python 里按时间 / 类别 / 置信度过滤，再切片。

前端为了播放器叠框，固定请求 `limit=2000`（后端上限），所以长视频每次打开详情都是“全量读 + 全量哈希 + 全量反序列化”。

**影响**

- 单次请求延迟和 CPU 随 artifact 线性增长；多个查看者并发时重复计算；
- 结果文件目标 ≤50MB、最多 2000 帧，目前还能接受，但这是典型的“以后会变慢”的热点；
- 后端默认 300 与前端固定 2000 的组合也让分页参数形同虚设。

**建议**

- 以 `(artifact_path, size, mtime)` 为 key 做有界 LRU 缓存，缓存解析后的 artifact 与两种摘要；
- 或者把帧索引落到独立表 / 文件，按 `frame_id` 或时间窗口分页，前端只取当前播放窗口附近；
- 至少把 `limit` 的默认值与前端策略对齐，避免读者误以为默认 300 是实际行为。

---

### Optional: 上传页扩展名白名单比后端宽，且未处理 `deduplicated`

**位置**

- `web/src/views/vision/Detect.vue:11`（包含 `.flv` / `.wmv`）
- `web/src/views/vision/Detect.vue:64-70`、`:108-115`
- `backend/app/services/vision_storage.py:19`（后端只允许 mp4/mov/webm/avi/mkv/m4v）
- `backend/app/api/v1/vision.py:537`（响应含 `deduplicated`）
- `web/src/api/vision.ts:263-266`（类型里声明了 `deduplicated`，但页面从未读取）

**影响**

- `.flv` / `.wmv` 能通过前端校验，上传后由后端 422 拒绝，用户白等一次上传；
- 同一文件重复上传时，后端返回已有任务（可能已完成、失败或已取消），前端却直接开始轮询，没有任何“已复用任务”的提示；
- 如果复用的是一个失败任务，用户会以为“上传成功但状态是失败”，不知道需要点重试。

**建议**

- 前端白名单与后端 `ALLOWED_SUFFIXES` 单一来源（导出一个共享常量，或由 `/vision/health` / 配置接口下发）；
- 读取 `result.deduplicated`，为 true 时提示“已复用任务 <uid>”并给出详情链接；
- 复用任务为终态时，明确提示当前状态，并引导到重试 / 查看结果。

---

### Optional: 失败且没有结果的任务仍显示“研判”按钮

**位置**

- `web/src/views/vision/TaskDetail.vue:73-76`、`:264-273`
- `backend/app/services/vision_agent_service.py:120-130`
- `web/tests/test_vision_pages.spec.ts:658-685`（只覆盖了“失败但带 result”的情况）

**证据**

```ts
const canAnalyze = computed(
  () => task.value?.status === 'completed' || task.value?.status === 'failed',
)
```

后端 `_load_task_result` 在结果行不存在时直接 404（`result_not_found`）。常见的推理失败任务没有结果行，因此按钮可见但点击必然报错。

测试里的 failed 任务 fixture 手动带了 `result`，所以测试通过，但没有覆盖“failed 且 result=null”的真实常见场景。

**建议**

- 前端把条件收紧为 `status === 'completed' || (status === 'failed' && result !== null)`，或直接看 `event_count > 0`；
- 或者后端在无结果时返回 409 + `reason=result_not_found`，前端展示可读提示；
- 补一条 failed-without-result 的组件测试。

---

### Optional: vision-service 本地默认值偏宽松，容器以 root 运行

**位置**

- `vision-service/app/config.py:71`（`token: str = ""`）
- `vision-service/app/config.py:80`（`allowed_roots: tuple[Path, ...] = ()`）
- `vision-service/app/auth.py:21-29`（空 token 直接放行）
- `docker/compose/docker-compose.yml:169`、`:174-175`（token 默认空，但只绑定 `127.0.0.1:8001`）
- `docker/vision.Dockerfile:1-29`（没有 `USER`）

**影响**

- Compose 场景是安全的：只绑定回环，`VISION_MEDIA_ROOTS` 也显式设置；
- 但直接按 README 用 `uvicorn --host 0.0.0.0` 启动时，token 为空 = 无鉴权，`allowed_roots` 为空 = 任意绝对路径（仅后缀校验）都能被 probe；
- 容器 root 放大了推理服务被利用后的影响面。

**建议**

- 启动时校验：绑定非回环地址且 token 为空时拒绝启动，或打印醒目警告；
- `allowed_roots` 为空时只允许 jobs 目录下的路径；
- Dockerfile 增加非 root 用户（`useradd` + `USER`），并确保 `/data/vision` 可写。

---

### FYI / Nit

- **概览事件提示只写 `vision.detection`**：`web/src/views/vision/Overview.vue:87-88` 的 hint 是“由识别结果生成的 vision.detection 事件数”，但后端 `events.total` 统计所有视觉事件（含 `security.zone_intrusion`）。建议改成“视觉事件总数（含区域入侵）”。
- **上传页直接展示英文状态**：`web/src/views/vision/Detect.vue:118-124` 的 `statusText` 使用 `task.status` 原值；记录页已有中文 `statusLabel`，建议复用。
- **重试未清理上一轮汇总计数**：`backend/app/services/vision_task_service.py:301-318` 只重置了 `progress` / 轮询计数，`processed_frames`、`detection_count`、`frame_count`、`inference_ms`、`video_*` 仍保留。常规 failed/cancelled 任务这些字段本来为空，影响很小；但 `purge_db` 把 completed 改成 failed 后再重试时，记录页会短暂显示上一轮的“795 帧 / 6790 目标”。可在重试时清空这些聚合字段（探针得到的 `video_*` 是否保留可单独决定）。
- **GPU 回退实际不生效**：`vision-service/app/model.py:100-107` 在 `model.to(device)` 失败时把 `registry.settings.device` 改成 `cpu`，但 `vision-service/app/inference.py:240-247` 传给 `predict` 的是 inference 自己的 `self.settings.device`，仍是原来的 `cuda`。默认 `cpu` 不受影响，只是显式配置 CUDA 时“回退”不会发生，会直接报错。建议把实际设备记录到 artifact，或让 `predict` 使用 registry 的 effective device。
- **文件规模**：`backend/app/api/v1/vision.py` 678 行、`TaskDetail.vue` 611 行、`vision_sync.py` 392 行，目前还能读；后续再加路由或播放器逻辑前，建议先拆 helper / 子组件。

## 2. 验证方式与结果

### 2.1 本次实际执行

| 项目 | 命令 | 结果 |
|---|---|---|
| 后端全量 | `cd backend && python -m pytest -q` | **700 passed, 1 skipped**，429.58s，exit 0 |
| 推理服务 | `cd vision-service && python -m pytest -q` | **37 passed, 1 skipped** |
| 前端单测 | `cd web && npm test -- --run` | **131 passed / 20 files** |
| 前端类型 | `cd web && npx vue-tsc --noEmit` | exit 0 |

后端与推理服务各有 1 个 `RUN_REAL_YOLO=1` 门控用例在本地环境跳过；交付文档的 701 / 38 是在打开该开关并提供真实权重后的结果，数字能对上。

### 2.2 依赖与 CI 核对

- `backend/requirements.txt` 无 Pillow；本地 `Pillow 12.3.0` 来自 Anaconda，不是项目依赖；
- `.github/workflows/ci.yml` 只安装 `backend/requirements.txt`，只跑后端 pytest；
- `from PIL import Image` 由 `928cf48` 引入，该提交早于本批起点 `d5a0bd1`；
- CI 中没有 vision-service / web job。

### 2.3 本次未复核的内容

- **真实 YOLO 推理**：需要 `RUN_REAL_YOLO=1`、`weights/yolo11n.pt` 与视频素材；本次只读取了 `docs/evidence/vision/` 的交付证据，没有重新跑真实推理；
- **远端 GitHub Actions 实时状态**：当前环境没有 `gh`，GitHub API 也未返回结果；CI 失败结论来自依赖与导入关系的静态核对；
- **浏览器手工播放**：没有重新启动前后端做播放器拖拽 / 跨浏览器验证，播放器逻辑以代码阅读和现有前端测试为准。

## 3. 修复顺序建议

1. **CI**：补 Pillow（或 requirements-dev）+ vision-service / web job，先让干净环境真正跑绿；
2. **区域入侵规则**：改为逐 person 判断，更新那条把错误行为固化的单测；
3. **抽帧步长**：详情保留 `sampled_every_n_frames`，前端展示；
4. **访问日志**：对 `/vision/tasks/*/video` 的 `token` 做脱敏，兑现“URL 不写日志”；
5. **事件计数**：`generate` 后用 COUNT 回写 `event_count`，补崩溃重放测试；
6. **规格统一**：900s / 时间戳 / 2000 帧上限三处按实现改齐；
7. 其余 Optional / Nit 按迭代排期。

## 4. 结论

**Verdict: Request changes**

视觉中心的骨架、隔离边界和真实推理链路是可信的，本地测试也覆盖了大量边界；但 CI 在干净环境里根本跑不起来，区域入侵规则存在会漏报的语义偏差，签名 URL 的日志行为与安全声明不符，抽帧步长又对用户不可见。这四点是放行前必须处理的，不是风格问题。

修完 Critical 与三个 Required 项后，建议再跑一次“干净 venv + requirements”的后端全量，以及 `RUN_REAL_YOLO=1` 的真实推理验收，再给出 Approve。
