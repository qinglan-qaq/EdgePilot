"""视觉链路 Trace（TDD red 阶段）。

设计来源：``docs/specs/2026-12-01-vision-closed-loop-design.md`` §5.2、§13.2。

一次成功入库应当留下**一条** ``source=vision_task`` 的 Trace，根 span 为
``vision.task.<uid>``，下挂 upload / inference / events / trigger 四段；
``vision_tasks.trace_id`` 落库。重放不新建，artifact 校验失败也要留下
failed 状态的 Trace——推理与事件生成必须能在既有 Trace 体系里被看到。
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from app.core.config import get_settings
from app.core.tenancy import reset_tenant_id, set_tenant_id
from app.observability import get_tracer, reset_tracer
from app.services import vision_result_service as result_service_module
from app.services.vision_result_service import VisionResultService
from app.services.vision_storage import ArtifactMissing
from app.services.vision_task_service import VisionTaskService
from app.services.vision_trigger_service import TriggerOutcome
from tests.conftest import TENANT
from tests.integration.test_vision_completion import _person_artifact, _prepare

STAGES = {"vision.upload", "vision.inference", "vision.events", "vision.trigger"}


@pytest.fixture(autouse=True)
def tenant_context():
    token = set_tenant_id(TENANT)
    yield
    reset_tenant_id(token)


@pytest.fixture
def vision_storage_root(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "vision_storage_dir", str(tmp_path))
    return tmp_path


@pytest.fixture(autouse=True)
def fake_trigger(monkeypatch):
    """本文件只验证 Trace 形状；联动结果用稳定的 triggered 占位。"""

    async def _trigger(self, task, result):
        return TriggerOutcome(status="triggered", workflow_run_id=123, error=None)

    monkeypatch.setattr(result_service_module.VisionTriggerService, "trigger", _trigger)


@pytest.fixture
def trace_collector(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "obs_enabled", True)
    monkeypatch.setattr(settings, "obs_sample_rate", 1.0)
    # 不启动后台 flush：用例直接读尚未落库的队列。
    monkeypatch.setattr(settings, "obs_flush_ms", 60_000)
    monkeypatch.setattr(settings, "obs_batch_size", 100_000)
    reset_tracer()
    try:
        yield get_tracer().collector
    finally:
        reset_tracer()


async def test_ingest_records_one_trace_with_four_stage_spans(
    session, vision_storage_root, trace_collector
):
    artifact = _person_artifact(str(uuid.uuid4()))
    task, state, _ = await _prepare(session, vision_storage_root, artifact)

    await VisionResultService(session).ingest(task, state)

    records = trace_collector.pending()
    starts = [record for record in records if record["kind"] == "trace.start"]
    assert len(starts) == 1
    assert starts[0]["source"] == "vision_task"
    trace_id = starts[0]["trace_id"]
    assert len(trace_id) == 32
    # 读库值而非会话内属性：trace_id 必须随 _mark_failed/完成提交真正落库。
    await session.refresh(task)
    assert task.trace_id == trace_id

    root_span = f"vision.task.{task.task_uid}"
    # 根 span 在 start_trace 时写出 open；子 span 只在 close 时写出。
    spanned = [
        record
        for record in records
        if record["kind"] in ("span.open", "span.close")
    ]
    assert {record["name"] for record in spanned} == STAGES | {root_span}
    assert {
        record["span_type"]
        for record in spanned
        if record["name"] in STAGES
    } == {"vision"}

    trigger = next(
        record
        for record in records
        if record["kind"] == "span.close" and record["name"] == "vision.trigger"
    )
    assert trigger["metadata"]["workflow_run_id"] == 123
    assert trigger["output"]["workflow_run_id"] == 123

    closes = [record for record in records if record["kind"] == "trace.close"]
    assert len(closes) == 1
    assert closes[0]["status"] == "succeeded"
    assert closes[0]["trace_id"] == trace_id


async def test_reingest_does_not_create_a_second_trace(
    session, vision_storage_root, trace_collector
):
    artifact = _person_artifact(str(uuid.uuid4()))
    task, state, _ = await _prepare(session, vision_storage_root, artifact)
    service = VisionResultService(session)

    await service.ingest(task, state)
    first_trace_id = task.trace_id
    trace_collector.pending()  # 丢弃首轮的记录

    await service.ingest(task, state)

    records = trace_collector.pending()
    assert [r for r in records if r["kind"] == "trace.start"] == []
    assert task.trace_id == first_trace_id


async def test_artifact_failure_closes_trace_as_failed(
    session, vision_storage_root, trace_collector
):
    artifact = _person_artifact(str(uuid.uuid4()))
    task, state, artifact_path = await _prepare(session, vision_storage_root, artifact)
    artifact_path.unlink()

    with pytest.raises(ArtifactMissing):
        await VisionResultService(session).ingest(task, state)

    records = trace_collector.pending()
    closes = [record for record in records if record["kind"] == "trace.close"]
    assert len(closes) == 1
    assert closes[0]["status"] == "failed"
    assert task.trace_id is not None
    assert len(task.trace_id) == 32


async def test_retry_after_artifact_failure_records_a_new_trace(
    session, vision_storage_root, trace_collector, monkeypatch
):
    """artifact 失败留 failed Trace；重试必须清掉指针，成功入库再建新 Trace。"""
    artifact = _person_artifact(str(uuid.uuid4()))
    task, state, artifact_path = await _prepare(session, vision_storage_root, artifact)
    payload = artifact_path.read_bytes()
    artifact_path.unlink()

    with pytest.raises(ArtifactMissing):
        await VisionResultService(session).ingest(task, state)

    failed_records = trace_collector.pending()
    failed_closes = [record for record in failed_records if record["kind"] == "trace.close"]
    assert len(failed_closes) == 1
    assert failed_closes[0]["status"] == "failed"
    await session.refresh(task)
    failed_trace_id = task.trace_id
    assert failed_trace_id is not None

    # 走真实 retry 复位逻辑，只屏蔽派发，避免测试触达真实推理服务。
    async def _no_dispatch(self, task, storage, client):
        return None

    monkeypatch.setattr(VisionTaskService, "_dispatch", _no_dispatch)
    operator = SimpleNamespace(tenant_id=TENANT, email="ops@edgepilot.local")
    await VisionTaskService(session).retry(task.task_uid, operator)

    await session.refresh(task)
    assert task.status == "pending"
    assert task.trace_id is None, "重试必须清掉上一轮失败的 trace 指针"

    artifact_path.write_bytes(payload)
    await VisionResultService(session).ingest(task, state)

    records = trace_collector.pending()
    starts = [record for record in records if record["kind"] == "trace.start"]
    assert len(starts) == 1
    assert starts[0]["source"] == "vision_task"
    assert starts[0]["trace_id"] != failed_trace_id
    await session.refresh(task)
    assert task.trace_id == starts[0]["trace_id"]
    closes = [record for record in records if record["kind"] == "trace.close"]
    assert len(closes) == 1
    assert closes[0]["status"] == "succeeded"
