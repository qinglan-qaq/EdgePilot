# MVP 后端安全一致性修复规格（PR-1）

- 分支：`fix/mvp-backend-security-parity`
- 基线：`main @ c3f7504`
- 关联审查：`docs/reviews/2026-12-08-edgepilot-full-project-review.md` §1.3 第 1/3/5 项、§4.18、§10 第 1/3/5/23 项（§1.3 第 4 项“登录限流”明确不在本 PR 范围）
- 状态：待实施（本规格只定义范围与验收，不含代码）

## 1. 背景

全项目审查确认了四个“一行配置或一处缺失就能击穿安全/门禁”的问题：

| 审查编号 | 问题 | 当前证据 |
|---|---|---|
| #1 | JWT 默认密钥；Fernet 密钥由 JWT 隐式派生 | `backend/app/core/config.py:42-45`、`backend/app/core/crypto.py:20-30` |
| #3 | 登出不撤销 refresh token | `backend/app/api/v1/auth.py:38-49`、`backend/app/services/auth_service.py:106-117` |
| #5 | access token 的 `tid` 未与用户实际租户比对 | `backend/app/api/deps.py:35-44` |
| #23 | CI 测试收集因缺少 Pillow 失败 | `backend/tests/integration/test_events_api.py:15`、`backend/requirements.txt`、`.github/workflows/ci.yml:55-57` |

本 PR 只修这四点，不处理登录限流（审查 #4 的另一半）、不重构、不碰 OmniHarness/工作流/MQTT/前端。

## 2. 目标与非目标

### 目标

1. 非 test 环境启动时，`JWT_SECRET` 或 `SECRET_ENCRYPTION_KEY` 缺失/默认/非法 → fail-fast，进程非零退出。
2. 取消 `crypto.py` 中“由 `jwt_secret` 派生 Fernet 密钥”的兼容路径。
3. 测试夹具显式注入测试密钥，既有单测/集成测试不被炸穿。
4. Compose 对两个密钥改为显式变量注入，不写死弱默认值。
5. 加载 user 后校验 `user.tenant_id == token.tid`，不一致 401。
6. 登出可选携带 `refresh_token`，校验类型后把其 jti 写入 denylist；旧客户端不传时保持现有行为并记录残留窗口。
7. 补齐 Pillow 到后端依赖，`pytest --collect-only` 通过。

### 非目标（明确不做）

- 不实现登录/刷新限流（保持审查中的开放项）。
- 不改 refresh token 轮换策略（rotation）。
- 不改 denylist 的 fail-open 语义。
- 不改多租户 email 唯一性模型。
- 不修改 OmniHarness/、工作流引擎、MQTT、frontend。
- 不重构 `crypto.py`/`deps.py`/`auth_service.py` 的其他逻辑。
- 不改 CI 的 job 结构、数据库/Redis service 定义。

## 3. 硬约束（逐条执行）

1. 禁止修改 `OmniHarness/` 下任何文件。
2. 禁止修改工作流引擎（`backend/app/workflow/`）、MQTT（`backend/app/messaging/`）、frontend（`web/`）。
3. 先读真实文件再改，不准凭行号盲改。
4. 红 → 绿：先提交失败测试并记录真实失败输出，再写最小实现。
5. 只允许下列文件发生修改：
   - `backend/app/core/config.py`
   - `backend/app/core/crypto.py`
   - `backend/app/main.py`（仅调用校验函数）
   - `backend/app/worker.py`（仅调用校验函数）
   - `backend/app/api/deps.py`
   - `backend/app/api/v1/auth.py`
   - `backend/app/services/auth_service.py`
   - `backend/app/schemas/auth.py`（仅新增 `LogoutRequest`）
   - `backend/tests/conftest.py`（仅环境引导）
   - 新增测试文件（见 §6）
   - `backend/requirements.txt`
   - `docker/compose/docker-compose.yml`（仅 api/worker/scheduler 的密钥变量）
   - `docker/compose/.env.example`（仅两行变量与注释）
   - `README.md` §8.1 本地启动提示、§8.2、§8.4、§11.1，以及与 Pillow/密钥变更直接相关的既有陈述（§8.3/§8.10/§9.1/§10.1/§10.2；这些行因本 PR 变为假话）
   - `docs/runbook.md`（仅 `SECRET_ENCRYPTION_KEY` 派生相关段落）
6. 不新增依赖，除 Pillow 外。

## 4. 现状事实（已核对）

