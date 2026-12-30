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


def get_runtime():
    global _runtime
    if _runtime is None:
        from .local_runtime import LocalModelRuntime

        _runtime = LocalModelRuntime()
    return _runtime


def set_runtime(runtime) -> None:
    global _runtime
    _runtime = runtime
