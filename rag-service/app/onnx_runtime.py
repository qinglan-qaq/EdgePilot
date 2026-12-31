"""ONNX INT8 embedding 运行时（默认 fast 路径）。

- 向量模型：本地导出的 ``bge-large-zh-v1.5-int8.onnx``，保持 1024 维；
- 只加载 embedding ONNX session，不导入 torch / 不加载 reranker；
- 内置查询 embedding LRU 缓存与线程安全锁，适合单进程多线程 FastAPI；
- quality 模式调用 ``rerank`` 时才懒加载原 PyTorch CrossEncoder，避免默认内存占用。
"""

from __future__ import annotations

import os
import sys
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any

import numpy as np

os.environ.setdefault("HF_HOME", r"E:\huggingface_cache")

_SERVICE_ROOT = Path(__file__).resolve().parents[1]
_REPO_ROOT = Path(__file__).resolve().parents[2]
_DEPS_DIR = _REPO_ROOT / "var" / "rag-deps"


def _load_onnxruntime():
    """优先从当前环境导入；本地开发可回退到 var/rag-deps。"""
    try:
        import onnxruntime as ort
        return ort
    except ImportError:
        if _DEPS_DIR.is_dir() and str(_DEPS_DIR) not in sys.path:
            sys.path.insert(0, str(_DEPS_DIR))
        import onnxruntime as ort
        return ort


def mean_pool_normalize(hidden: np.ndarray, attention_mask: np.ndarray) -> np.ndarray:
    """按 attention mask 做 mean pooling 并 L2 归一化。"""
    hidden = np.asarray(hidden, dtype=np.float32)
    mask = np.asarray(attention_mask, dtype=np.float32)
    mask_f = mask[:, :, None]
    pooled = (hidden * mask_f).sum(axis=1) / np.maximum(mask_f.sum(axis=1), 1e-9)
    norms = np.linalg.norm(pooled, axis=1, keepdims=True)
    return pooled / np.maximum(norms, 1e-12)


