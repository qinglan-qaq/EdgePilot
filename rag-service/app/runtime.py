import os
import threading
from typing import Protocol


class RagRuntime(Protocol):
    @property
    def embedding_model(self) -> str: ...

    @property
    def reranker_model(self) -> str: ...

    @property
    def dimension(self) -> int: ...

    def health(self) -> dict: ...

    def embed(self, texts: list[str]) -> list[list[float]]: ...

    def rerank(self, query: str, documents: list[str]) -> list[float]: ...


_runtime = None
_runtime_lock = threading.Lock()


def get_runtime():
    global _runtime
    if _runtime is not None:
        return _runtime
    with _runtime_lock:
        if _runtime is not None:
            return _runtime
        requested = os.getenv("RAG_RUNTIME", "auto").strip().lower()
        if requested in ("onnx", "auto"):
            try:
                from .onnx_runtime import OnnxModelRuntime

                _runtime = OnnxModelRuntime()
                return _runtime
            except Exception:
                if requested == "onnx":
                    raise
        from .local_runtime import LocalModelRuntime

        _runtime = LocalModelRuntime()
    return _runtime


def set_runtime(runtime) -> None:
    global _runtime
    _runtime = runtime
