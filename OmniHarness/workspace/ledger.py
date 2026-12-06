"""Durable JSON ledgers stored under the engine-private metadata root."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from filelock import FileLock


def _json_key(key: tuple[str, ...] | str) -> str:
    if isinstance(key, str):
        return key
    return json.dumps(list(key), separators=(",", ":"))


def atomic_write_json(path: Path, payload: Any, *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".ledger-")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, ensure_ascii=False, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


class JsonLedger:
    """Tiny append/replace ledger backed by one JSON object and a file lock."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lock = FileLock(str(self.path) + ".lock")

    def _read(self) -> dict[str, Any]:
        try:
            with self.path.open("r", encoding="utf-8") as handle:
                data = json.load(handle)
        except FileNotFoundError:
            return {}
        except json.JSONDecodeError:
            return {}
        return data if isinstance(data, dict) else {}

    def get(self, key: tuple[str, ...] | str) -> Any | None:
        with self.lock:
            return self._read().get(_json_key(key))

    def put(self, key: tuple[str, ...] | str, value: Any) -> None:
        with self.lock:
            data = self._read()
            data[_json_key(key)] = value
            atomic_write_json(self.path, data)

    def update(self, key: tuple[str, ...] | str, mutate) -> Any:
        with self.lock:
            data = self._read()
            value = mutate(data.get(_json_key(key)))
            data[_json_key(key)] = value
            atomic_write_json(self.path, data)
            return value
