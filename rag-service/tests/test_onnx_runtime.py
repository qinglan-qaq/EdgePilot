import threading
from collections import OrderedDict

import numpy as np

from app.onnx_runtime import OnnxModelRuntime, mean_pool_normalize


def test_mean_pool_normalize_respects_mask_and_normalizes():
    hidden = np.array(
        [
            [[3.0, 0.0], [0.0, 0.0], [0.0, 0.0]],
            [[1.0, 0.0], [1.0, 0.0], [5.0, 0.0]],
        ],
        dtype=np.float32,
    )
    mask = np.array([[1, 0, 0], [1, 1, 1]], dtype=np.int64)
    pooled = mean_pool_normalize(hidden, mask)
    assert pooled.shape == (2, 2)
    assert pooled[0].tolist() == [1.0, 0.0]
    # 第二行 mean = [7/3, 0] -> 归一化为 [1, 0]
    assert pooled[1].tolist() == [1.0, 0.0]


def test_onnx_runtime_embed_dedupes_and_caches_without_touching_session():
    runtime = OnnxModelRuntime.__new__(OnnxModelRuntime)
    runtime._cache = OrderedDict()
    runtime._cache_size = 2
    runtime._cache_lock = threading.Lock()
    runtime._batch_size = 8
    runtime._dimension = 3
    calls: list[list[str]] = []

    def fake_encode(texts: list[str]) -> np.ndarray:
        calls.append(list(texts))
        base = float(len(texts))
        return np.array([[base, base, base] for _ in texts], dtype=np.float32)

    runtime._encode = fake_encode  # type: ignore[method-assign]
    first = runtime.embed(["a", "b", "a"])
    assert calls == [["a", "b"]]
    assert first == [[2.0, 2.0, 2.0], [2.0, 2.0, 2.0], [2.0, 2.0, 2.0]]

    second = runtime.embed(["a", "b"])
    assert calls == [["a", "b"]]
    assert len(second) == 2

    runtime.embed(["c"])
    assert calls[-1] == ["c"]
    assert len(runtime._cache) == 2
