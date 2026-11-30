from app.adapters.registry import AdapterRegistry, build_default_registry

__all__ = ["AdapterRegistry", "build_default_registry", "tooling_status"]


def tooling_status() -> dict:
    """ffmpeg/ffprobe 可用性；缺失时探测以 codec_unsupported、抓帧以 capture_failed 失败，不做静默降级。"""
    import subprocess

    from app.core.config import get_settings

    settings = get_settings()
    binaries = {"ffmpeg": settings.ffmpeg_binary, "ffprobe": settings.ffprobe_binary}
    out: dict[str, dict] = {}
    for name, binary in binaries.items():
        try:
            proc = subprocess.run([binary, "-version"], capture_output=True, timeout=5)
            text = (proc.stdout or proc.stderr or b"").decode("utf-8", "replace")
            first_line = (text.splitlines() or [""])[0]
            out[name] = {
                "available": proc.returncode == 0,
                "version": first_line[:80] or None,
            }
        except (OSError, subprocess.TimeoutExpired):
            out[name] = {"available": False, "version": None}
    return out