- `Settings.jwt_secret` 默认 `"dev-only-change-me"`；`secret_encryption_key` 默认空（`core/config.py:42-45`）。
- `get_fernet()` 在空值时用 `sha256("edgepilot-dev:" + jwt_secret)` 派生（`core/crypto.py:26-30`）。
- `create_app()` 直接读 `get_settings()`，没有任何密钥校验（`main.py:71-73`）。
- `get_current_user` 解析 `tid` 后 `set_tenant_id`，随后 `session.get(User, sub)` 不比对租户（`api/deps.py:35-44`）。
- `logout` 只把 access token 传给 service（`api/v1/auth.py:38-49`）；`AuthService.logout` 只 deny access jti（`services/auth_service.py:106-117`）。
- `backend/tests/conftest.py` 在导入 `app.main` 前没有设置任何测试环境变量（`conftest.py:17-25`）。
- Compose 的 api/worker/scheduler 三个 environment 块均没有 `JWT_SECRET`/`SECRET_ENCRYPTION_KEY`（`docker-compose.yml:67-81,107-118,138-148`）。
- CI 安装 `backend/requirements.txt`，其中没有 Pillow（`ci.yml:55-57`、`requirements.txt`）；`test_events_api.py:15` 顶层 `from PIL import Image`。

## 5. 设计

### 5.1 密钥治理

**5.1.1 新增校验函数（`app/core/config.py`）**

```python
_FORBIDDEN_JWT_SECRETS = frozenset(
    {"dev-only-change-me", "change-me-in-prod", "changeme", "secret", "replace-me"}
)
_FORBIDDEN_FERNET_KEYS = frozenset(
    {"change-me", "CHANGE_ME", "replace-me", "REPLACE_ME"}
)

def validate_secret_settings(settings: Settings | None = None) -> None:
    """非 test 环境必须显式提供两个独立密钥；否则启动即失败。"""
```

规则：

- `settings.env.strip().lower() == "test"` → 直接返回（测试夹具自己注入密钥）。
- `jwt_secret` 为空，或落在 `_FORBIDDEN_JWT_SECRETS` → 收集错误。
- `secret_encryption_key` 为空 → 收集错误；命中 `_FORBIDDEN_FERNET_KEYS` → 收集错误。该集合必须包含 `.env.example` 的 demo key（`IBY1pyFmYnlOPALuciV6j_e86a9dMpR3L4du8iyw6P8=`），保证公开示例值不能直接用于非 test 启动。
- `secret_encryption_key` 非空但 `cryptography.fernet.Fernet(key)` 解析失败 → 收集错误（错误信息里只写 key 名称，不打印值）。
- 有错误时抛 `RuntimeError`，消息形如：
  `insecure secret configuration: JWT_SECRET is missing/default; SECRET_ENCRYPTION_KEY is missing or not a valid Fernet key`

**职责划分（必须写进 docstring 与交付说明）：**

- Compose 的 `${VAR:?}` 只拦“未设置/空值”，不判断强弱。
- 弱值、默认值、占位串、非法 Fernet 格式，一律由应用 `validate_secret_settings()` 在启动时拦截。
- 因此 `.env.example` 里的 `JWT_SECRET=change-me-in-prod` 能通过 Compose 插值，但会被应用拒绝——这是预期行为，不是配置失效。

**5.1.2 调用点**

- `app/main.py:create_app()` 第一行 `validate_secret_settings(settings)`；失败让 uvicorn 以非零退出。
- `app/worker.py` 的 `worker_process_init`（当前 `worker.py:253` 附近）调用一次；worker 进程不满足时退出。
- 不在 `get_settings()` 内做校验：alembic、seed 脚本、离线工具不应被 API 的启动策略绑死。

**5.1.3 移除派生（`app/core/crypto.py`）**

- 删除 `hashlib`/`base64` 派生分支。
- `get_fernet()` 在 `secret_encryption_key` 为空时抛 `RuntimeError("SECRET_ENCRYPTION_KEY is required")`；格式非法时也抛 `RuntimeError`（附配置名，不打印 key 值）。
- 模块 docstring 改为“密钥只能来自独立配置”，不再描述派生优先级。

**5.1.4 测试夹具（`backend/tests/conftest.py`）**

在文件最顶部、任何 `from app...` 之前：

```python
import os

os.environ["ENV"] = "test"  # 测试必须是 test 环境，不能被外部 shell 的 ENV=dev 覆盖
os.environ.setdefault("JWT_SECRET", "test-jwt-secret-0123456789abcdef0123456789")
os.environ.setdefault("SECRET_ENCRYPTION_KEY", "IBY1pyFmYnlOPALuciV6j_e86a9dMpR3L4du8iyw6P8=")
```

要求：

