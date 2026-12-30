"""FULL 采集模式权限门禁、查看审计与非 FULL 回退的集成测试。"""

import json

import pytest
from sqlalchemy import select, text

from app.core.config import get_settings
from app.core.security import hash_password
from app.models.audit import AuditLog
from app.models.user import User
from tests.conftest import PASSWORD, TENANT, auth_headers, login_token
from tests.integration.observability.conftest import AGENT_ID, ROOT_ID

TRACE_URL = "/api/v1/observability/traces"
SPAN_URL = "/api/v1/observability/spans"
FULL_TRACE_ID = "f" * 32
FULL_ROOT_ID = "1" * 16
FULL_SPAN_ID = "2" * 16
SECRET = "sk-live-fully-secret-123456"
OPERATOR_EMAIL = "obs-operator@edgepilot.local"


async def _seed_full_trace(session, *, capture_mode: str = "FULL") -> None:
    await session.execute(
        text(
            "INSERT INTO traces (trace_id, tenant_id, name, source, status,"
            " input, output, total_spans, start_time, capture_mode)"
            " VALUES (:t, :ten, 'full', 'test', 'succeeded', CAST(:i AS jsonb),"
            " CAST(:o AS jsonb), 2, now(), :mode)"
        ),
        {
            "t": FULL_TRACE_ID,
            "ten": TENANT,
            "i": json.dumps({"prompt": SECRET}),
            "o": json.dumps({"answer": "ok"}),
            "mode": capture_mode,
        },
    )
    for span_id, parent, name, span_type in [
        (FULL_ROOT_ID, None, "wf", "workflow"),
        (FULL_SPAN_ID, FULL_ROOT_ID, "agent.device", "agent"),
    ]:
        await session.execute(
            text(
                "INSERT INTO spans (span_id, tenant_id, trace_id, parent_span_id,"
                " name, span_type, status, input, start_time)"
                " VALUES (:s, :ten, :t, :p, :n, :ty, 'succeeded',"
                " CAST(:i AS jsonb), now())"
            ),
            {
                "s": span_id,
                "ten": TENANT,
                "t": FULL_TRACE_ID,
                "p": parent,
                "n": name,
                "ty": span_type,
                "i": json.dumps({"api_key": SECRET}),
            },
        )
    await session.execute(
        text(
            "INSERT INTO trace_events (trace_id, tenant_id, span_id, event_type,"
            " event_data, sequence_number, created_at)"
            " VALUES (:t, :ten, :s, 'tool_started', CAST(:d AS jsonb), 1, now())"
        ),
        {
            "t": FULL_TRACE_ID,
            "ten": TENANT,
            "s": FULL_SPAN_ID,
            "d": json.dumps({"note": SECRET}),
        },
    )


@pytest.fixture
async def operator_token(client, seeded_users, session):
    session.add(
        User(
            tenant_id=TENANT,
            email=OPERATOR_EMAIL,
            password_hash=hash_password(PASSWORD),
            display_name="Operator",
            role="operator",
            status="active",
        )
    )
    await session.flush()
    return await login_token(client, OPERATOR_EMAIL)


async def _full_audits(session) -> list[AuditLog]:
    return list(
        (
            await session.scalars(
                select(AuditLog).where(
                    AuditLog.action == "observability.trace.full_view"
                )
            )
        ).all()
    )


@pytest.mark.asyncio
async def test_viewer_cannot_read_full_trace_surfaces(
    client, viewer_token, session
):
    await _seed_full_trace(session)
    urls = [
        f"{TRACE_URL}/{FULL_TRACE_ID}",
        f"{TRACE_URL}/{FULL_TRACE_ID}/tree",
        f"{TRACE_URL}/{FULL_TRACE_ID}/spans",
        f"{TRACE_URL}/{FULL_TRACE_ID}/events",
        f"{TRACE_URL}/{FULL_TRACE_ID}/stream",
        f"{SPAN_URL}/{FULL_SPAN_ID}",
        f"{SPAN_URL}/{FULL_SPAN_ID}/children",
    ]
    for url in urls:
        r = await client.get(url, headers=auth_headers(viewer_token))
        assert r.status_code == 403, url
        assert r.json()["code"] == 403, url


