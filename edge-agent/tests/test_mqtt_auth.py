from __future__ import annotations

from edge_agent.config import AgentConfig, load_config
from edge_agent.mqtt_client import MqttClient
from edge_agent.outbox import Outbox


class RecordingClient:
    def __init__(self) -> None:
        self.credentials = None
        self.will = None
        self.on_connect = None
        self.on_disconnect = None
        self.on_message = None

    def will_set(self, *args, **kwargs):
        self.will = (args, kwargs)

    def reconnect_delay_set(self, *args, **kwargs):
        pass

    def username_pw_set(self, username, password=None):
        self.credentials = (username, password)


def test_load_config_reads_mqtt_credentials():
    cfg = load_config(node_key="n1", env={"MQTT_USERNAME": "u1", "MQTT_PASSWORD": "p1"})
    assert cfg.mqtt_username == "u1"
    assert cfg.mqtt_password == "p1"


def test_mqtt_client_sets_credentials_when_configured(tmp_path):
    fake = RecordingClient()
    cfg = AgentConfig(
        node_key="n1",
        mqtt_username="u1",
        mqtt_password="p1",
        outbox_path=tmp_path / "outbox.sqlite3",
    )
    outbox = Outbox(tmp_path / "outbox.sqlite3")
    try:
        MqttClient(cfg, outbox, client_factory=lambda client_id: fake)
        assert fake.credentials == ("u1", "p1")
    finally:
        outbox.close()
