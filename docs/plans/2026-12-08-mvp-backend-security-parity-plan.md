# MVP 后端安全一致性实施计划（PR-1）

> **For agentic workers:** 按任务顺序执行；每个任务先红后绿，独立提交。步骤用 `- [ ]` 跟踪。

**Goal:** 关闭四个上线阻断级问题：密钥默认值、租户 `tid` 未校验、登出不撤销 refresh、CI 缺 Pillow。

**Architecture:** 在 `create_app()`/worker 启动处增加密钥策略校验；`crypto.py` 只接受显式 `SECRET_ENCRYPTION_KEY`；`deps.py` 增加租户一致性；登出增加可选 refresh body 并入 denylist。

**Tech Stack:** Python 3.11、FastAPI、Pydantic v2、pytest、Docker Compose。

**Spec:** `docs/specs/2026-12-08-mvp-backend-security-parity-spec.md`（权威；冲突以 spec 为准）

## Global Constraints

- 分支：`fix/mvp-backend-security-parity`，基线 `c3f7504`。
- 禁止修改 `OmniHarness/`、`backend/app/workflow/`、`backend/app/messaging/`、`web/`。
- 只允许修改 spec §3 第 5 条列出的文件。
- 测试 Python：`/f/Anaconda_env/edgepilot/python`（工作目录 `backend/`）。
- 不跑 backend 全量；报告里必须写明。
- 每个红灯用例必须先真实失败，再实现。

---

### Task 1: 密钥策略 + 移除 Fernet 派生 + 测试隔离

**Files:**
- Modify: `backend/tests/conftest.py`（顶部环境引导）
- Modify: `backend/app/core/config.py`
- Modify: `backend/app/core/crypto.py`
- Modify: `backend/app/main.py`（`create_app` 开头调用）
- Modify: `backend/app/worker.py`（`worker_process_init` 调用）
- Create: `backend/tests/unit/test_secret_policy.py`

**Interfaces:**
- Produces: `validate_secret_settings(settings: Settings | None = None) -> None`；`get_fernet()` 在无 key 时抛 `RuntimeError`。

- [ ] **Step 1: 写失败测试**

`test_secret_policy.py` 覆盖 spec §6.1 的前六行，至少包含：

```python
def test_default_jwt_secret_rejected_in_dev():
    from app.core.config import Settings, validate_secret_settings
    import pytest
    s = Settings(env="dev", jwt_secret="dev-only-change-me",
                 secret_encryption_key="IBY1pyFmYnlOPALuciV6j_e86a9dMpR3L4du8iyw6P8=")
    with pytest.raises(RuntimeError, match="JWT_SECRET"):
        validate_secret_settings(s)

def test_empty_encryption_key_rejected_in_dev():
    ...
def test_invalid_fernet_key_rejected():
    ...
def test_test_env_is_exempt():
    ...
def test_crypto_requires_explicit_key(monkeypatch):
    from app.core.config import get_settings
    monkeypatch.setenv("SECRET_ENCRYPTION_KEY", "")
    get_settings.cache_clear()
    from app.core.crypto import encrypt_key
    import pytest
    with pytest.raises(RuntimeError):
        encrypt_key("x")
```

另加 `test_create_app_fail_fast_is_isolated`：fixture 内 `monkeypatch.setenv("ENV","dev")` + 默认/空密钥，`get_settings.cache_clear()`，`create_app()` 抛 `RuntimeError`；teardown `cache_clear` 并让 monkeypatch 恢复。

- [ ] **Step 2: 跑红**

```bash
cd backend
/f/Anaconda_env/edgepilot/python -m pytest tests/unit/test_secret_policy.py -q
```
预期：ImportError 或断言失败；记录真实输出。

- [ ] **Step 3: 实现**

`config.py`：

```python
_FORBIDDEN_JWT_SECRETS = frozenset(
    {"dev-only-change-me", "change-me-in-prod", "changeme", "secret", "replace-me"}
)
_FORBIDDEN_FERNET_KEYS = frozenset({"change-me", "CHANGE_ME", "replace-me", "REPLACE_ME"})

def validate_secret_settings(settings: Settings | None = None) -> None:
    s = settings or get_settings()
    if s.env.strip().lower() == "test":
        return
    problems: list[str] = []
    if not s.jwt_secret or s.jwt_secret in _FORBIDDEN_JWT_SECRETS:
        problems.append("JWT_SECRET is missing or uses a forbidden default")
    key = s.secret_encryption_key
    if not key or key in _FORBIDDEN_FERNET_KEYS:
        problems.append("SECRET_ENCRYPTION_KEY is missing or a placeholder")
    else:
        from cryptography.fernet import Fernet
        try:
            Fernet(key.encode())
        except Exception:
            problems.append("SECRET_ENCRYPTION_KEY is not a valid Fernet key")
    if problems:
        raise RuntimeError("insecure secret configuration: " + "; ".join(problems))
```

`crypto.py`：删除派生，`get_fernet()` 空 key 抛 `RuntimeError("SECRET_ENCRYPTION_KEY is required")`。

`main.py`：`create_app()` 内 `settings = get_settings()` 之后立刻 `validate_secret_settings(settings)`。
`worker.py`：`worker_process_init` 内调用一次。

`conftest.py` 顶部（任何 app import 之前）：

```python
import os
os.environ["ENV"] = "test"
os.environ.setdefault("JWT_SECRET", "test-jwt-secret-0123456789abcdef0123456789")
os.environ.setdefault("SECRET_ENCRYPTION_KEY", "IBY1pyFmYnlOPALuciV6j_e86a9dMpR3L4du8iyw6P8=")
```

- [ ] **Step 4: 跑绿**

