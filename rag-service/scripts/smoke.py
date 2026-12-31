import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.runtime import get_runtime


def main():
    t0 = time.perf_counter()
    rt = get_runtime()
    print(
        json.dumps(
            {"load_ms": round((time.perf_counter() - t0) * 1000, 2), **rt.health()},
            ensure_ascii=False,
        )
    )
    t1 = time.perf_counter()
    vecs = rt.embed(["消防通道被占用怎么处理？"])
    print(json.dumps({"embed_ms": round((time.perf_counter() - t1) * 1000, 2), "dim": len(vecs[0])}))
    if os.getenv("RAG_SMOKE_RERANK", "0") == "1":
        t2 = time.perf_counter()
        scores = rt.rerank("消防通道", ["通道净宽不足需要整改", "设备巡检记录要求"])
        print(json.dumps({"rerank_ms": round((time.perf_counter() - t2) * 1000, 2), "scores": scores}))


if __name__ == "__main__":
    main()
