import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import get_settings
from app.main import create_app

TOKEN = "test-metrics-token-0123456789"


@pytest.fixture
def metrics_app(monkeypatch):
    def _make(*, token: str | None = TOKEN, enabled: bool = True):
        if token is None:
            monkeypatch.delenv("METRICS_TOKEN", raising=False)
        else:
            monkeypatch.setenv("METRICS_TOKEN", token)
        monkeypatch.setenv("METRICS_ENABLED", "true" if enabled else "false")
        get_settings.cache_clear()
        return create_app()

    yield _make
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_metrics_requires_bearer_token(metrics_app):
    app = metrics_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        response = await c.get("/metrics")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_metrics_rejects_wrong_token(metrics_app):
    app = metrics_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        response = await c.get("/metrics", headers={"Authorization": "Bearer wrong-token"})
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_metrics_exposes_prometheus_text_with_token(metrics_app):
    app = metrics_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        await c.get("/health")
        response = await c.get("/metrics", headers={"Authorization": f"Bearer {TOKEN}"})
    assert response.status_code == 200
    assert "# HELP http_request_total" in response.text
    assert 'http_request_total{' in response.text
    assert 'status="200"' in response.text


@pytest.mark.asyncio
async def test_metrics_disabled_returns_404(metrics_app):
    app = metrics_app(enabled=False)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        response = await c.get("/metrics", headers={"Authorization": f"Bearer {TOKEN}"})
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_metrics_without_configured_token_fails_closed(metrics_app):
    app = metrics_app(token=None)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        response = await c.get("/metrics")
    assert response.status_code == 404
