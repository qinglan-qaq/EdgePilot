from app.adapters import tooling_status


def test_tooling_status_reports_missing_binaries(monkeypatch):
    import subprocess

    monkeypatch.setattr(
        subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError())
    )
    status = tooling_status()
    assert status["ffmpeg"]["available"] is False
    assert status["ffprobe"]["available"] is False


def test_tooling_status_reports_version(monkeypatch):
    import subprocess

    class P:
        returncode = 0
        stdout = b"ffmpeg version 7.0\n"
        stderr = b""

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: P())
    status = tooling_status()
    assert status["ffmpeg"]["available"] is True
    assert "7.0" in status["ffmpeg"]["version"]