- `ENV` 强制覆盖为 `test`：测试绝不能继承开发/生产环境标识。
- 两个密钥用 `setdefault`：CI 已有的 `JWT_SECRET` 保持不变，只补缺失的 `SECRET_ENCRYPTION_KEY`。
- 上面的 Fernet key 是 test-only，注释标明“禁止在任何非测试环境复用”。
- conftest 在 app 导入前执行，自身不需要清缓存；但**任何把环境改回 dev/默认值来测 fail-fast 的用例**必须使用独立 fixture：
  1. setup：`monkeypatch.setenv(...)` 后 `get_settings.cache_clear()`；
  2. teardown：先 `get_settings.cache_clear()`，再让 `monkeypatch` 恢复环境变量（fixture 依赖 `monkeypatch` 时，teardown 自然先于环境恢复执行）；
  3. 断言结束后 `with pytest.raises(...)` 之外不得留下 dev 版 Settings 缓存。
- 禁止在模块级直接改 `os.environ` 且不清缓存；这会污染同一 pytest 进程里的后续用例。

**5.1.5 Compose 与示例环境**

`docker/compose/docker-compose.yml` 的 api/worker/scheduler 三个 environment 块各加：

```yaml
      JWT_SECRET: ${JWT_SECRET:?JWT_SECRET must be set (no default)}
      SECRET_ENCRYPTION_KEY: ${SECRET_ENCRYPTION_KEY:?SECRET_ENCRYPTION_KEY must be set (no default)}
```

- 两个变量同时使用 `:?`，不写 `:-` 默认；未设置或空值都失败。
- Compose 在 profile/服务选择**之前**就对整份文件做插值：即使只起 postgres/redis，也会解析 api/worker/scheduler 的 environment。因此“仅起基础依赖”的命令必须带 `--env-file docker/compose/.env.example`（或显式 export 两个变量）。
- 验收命令见 §7 第 4 条；`make up` 已带 `--env-file`，不受影响。
- `make app` 使用 `.env.example` 时会通过 Compose 插值，但 api 容器会在启动校验处退出（`compose up -d` 本身仍返回 0，随后 healthcheck 失败）；这是预期行为，先覆盖两个变量再启动。
- `docker/compose/.env.example` 增加：
  - `SECRET_ENCRYPTION_KEY=IBY1pyFmYnlOPALuciV6j_e86a9dMpR3L4du8iyw6P8=`（demo-only，注释“仅本地演示，部署必须覆盖；生成命令 `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`”）。
  - 在 `JWT_SECRET` 行上方补一句“示例值会被应用启动校验拒绝，仅用于让 Compose 通过插值”。
- `README.md` 只做两处最小同步：§8.2 补“两个变量必须显式提供、`ENV=test` 才豁免”；§8.4 第 1 步的 compose 命令补 `--env-file docker/compose/.env.example`。

### 5.2 租户纵深校验

`app/api/deps.py` 加载 user 后：

```python
    if user is None or user.status != "active" or user.tenant_id != tenant_id:
        reset_tenant_id(token)
        raise Unauthorized("用户不可用")
```

- 不一致与“用户不存在/停用”使用同一个 401 文案，避免泄露“该用户属于哪个租户”。
- 先 `reset_tenant_id` 再抛，保持现有失败清理约定。
- 不新增错误码；不改变 token 解析顺序。

### 5.3 登出吊销 refresh token

**5.3.1 请求模型（`app/schemas/auth.py`）**

```python
class LogoutRequest(BaseModel):
    refresh_token: str | None = None
```

**5.3.2 路由（`app/api/v1/auth.py`）**

```python
async def logout(
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
    payload: LogoutRequest | None = None,
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    ...
    await AuthService(session).logout(
        creds.credentials,
        payload.refresh_token if payload else None,
    )
```

- `payload` 默认 `None`：旧客户端不带 body 仍然 200。
- 参数顺序保持 `creds` 第一，避免改变依赖解析语义。

**5.3.3 服务（`app/services/auth_service.py`）**

- `logout(self, access_token: str, refresh_token: str | None = None)`。
- 抽出 `_deny_token(token, *, expected_typ, max_ttl_seconds)`：
  - `decode_token` 失败 → 直接返回（幂等）。
  - `payload["typ"] != expected_typ` → 返回，不 deny（防止把 access 当 refresh 或反之）。
  - `ttl = exp - now`，写入 `deny(jti, max(1, min(ttl, max_ttl_seconds)))`。
- access 的 `max_ttl_seconds = access_token_minutes * 60`；refresh 的 `max_ttl_seconds = refresh_token_days * 86400`。
- 不改变 `deny/is_denied` 的 fail-open 语义。