```bash
cd backend
/f/Anaconda_env/edgepilot/python -m pytest tests/unit/test_secret_policy.py -q
```

- [ ] **Step 5: 提交**

```bash
git add backend/app/core/config.py backend/app/core/crypto.py backend/app/main.py \
  backend/app/worker.py backend/tests/conftest.py backend/tests/unit/test_secret_policy.py
git commit -m "fix(security): require explicit secrets at startup"
```

---

### Task 2: Compose 显式注入 + 示例环境 + README 最小同步

**Files:**
- Modify: `docker/compose/docker-compose.yml`（api/worker/scheduler 各加两行）
- Modify: `docker/compose/.env.example`
- Modify: `README.md`（§8.2、§8.4 第 1 步命令）

- [ ] **Step 1: 修改三处 environment**

```yaml
      JWT_SECRET: ${JWT_SECRET:?JWT_SECRET must be set (no default)}
      SECRET_ENCRYPTION_KEY: ${SECRET_ENCRYPTION_KEY:?SECRET_ENCRYPTION_KEY must be set (no default)}
```

- [ ] **Step 2: `.env.example`**

- `JWT_SECRET=change-me-in-prod` 上方注释“示例值会被应用启动校验拒绝”。
- 新增 `SECRET_ENCRYPTION_KEY=IBY1pyFmYnlOPALuciV6j_e86a9dMpR3L4du8iyw6P8=`，注释 demo-only。

- [ ] **Step 3: README**

- §8.2 补两行：两个变量必须显式提供；`ENV=test` 才豁免。
- §8.4 第 1 步命令补 `--env-file docker/compose/.env.example`。

- [ ] **Step 4: 验证 Compose**

```bash
docker compose -f docker/compose/docker-compose.yml --env-file docker/compose/.env.example config -q
docker compose -f docker/compose/docker-compose.yml --env-file docker/compose/.env.example up -d postgres redis rabbitmq mosquitto
env -u JWT_SECRET -u SECRET_ENCRYPTION_KEY docker compose -f docker/compose/docker-compose.yml config -q
```
预期：前两条 0；第三条非 0 且报缺变量。记录输出。

- [ ] **Step 5: 提交**

```bash
git add docker/compose/docker-compose.yml docker/compose/.env.example README.md
git commit -m "fix(config): inject secrets explicitly in compose"
```

---

### Task 3: 租户纵深校验

**Files:**
- Modify: `backend/app/api/deps.py`
- Create: `backend/tests/integration/test_tenant_binding.py`

- [ ] **Step 1: 写红测试**

```python
async def test_token_tid_mismatch_is_rejected(client, admin_token):
    from app.core.security import create_token, decode_token
    from tests.conftest import OTHER_TENANT
    payload = decode_token(admin_token)
    token = create_token(payload["sub"], str(OTHER_TENANT), payload["role"], "access")
    r = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401
```
（`admin_token` 来自 conftest；用 `decode_token` 取 `sub/role`，不额外造 user fixture。）

- [ ] **Step 2: 跑红**：`pytest tests/integration/test_tenant_binding.py -q`，预期 200。

- [ ] **Step 3: 实现**：`deps.py` 的用户可用性判断加 `or user.tenant_id != tenant_id`，先 `reset_tenant_id(token)` 再抛同一 401。

- [ ] **Step 4: 跑绿** 并提交：
```bash
git add backend/app/api/deps.py backend/tests/integration/test_tenant_binding.py
git commit -m "fix(security): reject tokens whose tenant does not match the user"
```

---

### Task 4: 登出吊销 refresh token

**Files:**
- Modify: `backend/app/schemas/auth.py`（新增 `LogoutRequest`）
- Modify: `backend/app/api/v1/auth.py`
- Modify: `backend/app/services/auth_service.py`
- Create: `backend/tests/integration/test_logout_refresh.py`

- [ ] **Step 1: 写红测试**（三条，Redis 不可用则 skip）
- [ ] **Step 2: 跑红**：refresh 仍 200。
- [ ] **Step 3: 实现**

```python
class LogoutRequest(BaseModel):
    refresh_token: str | None = None
```

路由增加 `payload: LogoutRequest | None = None`，调用 `logout(creds.credentials, payload.refresh_token if payload else None)`。
服务增加 `_deny_token(token, expected_typ, max_ttl_seconds)`；access 上限 `access_token_minutes*60`，refresh 上限 `refresh_token_days*86400`；类型不符直接忽略。

- [ ] **Step 4: 跑绿**：
```bash
pytest tests/integration/test_logout_refresh.py -q
```

- [ ] **Step 5: 提交**
```bash
git add backend/app/schemas/auth.py backend/app/api/v1/auth.py \
  backend/app/services/auth_service.py backend/tests/integration/test_logout_refresh.py
git commit -m "fix(auth): revoke refresh token on logout"
```

---

### Task 5: Pillow 依赖 + 收集验证

**Files:**
- Modify: `backend/requirements.txt`

- [ ] **Step 1: 加 `pillow>=10.4`**
- [ ] **Step 2: 安装并验证**
```bash
/f/Anaconda_env/edgepilot/python -m pip install -r backend/requirements.txt
cd backend && /f/Anaconda_env/edgepilot/python -m pytest tests --collect-only -q
```
- [ ] **Step 3: 目标子集**
```bash
pytest tests/unit/test_secret_policy.py tests/integration/test_tenant_binding.py \
  tests/integration/test_logout_refresh.py tests/integration/test_workflows_api.py \
  tests/integration/test_heartbeat.py tests/integration/test_audit_and_rate_limit.py -q
```
- [ ] **Step 4: 提交**
```bash
git add backend/requirements.txt
git commit -m "build(deps): add Pillow for test collection"
```