@pytest.mark.asyncio
async def test_admin_can_view_full_trace_and_audit_has_no_body(
    client, admin_token, session, monkeypatch
):
    await _seed_full_trace(session)
    settings = get_settings()
    monkeypatch.setattr(settings, "obs_capture_mode", "FULL")
    monkeypatch.setattr(settings, "env", "test")

    detail = await client.get(
        f"{TRACE_URL}/{FULL_TRACE_ID}", headers=auth_headers(admin_token)
    )
    assert detail.status_code == 200, detail.text
    assert detail.json()["data"]["capture_mode"] == "FULL"
    assert detail.json()["data"]["input"] == {"prompt": SECRET}

    events = await client.get(
        f"{TRACE_URL}/{FULL_TRACE_ID}/events", headers=auth_headers(admin_token)
    )
    assert events.status_code == 200, events.text
    assert events.json()["data"][0]["event_data"] == {"note": SECRET}

    audits = await _full_audits(session)
    endpoints = {row.detail["endpoint"] for row in audits if row.detail}
    assert {"trace_detail", "trace_events"} <= endpoints
    for row in audits:
        assert SECRET not in json.dumps(row.detail, ensure_ascii=False)
        assert set(row.detail) == {"trace_id", "capture_mode", "endpoint"}
        assert row.resource_type == "trace"


@pytest.mark.asyncio
async def test_operator_can_view_full_trace(
    client, operator_token, session, monkeypatch
):
    await _seed_full_trace(session)
    settings = get_settings()
    monkeypatch.setattr(settings, "obs_capture_mode", "FULL")
    monkeypatch.setattr(settings, "env", "test")

    r = await client.get(
        f"{TRACE_URL}/{FULL_TRACE_ID}", headers=auth_headers(operator_token)
    )
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_admin_stream_view_is_audited(client, admin_token, session, monkeypatch):
    await _seed_full_trace(session)
    settings = get_settings()
    monkeypatch.setattr(settings, "obs_capture_mode", "FULL")
    monkeypatch.setattr(settings, "env", "test")

    async def _fake_stream(*_args, **_kwargs):
        yield "event: done\ndata: {}\n\n"

    monkeypatch.setattr(
        "app.observability.api.traces.stream_trace_events", _fake_stream
    )
    r = await client.get(
        f"{TRACE_URL}/{FULL_TRACE_ID}/stream", headers=auth_headers(admin_token)
    )
    assert r.status_code == 200, r.text
    assert "event: done" in r.text
    endpoints = {row.detail["endpoint"] for row in await _full_audits(session)}
    assert "trace_stream" in endpoints


@pytest.mark.asyncio
async def test_full_view_requires_explicit_switch_and_non_dev_env(
    client, admin_token, session, monkeypatch
):
    await _seed_full_trace(session)
    settings = get_settings()

    monkeypatch.setattr(settings, "obs_capture_mode", "REDACTED")
    monkeypatch.setattr(settings, "env", "test")
    r = await client.get(
        f"{TRACE_URL}/{FULL_TRACE_ID}", headers=auth_headers(admin_token)
    )
    assert r.status_code == 403, r.text

    monkeypatch.setattr(settings, "obs_capture_mode", "FULL")
    monkeypatch.setattr(settings, "env", "dev")
    r = await client.get(
        f"{TRACE_URL}/{FULL_TRACE_ID}", headers=auth_headers(admin_token)
    )
    assert r.status_code == 403, r.text


@pytest.mark.asyncio
async def test_viewer_still_reads_non_full_trace_without_audit(
    client, viewer_token, session, seeded_trace
):
    await session.execute(
        text("UPDATE traces SET capture_mode = 'METADATA' WHERE trace_id = :t"),
        {"t": seeded_trace},
    )
    r = await client.get(
        f"{TRACE_URL}/{seeded_trace}", headers=auth_headers(viewer_token)
    )
    assert r.status_code == 200, r.text
    assert r.json()["data"]["capture_mode"] == "METADATA"
    assert await _full_audits(session) == []