**5.3.4 兼容与残留窗口（必须写进 docstring 与规格）**

- 旧客户端不传 `refresh_token`：access 立即失效；refresh token 仍可用到自然过期（最长 `REFRESH_TOKEN_DAYS`）。这是本 PR 明确接受的残留窗口，后续由 refresh rotation 关闭。
- 传入非法/过期/类型不符的 refresh token：access 仍撤销，refresh 忽略，不返回错误（幂等登出）。

### 5.4 CI 测试收集依赖

- `backend/requirements.txt` 在 `jinja2` 后加 `pillow>=10.4`（仓库约定“下限固定，其余最新兼容”）。
- 不改 `ci.yml`：它安装 requirements.txt 即可获得 Pillow。
- 本地若已有旧环境，先 `pip install -r backend/requirements.txt` 再收集。

## 6. 测试计划（红 → 绿）

### 6.1 新增测试

**`backend/tests/unit/test_secret_policy.py`**

| 用例 | 期望 |
|---|---|
| `test_default_jwt_secret_rejected_in_dev` | `Settings(env="dev", jwt_secret="dev-only-change-me", secret_encryption_key="IBY1pyFmYnlOPALuciV6j_e86a9dMpR3L4du8iyw6P8=")` → `RuntimeError`，消息含 `JWT_SECRET` |
| `test_empty_encryption_key_rejected_in_dev` | 合法 jwt + 空 key → `RuntimeError`，消息含 `SECRET_ENCRYPTION_KEY` |
| `test_invalid_fernet_key_rejected` | key 非 Fernet 格式 → `RuntimeError`，消息不包含 key 明文 |
| `test_test_env_is_exempt` | `Settings(env="test", jwt_secret="", secret_encryption_key="")` → 不抛 |
| `test_crypto_requires_explicit_key` | 清空 key 调 `encrypt_key("x")` → `RuntimeError`；设置合法 key → 可加解密 |
| `test_create_app_fail_fast_is_isolated` | 用 fixture 把 `ENV=dev` + 默认/空密钥写入环境，`get_settings.cache_clear()` 后调 `create_app()` → `RuntimeError`；teardown 清缓存并恢复环境后，下一个用例的 `get_settings().env == "test"` |

**`backend/tests/integration/test_tenant_binding.py`**

| 用例 | 期望 |
|---|---|
| `test_token_tid_mismatch_is_rejected` | 用 admin 的 `sub` + `OTHER_TENANT` 的 `tid` 签 access token，请求 `/api/v1/auth/me` → 401 |
| `test_matching_tid_still_works` | 正常登录 token → `/auth/me` 200（防误杀） |

**`backend/tests/integration/test_logout_refresh.py`**

| 用例 | 期望 |
|---|---|
| `test_logout_denies_refresh_token` | 登录 → 带 body 登出 → 用原 refresh 调 `/auth/refresh` → 401 |
| `test_logout_without_body_still_revokes_access` | 登录 → 无 body 登出 → 原 access 请求 `/auth/me` → 401 |
| `test_logout_ignores_wrong_token_type` | 登录两次得到两个 access；header 用 A，body 放 B（access）→ 登出 200；A 之后 401，B 仍可请求（类型不符被忽略，不误撤销） |

Redis 不可用时按现有 `test_auth_flow.py` 的方式 `pytest.skip`；CI 有 Redis，必须真实执行。

### 6.2 RED 证据要求

实施者必须先只提交测试，运行并保存真实失败输出（不是描述）。预期失败：

- 新增密钥测试：`RuntimeError` 未发生（校验函数不存在 → ImportError 也可接受，但实现时应先建空函数让测试因断言失败）。
- 租户测试：返回 200 而非 401。
- 登出测试：refresh 仍返回 200。

**缓存与环境隔离（必须遵守）：**

- 任何 `monkeypatch.setenv` 改 `ENV`/密钥的用例，进入时 `get_settings.cache_clear()`，结束时（fixture teardown）再 `cache_clear()`，再让 `monkeypatch` 恢复变量。
- 用例之间不得共享 dev 版 `Settings`；`test_create_app_fail_fast_is_isolated` 必须在失败用例之后紧接一个断言 `get_settings().env == "test"` 的用例（或同一用例 finally 内断言），证明缓存已恢复。
- 禁止在模块顶层改 `os.environ`。

### 6.3 GREEN 后目标子集

