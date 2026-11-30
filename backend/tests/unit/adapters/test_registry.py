import pytest

from app.adapters.base import AdapterError, BaseDriver, ProbeResult
from app.adapters.registry import AdapterRegistry


class _Drv(BaseDriver):
    protocol = "simulated"
    capabilities = frozenset({"device.health"})

    async def _probe(self, cfg):
        return ProbeResult(ok=True)


def test_duplicate_protocol_is_rejected():
    reg = AdapterRegistry([_Drv()])
    with pytest.raises(ValueError):
        reg.register(_Drv())


def test_unknown_protocol_reports_connection_not_configured():
    reg = AdapterRegistry([])
    with pytest.raises(AdapterError) as exc:
        reg.get("rtsp")
    assert exc.value.code == "connection_not_configured"
