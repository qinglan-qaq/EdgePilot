from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone


@dataclass
class FakeContainer:
    labels: dict[str, str]
    image: str
    status: str = "created"
    id: str = field(default_factory=lambda: uuid.uuid4().hex)

    def start(self) -> None:
        self.status = "running"

    def stop(self, timeout: int = 10) -> None:
        self.status = "stopped"

    def remove(self, force: bool = False) -> None:
        self.status = "removed"

    def reload(self) -> None:
        return None


class FakeContainers:
    def __init__(self) -> None:
        self.items: dict[str, FakeContainer] = {}

    def create(self, **kwargs) -> FakeContainer:
        container = FakeContainer(labels=kwargs.get("labels", {}), image=kwargs.get("image", ""))
        self.items[container.id] = container
        return container

    def get(self, container_id: str) -> FakeContainer:
        if container_id not in self.items:
            raise KeyError(container_id)
        return self.items[container_id]

    def list(self, **kwargs) -> list[FakeContainer]:
        return [c for c in self.items.values() if c.status != "removed"]


class FakeVolumes:
    def __init__(self) -> None:
        self.items: dict[str, object] = {}

    def get(self, name: str) -> object:
        if name not in self.items:
            raise KeyError(name)
        return self.items[name]

    def create(self, name: str) -> object:
        self.items[name] = object()
        return self.items[name]


class FakeDocker:
    def __init__(self) -> None:
        self.containers = FakeContainers()
        self.volumes = FakeVolumes()