```bash
cd backend
/f/Anaconda_env/edgepilot/python -m pytest tests/unit/test_secret_policy.py \
  tests/integration/test_tenant_binding.py tests/integration/test_logout_refresh.py -q
/f/Anaconda_env/edgepilot/python -m pytest tests/integration/test_workflows_api.py \
  tests/integration/test_heartbeat.py tests/integration/test_audit_and_rate_limit.py -q
/f/Anaconda_env/edgepilot/python -m pytest tests --collect-only -q
```

明确不跑 backend 全量；输出里必须写明这一点。

## 7. 验收标准

1. 上述新增测试从红到绿，目标子集与 `--collect-only` 全绿。
2. `git diff --stat` 只包含 §3 第 5 条允许的文件。
3. `git diff` 中不含 `OmniHarness/`、`workflow/`、`messaging/`、`web/`。
4. Compose 双向验证（必须真实执行并贴输出）：
   - **带 env-file**：`docker compose -f docker/compose/docker-compose.yml --env-file docker/compose/.env.example config -q` → 退出 0；仅起基础依赖 `... --env-file docker/compose/.env.example up -d postgres redis rabbitmq mosquitto` → 退出 0，且 `docker compose ps` 只出现基础设施服务。
   - **不带 env-file 且未 export**：`env -u JWT_SECRET -u SECRET_ENCRYPTION_KEY docker compose -f docker/compose/docker-compose.yml config -q` → 非零退出，错误信息指向 `JWT_SECRET`/`SECRET_ENCRYPTION_KEY` 缺失。
   - 证明：Compose 只防缺失/空值；`change-me-in-prod` 能通过插值，但 `create_app()` 在 dev 环境仍会拒绝（用例 `test_create_app_fail_fast_is_isolated` 覆盖）。
5. 新增测试无 Settings 缓存泄漏：在 fail-fast 用例之后运行任一普通用例，`get_settings().env` 必须为 `test`。
6. 文档中明确写出残留窗口：旧客户端不传 refresh 时 refresh 仍有效至过期。
7. 交付报告包含：`git diff --stat`、每个修改点 `file:line`、实际命令/退出码/结果、未跑全量的声明。

## 8. 风险与回滚

| 风险 | 影响 | 缓解 |
|---|---|---|
| `ENV` 未设为 test 的本地脚本启动 API 失败 | 开发不便 | README §8.2/§8.4 两处最小说明；`.env.example` 提供可插值占位 |
| fail-fast 用例污染 Settings 缓存 | 后续用例异常 | fixture 内 `cache_clear` 前后各一次 + 恢复用例断言 |
| CI 未设置 `SECRET_ENCRYPTION_KEY` | 测试收集失败 | conftest 顶部 `setdefault` 固定测试 key |
| 已有单测直接调用 `create_app()` | 被 fail-fast 拦住 | conftest 先设 `ENV=test`；这是预期行为 |
| `:?` 让未带 env 的 `docker compose up` 失败 | 部署习惯变化 | 这是本 PR 的目的；`.env.example` 与 README 同步 |
| refresh 撤销 TTL 取错上限 | token 过早/过晚失效 | 按 token 类型分别 clamp，测试覆盖 |

回滚：四个改动点均可独立 revert；`crypto.py` 的派生路径删除属于不可逆的安全修复，回滚需同时回滚 config 校验，不建议只回滚一半。

## 9. 与总审查文档的对账

| 总审查条目 | 本 PR 处置 | 备注 |
|---|---|---|
| §1.3 #1 / §10 #1 密钥默认值 | 修复 | 启动 fail-fast + 移除派生 + Compose 显式注入 |
| §1.3 #3 / §10 #3 登出不撤销 refresh | 修复 | 可选 body；旧客户端残留窗口写进规格 |
| §1.3 #5 / §10 #5 `tid` 未比对 | 修复 | 不一致 401，文案与“用户不可用”统一 |
| §1.3 #23 / §10 #23 Pillow/CI 收集 | 修复 | requirements 补 Pillow，不改 CI 结构 |
| §1.3 #4 登录无限流 | **不修** | 本 PR 非目标；审查中保持开放 |
| §10 #11 多租户 email 歧义 | **不修** | 需要产品决策，非本 PR |
| §10 #12 DAG 汇合语义 | **不修** | 工作流引擎硬禁区 |

结论：本 PR 只关闭 4 个点，不宣称“后端安全全部修复”。

## 10. 提交建议

四个提交，按红→绿顺序：

1. `test(security): cover secret policy and tenant binding`
2. `fix(security): require explicit secrets and tenant-matched tokens`
3. `test(auth): cover refresh revocation on logout`
4. `fix(auth): revoke refresh token on logout` + `build(deps): add Pillow for test collection`

每个提交信息里写清“未跑全量”。
