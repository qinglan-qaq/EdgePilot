from app.adapters.registry import AdapterRegistry, build_default_registry

__all__ = ["AdapterRegistry", "build_default_registry", "tooling_status"]


def tooling_status() -> dict:
    """ffmpeg/ffprobe 可用性；缺失时探测以 codec_unsupported、抓帧以 capture_failed 失败，不做静默降级。"""
    import subprocess

    out: dict[str, dict] = {}
    for name in ("ffmpeg", "ffprobe"):
        try:
            proc = subprocess.run([name, "-version"], capture_output=True, timeout=5)
            text = (proc.stdout or proc.stderr or b"").decode("utf-8", "replace")
            first_line = (text.splitlines() or [""])[0]
            out[name] = {
                "available": proc.returncode == 0,
                "version": first_line[:80] or None,
            }
        except (OSError, subprocess.TimeoutExpired):
            out[name] = {"available": False, "version": None}
    return out
