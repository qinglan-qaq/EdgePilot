from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "edgepilot"
    env: str = "dev"
    # 本机 5432 已被本地 PostgreSQL 占用；docker compose 里的 PG 映射到 5433
    database_url: str = "postgresql+asyncpg://edgepilot:edgepilot@localhost:5433/edgepilot"
    test_database_url: str = "postgresql+asyncpg://edgepilot:edgepilot@localhost:5433/edgepilot_test"
    redis_url: str = "redis://localhost:6379/0"
    rabbitmq_url: str = "amqp://edgepilot:edgepilot@localhost:5672//"
    # Celery：broker 留空时回退 rabbitmq_url；result backend 留空表示不取结果。
    celery_broker_url: str = ""
    celery_result_backend: str = ""
    # 测试夹具会关闭；生产开启但 enqueue 失败只告警，绝不影响 API。
    celery_enabled: bool = True
    workflow_stale_after_s: int = 60
    workflow_stale_max_requeues: int = 3
    workflow_scan_interval_s: int = 60
    mqtt_host: str = "localhost"
    mqtt_port: int = 1883
    mqtt_username: str = ""
    mqtt_password: str = ""
    # 默认关闭：单元/集成测试与本地 API 不因 broker 缺失而受影响。
    mqtt_enabled: bool = False
    mqtt_dedupe_ttl_seconds: int = 86400
    node_offline_after_s: float = 15.0
    node_sweep_interval_s: float = 5.0

    # ---------------------------------------------------------------- 设备接入适配层
    # 超过该秒数未上报即视为陈旧；允许探测的网段为空时视为全部拒绝。
    device_stale_after_s: float = 900.0
    device_adapter_allow_private: bool = False
    device_allowed_cidrs: str = ""          # 逗号分隔；为空即拒绝
    device_max_concurrent_probes: int = 4
    ffmpeg_binary: str = "ffmpeg"
    ffprobe_binary: str = "ffprobe"

    jwt_secret: str = "dev-only-change-me"
    # 独立的密钥加密密钥（Fernet）；必须由 SECRET_ENCRYPTION_KEY 显式提供，
    # 不再由 jwt_secret 派生。非 test 环境缺失/默认值会在启动时被拒绝。
    secret_encryption_key: str = ""
    jwt_algorithm: str = "HS256"
    access_token_minutes: int = 15
    refresh_token_days: int = 7
    tenant_default_id: str = "00000000-0000-0000-0000-000000000001"

    obs_enabled: bool = False
    obs_capture_mode: str = "REDACTED"  # OFF | METADATA | REDACTED | FULL
    obs_queue_size: int = 10000
    obs_batch_size: int = 200
    obs_flush_ms: int = 500
    obs_sample_rate: float = 1.0
    obs_live_ttl_seconds: int = 3600

    llm_mode: str = "auto"  # real | mock | auto
    llm_fixture_dir: str = "tests/fixtures/llm"
    llm_base_url: str = "https://api.deepseek.com"
    llm_model: str = "deepseek-flash"
    llm_thinking_disabled: bool = True
    deepseek_api_key: str = ""
    rag_service_url: str = ""
    rag_request_timeout_s: float = 30.0
    # 默认 fast：使用基于真实检索分数的轻量融合重排，不加载交叉编码器；
    # neural 保留神经重排（quality 模式），off 完全关闭重排。
    rag_rerank_mode: str = "fast"
    rag_rerank_candidates: int = 8
    rag_rerank_max_chars: int = 384
    rag_embed_batch_size: int = 64
    rag_search_cache_size: int = 256
    rag_search_cache_ttl_s: float = 300.0
    storage_dir: str = "./var"
    snapshot_ttl_days: int = 90
    metrics_enabled: bool = True
    # /metrics 的 Bearer 令牌；为空时端点 fail-closed（404），不裸奔暴露指标。
    metrics_token: str = ""

    # ---------------------------------------------------------------- OmniHarness
    # 默认关闭：关闭时 /harness/* 统一 404，不构造任何控制面 HTTP 客户端。
    harness_enabled: bool = False
    harness_control_url: str = "http://127.0.0.1:8100"
    harness_control_token: str = ""
    harness_control_timeout_s: float = 10.0
    # harness_task 节点：轮询控制面终态的最长等待与间隔。
    harness_task_timeout_s: float = 300.0
    harness_task_poll_s: float = 0.5

    # ---------------------------------------------------------------- Vision Center
    # 推理服务不可用不影响既有模块；关闭后 vision 路由 503、轮询器不启动。
    vision_enabled: bool = True
    vision_service_url: str = "http://127.0.0.1:8001"
    vision_service_token: str = ""
    vision_service_timeout_s: float = 5.0
    vision_poll_interval_s: float = 2.0
    vision_poll_max_failures: int = 30
    vision_poll_backoff_max_s: int = 30
    vision_claim_ttl_s: int = 30
    vision_task_timeout_s: int = 1800
    vision_storage_dir: str = ""
    vision_max_upload_mb: int = 200
    vision_max_video_seconds: int = 900
    vision_target_frames: int = 900
    vision_max_samples: int = 2000
    vision_max_frame_stride: int = 300
    vision_default_conf: float = 0.6
    vision_event_conf: float = 0.6
    vision_event_cooldown_s: int = 5
    vision_trigger_enabled: bool = True
    vision_trigger_workflow_name: str = "视觉事件研判（演示）"
    vision_agent_enabled: bool = True
    vision_agent_once_per_task: bool = True
    vision_max_retries: int = 3
    vision_result_retention_days: int = 90
    vision_model_key: str = "yolo11n"
    vision_media_ttl_s: int = 3600

    @property
    def vision_storage_root(self):
        from pathlib import Path

        if self.vision_storage_dir:
            return Path(self.vision_storage_dir)
        return Path(self.storage_dir) / "vision"


