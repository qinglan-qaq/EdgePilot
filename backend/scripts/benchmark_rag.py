"""RAG 性能基准脚本（延迟 / 缓存 / 吞吐 / 内存 / Top-1）。

在仓库根目录运行（使用 backend 的 Python 环境）::

    F:/Anaconda_env/edgepilot/python.exe backend/scripts/benchmark_rag.py \
        --queries-file backend/demo/fixtures/knowledge_qa/queries.json \
        --passes 1 --rag-port 8010 --output var/rag-bench-latency.json

    F:/Anaconda_env/edgepilot/python.exe backend/scripts/benchmark_rag.py \
        --concurrency 8 --duration 10 --mode warm --rag-port 8010 \
        --output var/rag-bench-throughput.json

口径：
- latency：按固定问题顺序发 /knowledge/search，记录每个问题耗时与 Top-1；
- throughput：并发 N 个协程在 duration 秒内循环请求固定问题集，统计成功 QPS 与延迟；
- --mode cold 发送 ``X-RAG-Cache-Bypass: 1`` 绕过服务端缓存（旧版服务会忽略该头），
  --mode warm 不绕过；
- 内存取 rag-service 进程 RSS（Windows 下为 WorkingSet），记录开始/峰值/结束；
- 每条请求必须返回 code=0 且包含 results，否则计为 error。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import statistics
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

try:
    import psutil
except Exception:  # pragma: no cover - 可选依赖
    psutil = None


DEFAULT_QUERIES = "backend/demo/fixtures/knowledge_qa/queries.json"


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if pct >= 100:
        return ordered[-1]
    rank = max(1, math.ceil(pct / 100.0 * len(ordered)))
    return ordered[min(rank - 1, len(ordered) - 1)]


def stats(values: list[float]) -> dict[str, float]:
    if not values:
        return {"count": 0, "min": 0.0, "p50": 0.0, "p95": 0.0, "max": 0.0, "mean": 0.0}
    return {
        "count": len(values),
        "min": round(min(values), 2),
        "p50": round(statistics.median(values), 2),
        "p95": round(percentile(values, 95), 2),
        "max": round(max(values), 2),
        "mean": round(statistics.fmean(values), 2),
    }


def find_pid_by_port(port: int) -> int | None:
    if psutil is not None:
        try:
            for conn in psutil.net_connections(kind="inet"):
                if (
                    conn.status == psutil.CONN_LISTEN
                    and conn.laddr
                    and conn.laddr.port == port
                    and conn.pid
                ):
                    return int(conn.pid)
        except Exception:
            pass
    # Windows 下 psutil.net_connections 可能需要管理员权限，回退解析 netstat
    try:
        import re
        import subprocess

        out = subprocess.run(
            ["netstat", "-ano"], capture_output=True, text=True, errors="ignore"
        ).stdout
        for line in out.splitlines():
            if f":{port} " in line and "LISTENING" in line:
                match = re.search(r"(\d+)\s*$", line)
                if match:
                    return int(match.group(1))
    except Exception:
        return None
    return None


def _win_working_set_mb(pid: int) -> float | None:
    """Windows 无 psutil 时直接调用 GetProcessMemoryInfo 读 WorkingSet。"""
    import ctypes
    from ctypes import wintypes

    class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    PROCESS_VM_READ = 0x0010
    kernel32 = ctypes.windll.kernel32
    psapi = ctypes.windll.psapi
    handle = kernel32.OpenProcess(
        PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ, False, int(pid)
    )
    if not handle:
        return None
    try:
        counters = PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(counters)
        if not psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
            return None
        return round(counters.WorkingSetSize / (1024 * 1024), 1)
    finally:
        kernel32.CloseHandle(handle)


def process_rss_mb(pid: int | None) -> float | None:
    if pid is None:
        return None
    if psutil is not None and hasattr(psutil, "Process"):
        try:
            return round(psutil.Process(pid).memory_info().rss / (1024 * 1024), 1)
        except Exception:
            pass
    if os.name == "nt":
        try:
            return _win_working_set_mb(pid)
        except Exception:
            return None
    try:
        status = Path(f"/proc/{pid}/status").read_text(encoding="utf-8", errors="ignore")
        for line in status.splitlines():
            if line.startswith("VmRSS:"):
                return round(int(line.split()[1]) / 1024, 1)
    except Exception:
        return None
    return None


def load_queries(path: Path) -> list[dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list) or not data:
        raise ValueError("queries file 必须是非空 JSON 数组")
    return data


async def login(client: httpx.AsyncClient, base: str, email: str, password: str) -> str:
    resp = await client.post(
        f"{base}/api/v1/auth/login",
        json={"email": email, "password": password},
    )
    resp.raise_for_status()
    token = (resp.json().get("data") or {}).get("access_token")
    if not token:
        raise RuntimeError("login failed: no access_token")
    return token


def auth_headers(mode: str, token: str) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if mode == "cold":
        headers["X-RAG-Cache-Bypass"] = "1"
    return headers


async def search_once(
    client: httpx.AsyncClient,
    base: str,
    headers: dict[str, str],
    query: dict[str, Any],
    timeout: float,
) -> dict[str, Any]:
    started = time.perf_counter()
    error: str | None = None
    top1: str | None = None
    try:
        resp = await client.post(
            f"{base}/api/v1/knowledge/search",
            headers=headers,
            json={"query": query["query"], "top_k": int(query.get("top_k", 5))},
            timeout=timeout,
        )
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        body = resp.json()
        if resp.status_code >= 400 or body.get("code") != 0:
            error = f"http_{resp.status_code}:{str(body)[:160]}"
        else:
            data = body.get("data") or {}
            results = data.get("results") or []
            if not results:
                error = f"empty_results:{data.get('empty_reason')}"
            else:
                top1 = results[0].get("title")
    except Exception as exc:  # noqa: BLE001 - benchmark 记录错误而不是崩溃
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        error = f"{type(exc).__name__}:{str(exc)[:160]}"
    expected = query.get("expected_titles") or []
    return {
        "query": query["query"],
        "elapsed_ms": round(elapsed_ms, 2),
        "top1": top1,
        "hit": bool(top1 is not None and top1 in expected),
        "error": error,
    }


def meta(args: argparse.Namespace, queries_path: Path, pid: int | None) -> dict[str, Any]:
    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "base_url": args.base_url,
        "queries_file": str(queries_path),
        "rag_pid": pid,
        "cwd": str(Path.cwd()),
    }


async def run_latency(args: argparse.Namespace, queries: list[dict[str, Any]], pid: int | None) -> dict[str, Any]:
    timeout = httpx.Timeout(args.timeout, connect=10.0)
    limits = httpx.Limits(max_connections=20, max_keepalive_connections=20)
    rss_start = process_rss_mb(pid)
    rss_peak = rss_start or 0.0
    passes: list[dict[str, Any]] = []
    all_latencies: list[float] = []
    hits = errors = 0
    async with httpx.AsyncClient(trust_env=False, timeout=timeout, limits=limits) as client:
        token = await login(client, args.base_url, args.email, args.password)
        for pass_index in range(1, args.passes + 1):
            headers = auth_headers(args.mode, token)
            items: list[dict[str, Any]] = []
            for query in queries:
                item = await search_once(client, args.base_url, headers, query, args.timeout)
                items.append(item)
                if item["error"] is None:
                    all_latencies.append(item["elapsed_ms"])
                    hits += int(item["hit"])
                else:
                    errors += 1
                rss = process_rss_mb(pid)
                if rss is not None:
                    rss_peak = max(rss_peak, rss)
            pass_latencies = [r["elapsed_ms"] for r in items if r["error"] is None]
            passes.append(
                {
                    "pass": pass_index,
                    "mode": args.mode,
                    "stats_ms": stats(pass_latencies),
                    "hits": sum(int(r["hit"]) for r in items),
                    "errors": sum(1 for r in items if r["error"] is not None),
                    "queries": items,
                }
            )
    rss_end = process_rss_mb(pid)
    return {
        "kind": "latency",
        "mode": args.mode,
        "passes": passes,
        "summary": {
            "stats_ms": stats(all_latencies),
            "top1_hits": hits,
            "top1_total": len(queries) * args.passes,
            "errors": errors,
            "rag_rss_mb_start": rss_start,
            "rag_rss_mb_peak": rss_peak or None,
            "rag_rss_mb_end": rss_end,
        },
        "meta": meta(args, Path(args.queries_file), pid),
    }


async def run_throughput(args: argparse.Namespace, queries: list[dict[str, Any]], pid: int | None) -> dict[str, Any]:
    timeout = httpx.Timeout(args.timeout, connect=10.0)
    limits = httpx.Limits(
        max_connections=max(20, args.concurrency * 2),
        max_keepalive_connections=20,
    )
    rss_start = process_rss_mb(pid)
    rss_peak = rss_start or 0.0
    latencies: list[float] = []
    errors_sample: list[str] = []
    success = failures = hits = 0
    stop_at = time.perf_counter() + args.duration

    async with httpx.AsyncClient(trust_env=False, timeout=timeout, limits=limits) as client:
        token = await login(client, args.base_url, args.email, args.password)
        headers = auth_headers(args.mode, token)

        async def worker(worker_id: int) -> None:
            nonlocal success, failures, hits, rss_peak
            index = worker_id
            while time.perf_counter() < stop_at:
                query = queries[index % len(queries)]
                index += 1
                result = await search_once(client, args.base_url, headers, query, args.timeout)
                latencies.append(result["elapsed_ms"])
                if result["error"] is not None:
                    failures += 1
                    if len(errors_sample) < 20:
                        errors_sample.append(result["error"])
                else:
                    success += 1
                    hits += int(result["hit"])
                rss = process_rss_mb(pid)
                if rss is not None:
                    rss_peak = max(rss_peak, rss)

        await asyncio.gather(*(worker(i) for i in range(args.concurrency)))
    rss_end = process_rss_mb(pid)
    return {
        "kind": "throughput",
        "mode": args.mode,
        "concurrency": args.concurrency,
        "duration_s": args.duration,
        "summary": {
            "completed": success + failures,
            "success": success,
            "failures": failures,
            "success_qps": round(success / args.duration, 2),
            "error_count": failures,
            "errors_sample": errors_sample,
            "stats_ms": stats(latencies),
            "top1_hits": hits,
            "rag_rss_mb_start": rss_start,
            "rag_rss_mb_peak": rss_peak or None,
            "rag_rss_mb_end": rss_end,
        },
        "meta": meta(args, Path(args.queries_file), pid),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="EdgePilot RAG benchmark")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--email", default="admin@edgepilot.local")
    parser.add_argument("--password", default=os.environ.get("SEED_PASSWORD", "edgepilot-demo"))
    parser.add_argument("--queries-file", default=DEFAULT_QUERIES)
    parser.add_argument("--mode", choices=["warm", "cold"], default="warm")
    parser.add_argument("--passes", type=int, default=1)
    parser.add_argument("--concurrency", type=int, default=0)
    parser.add_argument("--duration", type=float, default=10.0)
    parser.add_argument("--timeout", type=float, default=300.0)
    parser.add_argument("--rag-port", type=int, default=8010)
    parser.add_argument("--rag-pid", type=int, default=None)
    parser.add_argument("--output", default=None)
    args = parser.parse_args()

    queries_path = Path(args.queries_file)
    if not queries_path.is_absolute():
        queries_path = Path.cwd() / queries_path
    queries = load_queries(queries_path)
    pid = args.rag_pid or find_pid_by_port(args.rag_port)

    if args.concurrency > 0:
        report = asyncio.run(run_throughput(args, queries, pid))
    else:
        report = asyncio.run(run_latency(args, queries, pid))

    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        out = Path(args.output)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text + "\n", encoding="utf-8")
        print(f"written {out}")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
