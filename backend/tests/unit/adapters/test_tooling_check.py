from app.adapters import tooling_status


def test_tooling_status_reports_missing_binaries(monkeypatch):
    import subprocess

    monkeypatch.setattr(
        subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError())
    )
    status = tooling_status()
    assert status["ffmpeg"] == {"available": False, "version": None}
    assert status["ffprobe"] == {"available": False, "version": None}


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


def test_tooling_status_passes_capture_output_and_timeout(monkeypatch):
    import subprocess

    calls = []

    class P:
        returncode = 0
        stdout = b"ffmpeg version 7.0\n"
        stderr = b""

    def fake_run(*args, **kwargs):
        calls.append((args, kwargs))
        return P()

    monkeypatch.setattr(subprocess, "run", fake_run)
    tooling_status()
    assert len(calls) == 2
    for args, kwargs in calls:
        assert args[0][0] in {"ffmpeg", "ffprobe"}
        assert args[0][1:] == ["-version"]
        assert kwargs["capture_output"] is True
        assert kwargs["timeout"] == 5


def test_tooling_status_handles_timeout(monkeypatch):
    import subprocess

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: (_ for _ in ()).throw(
            subprocess.TimeoutExpired(cmd="ffmpeg -version", timeout=5)
        ),
    )
    status = tooling_status()
    assert status["ffmpeg"] == {"available": False, "version": None}
    assert status["ffprobe"] == {"available": False, "version": None}


def test_tooling_status_handles_os_error(monkeypatch):
    import subprocess

    monkeypatch.setattr(
        subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError(13, "denied"))
    )
    status = tooling_status()
    assert status["ffmpeg"] == {"available": False, "version": None}
    assert status["ffprobe"] == {"available": False, "version": None}


def test_tooling_status_empty_output_has_no_version(monkeypatch):
    import subprocess

    class P:
        returncode = 0
        stdout = b""
        stderr = b""

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: P())
    status = tooling_status()
    assert status["ffmpeg"] == {"available": True, "version": None}
    assert status["ffprobe"] == {"available": True, "version": None}