_FORBIDDEN_JWT_SECRETS = frozenset(
    {"dev-only-change-me", "change-me-in-prod", "changeme", "secret", "replace-me"}
)
_FORBIDDEN_FERNET_KEYS = frozenset(
    {
        "change-me",
        "CHANGE_ME",
        "replace-me",
        "REPLACE_ME",
        # 公开示例值（docker/compose/.env.example）必须被拒绝，避免直上生产。
        "IBY1pyFmYnlOPALuciV6j_e86a9dMpR3L4du8iyw6P8=",
    }
)


def validate_secret_settings(settings: Settings | None = None) -> None:
    """非 test 环境必须显式提供两个独立密钥；否则启动即失败。

    职责划分：Compose 的 ``${VAR:?}`` 只拦“未设置/空值”，不判断强弱；
    弱值、默认值、占位串与非法 Fernet 格式一律由本函数在启动时拦截。
    因此 ``.env.example`` 里的 ``JWT_SECRET=change-me-in-prod`` 能通过
    Compose 插值，但会被应用拒绝——这是预期行为。

    只在应用启动处（``create_app`` / worker 进程初始化）调用，不在
    ``get_settings()`` 内校验：alembic、seed 脚本与离线工具不应被 API
    的启动策略绑死。
    """
    s = settings or get_settings()
    if s.env.strip().lower() == "test":
        return

    problems: list[str] = []
    if not s.jwt_secret or s.jwt_secret in _FORBIDDEN_JWT_SECRETS:
        problems.append("JWT_SECRET is missing/default")

    key = s.secret_encryption_key
    if not key or key in _FORBIDDEN_FERNET_KEYS:
        problems.append("SECRET_ENCRYPTION_KEY is missing or a placeholder")
    else:
        from cryptography.fernet import Fernet

        try:
            Fernet(key.encode())
        except Exception:  # noqa: BLE001 - 只报告配置名，不打印 key 值
            problems.append("SECRET_ENCRYPTION_KEY is not a valid Fernet key")

    if s.mqtt_enabled and (not s.mqtt_username or not s.mqtt_password):
        problems.append("MQTT_USERNAME/MQTT_PASSWORD are required when MQTT_ENABLED=true")

    if problems:
        raise RuntimeError("insecure secret configuration: " + "; ".join(problems))


@lru_cache
def get_settings() -> Settings:
    return Settings()