class OnnxModelRuntime:
    def __init__(self) -> None:
        from tokenizers import Tokenizer

        ort = _load_onnxruntime()
        self.device = "cpu"
        self._embedding_model = os.getenv("RAG_EMBEDDING_MODEL", "BAAI/bge-large-zh-v1.5")
        self._reranker_model = os.getenv("RAG_RERANK_MODEL", "BAAI/bge-reranker-large")
        self._embedding_path = Path(
            os.getenv(
                "RAG_ONNX_EMBEDDING_PATH",
                str(_SERVICE_ROOT / "models" / "bge-large-zh-v1.5-int8.onnx"),
            )
        )
        self._tokenizer_path = Path(
            os.getenv(
                "RAG_ONNX_TOKENIZER_PATH",
                str(_SERVICE_ROOT / "models" / "bge-large-zh-v1.5-tokenizer.json"),
            )
        )
        if not self._embedding_path.is_file():
            raise FileNotFoundError(f"ONNX embedding model not found: {self._embedding_path}")
        if not self._tokenizer_path.is_file():
            raise FileNotFoundError(f"ONNX tokenizer not found: {self._tokenizer_path}")

        self._max_length = int(os.getenv("RAG_ONNX_MAX_LENGTH", "512"))
        self._batch_size = max(1, int(os.getenv("RAG_ONNX_BATCH_SIZE", "8")))
        self._cache_size = max(0, int(os.getenv("RAG_EMBED_CACHE_SIZE", "512")))
        self._tokenizer = Tokenizer.from_file(str(self._tokenizer_path))
        self._tokenizer.enable_truncation(max_length=self._max_length)

        options = ort.SessionOptions()
        options.intra_op_num_threads = max(
            1, int(os.getenv("RAG_ONNX_INTRA_OP_THREADS", "6"))
        )
        options.inter_op_num_threads = max(
            1, int(os.getenv("RAG_ONNX_INTER_OP_THREADS", "1"))
        )
        options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        options.log_severity_level = 3
        self._ort = ort
        self._session = ort.InferenceSession(
            str(self._embedding_path),
            sess_options=options,
            providers=["CPUExecutionProvider"],
        )
        self._input_names = {item.name for item in self._session.get_inputs()}
        if not {"input_ids", "attention_mask"} <= self._input_names:
            raise RuntimeError(
                f"unexpected ONNX embedding inputs: {sorted(self._input_names)}"
            )

        self._lock = threading.Lock()
        self._cache: OrderedDict[str, np.ndarray] = OrderedDict()
        self._cache_lock = threading.Lock()

        # 预热一次，同时确定真实向量维度
        warm = self._encode(["预热"])
        self._dimension = int(warm.shape[1])

        self._reranker = None
        self._reranker_lock = threading.Lock()

    @property
    def embedding_model(self) -> str:
        return self._embedding_model

    @property
    def reranker_model(self) -> str:
        return self._reranker_model

    @property
    def dimension(self) -> int:
        return self._dimension

    def health(self) -> dict[str, Any]:
        return {
            "embedding_model": self._embedding_model,
            "reranker_model": self._reranker_model,
            "device": self.device,
            "cuda_available": False,
            "dimension": self._dimension,
            "runtime": "onnx-int8",
            "reranker_loaded": self._reranker is not None,
            "embedding_cache_entries": len(self._cache),
        }

    def _tokenize(self, texts: list[str]) -> tuple[np.ndarray, np.ndarray]:
        encodings = self._tokenizer.encode_batch(texts)
        max_len = max(1, max(len(item.ids) for item in encodings))
        ids = np.zeros((len(texts), max_len), dtype=np.int64)
        mask = np.zeros((len(texts), max_len), dtype=np.int64)
        for index, encoding in enumerate(encodings):
            length = len(encoding.ids)
            ids[index, :length] = encoding.ids
            mask[index, :length] = 1
        return ids, mask

    def _encode(self, texts: list[str]) -> np.ndarray:
        ids, mask = self._tokenize(texts)
        with self._lock:
            hidden = self._session.run(
                None, {"input_ids": ids, "attention_mask": mask}
            )[0]
        return mean_pool_normalize(hidden, mask)

    def _cache_get(self, text: str) -> np.ndarray | None:
        if self._cache_size <= 0:
            return None
        with self._cache_lock:
            value = self._cache.get(text)
            if value is not None:
                self._cache.move_to_end(text)
            return value

    def _cache_set(self, text: str, vector: np.ndarray) -> None:
        if self._cache_size <= 0:
            return
        with self._cache_lock:
            self._cache[text] = vector
            self._cache.move_to_end(text)
            while len(self._cache) > self._cache_size:
                self._cache.popitem(last=False)

    def embed(self, texts: list[str]) -> list[list[float]]:
        results: list[np.ndarray | None] = [None] * len(texts)
        missing: list[str] = []
        missing_index: dict[str, list[int]] = {}
        for index, text in enumerate(texts):
            cached = self._cache_get(text)
            if cached is not None:
                results[index] = cached
                continue
            if text not in missing_index:
                missing.append(text)
                missing_index[text] = []
            missing_index[text].append(index)

        for start in range(0, len(missing), self._batch_size):
            batch = missing[start : start + self._batch_size]
            vectors = self._encode(batch)
            for text, vector in zip(batch, vectors):
                self._cache_set(text, vector)
                for index in missing_index[text]:
                    results[index] = vector

        return [vector.tolist() for vector in results]  # type: ignore[union-attr]

    def _get_reranker(self):
        with self._reranker_lock:
            if self._reranker is None:
                import torch
                from sentence_transformers import CrossEncoder

                reranker = CrossEncoder(
                    self._reranker_model,
                    device="cpu",
                    activation_fn=torch.nn.Sigmoid(),
                )
                try:
                    reranker.max_length = int(os.getenv("RAG_RERANK_MAX_TOKENS", "256"))
                except Exception:
                    pass
                self._reranker = reranker
            return self._reranker

    def rerank(self, query: str, documents: list[str]) -> list[float]:
        cross_encoder = self._get_reranker()
        with self._lock:
            scores = cross_encoder.predict([[query, document] for document in documents])
        if hasattr(scores, "tolist"):
            scores = scores.tolist()
        if isinstance(scores, (int, float)):
            scores = [scores]
        return [float(score) for score in scores]
