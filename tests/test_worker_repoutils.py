import io
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from typing import Any

import pytest

from swactory.worker import process, repoutils
from swactory.worker.repoutils import EnvironmentCache, PrepareError


class _FakeResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self, _limit: int = -1) -> bytes:
        return self._body

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *_: object) -> None:
        pass


def test_resolve_latest_and_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    def ok(request: urllib.request.Request, timeout: float = 0) -> _FakeResponse:
        assert request.full_url == repoutils.PYPI_URL
        return _FakeResponse(json.dumps({"info": {"version": "0.9.1"}}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", ok)
    assert repoutils.resolve_latest() == "0.9.1"

    monkeypatch.setattr(urllib.request, "urlopen", lambda _req, timeout=0: _FakeResponse(b"not json"))
    with pytest.raises(PrepareError, match="Couldn't read"):
        repoutils.resolve_latest()

    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda _req, timeout=0: _FakeResponse(json.dumps({"info": {"version": "--bad"}}).encode()),
    )
    with pytest.raises(PrepareError, match="unexpected repoutils version"):
        repoutils.resolve_latest()

    def not_found(request: urllib.request.Request, timeout: float = 0) -> _FakeResponse:
        raise urllib.error.HTTPError(request.full_url, 404, "Not Found", Message(), io.BytesIO(b""))

    monkeypatch.setattr(urllib.request, "urlopen", not_found)
    with pytest.raises(PrepareError, match="HTTP 404"):
        repoutils.resolve_latest()

    def network_down(_req: object, timeout: float = 0) -> _FakeResponse:
        raise OSError("network unreachable")

    monkeypatch.setattr(urllib.request, "urlopen", network_down)
    with pytest.raises(PrepareError, match="Couldn't reach"):
        repoutils.resolve_latest()


def test_resolve_git_ref(monkeypatch: pytest.MonkeyPatch) -> None:
    sha = "a1b2c3d4e5f6" + "0" * 28
    seen: list[urllib.request.Request] = []

    def ok(request: urllib.request.Request, timeout: float = 0) -> _FakeResponse:
        seen.append(request)
        return _FakeResponse(f"{sha}\n".encode())

    monkeypatch.setenv("GITHUB_TOKEN", "ghp_testtoken")
    monkeypatch.setattr(urllib.request, "urlopen", ok)
    assert repoutils.resolve_git_ref("feature/test") == sha
    assert seen[0].full_url.endswith("/commits/feature%2Ftest")
    assert seen[0].get_header("Accept") == "application/vnd.github.sha"
    assert seen[0].get_header("Authorization") == "Bearer ghp_testtoken"

    monkeypatch.setattr(urllib.request, "urlopen", lambda _req, timeout=0: _FakeResponse(b"not-a-sha"))
    with pytest.raises(PrepareError, match="unexpected commit SHA"):
        repoutils.resolve_git_ref("main")


def test_bundled_version_detection(tmp_path: Path) -> None:
    script = tmp_path / "fake-repoutils"
    script.write_text("#!/bin/sh\necho 'repoutils 0.7.3'\n", encoding="utf-8")
    script.chmod(0o755)
    cache = EnvironmentCache(tmp_path / "cache", [str(script)], allow_custom=False)
    with cache.prepare("bundled", "", lambda _: None, lambda: False) as prepared:
        assert prepared.command == [str(script)]
        assert prepared.resolved == "0.7.3"


def test_prepare_refuses_custom_when_disabled_and_invalid_specs(tmp_path: Path) -> None:
    cache = EnvironmentCache(tmp_path / "cache", ["true"], allow_custom=False)
    with pytest.raises(process.JobError, match="only runs its bundled"):
        cache.prepare("latest", "", lambda _: None, lambda: False)
    with pytest.raises(process.JobError, match="PyPI version"):
        cache.prepare("version", "--bad", lambda _: None, lambda: False)


def test_cache_hit_concurrent_build_cleanup_and_lru_eviction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache_dir = tmp_path / "cache"
    leftover = cache_dir / ".tmp-old-123"
    leftover.mkdir(parents=True)
    cache = EnvironmentCache(cache_dir, ["true"], allow_custom=True, max_cached=2)
    assert not leftover.exists()

    builds: list[str] = []
    build_started = threading.Event()
    release_build = threading.Event()

    def fake_run_uv(args: list[str], on_line: Any, _should_stop: Any) -> None:
        if args[1] == "venv":
            venv = Path(args[-1])
            (venv / "bin").mkdir(parents=True)
            (venv / "bin" / "python").write_text("", encoding="utf-8")
        elif args[1] == "pip":
            spec = args[-1]
            builds.append(spec)
            on_line(f"installing {spec}")
            if spec == "repoutils==0.7.0":
                build_started.set()
                release_build.wait(5)
            bin_dir = Path(args[4]).parent
            (bin_dir / "repoutils").write_text("#!/bin/sh\n", encoding="utf-8")

    monkeypatch.setattr(EnvironmentCache, "_run_uv", staticmethod(fake_run_uv))

    # Concurrent requests for the same version only build once.
    results: list[str] = []
    logs: list[str] = []

    def worker_call() -> None:
        with cache.prepare("version", "0.7.0", logs.append, lambda: False) as prepared:
            results.append(prepared.command[0])

    first = threading.Thread(target=worker_call)
    second = threading.Thread(target=worker_call)
    first.start()
    assert build_started.wait(5)
    second.start()
    time.sleep(0.05)
    release_build.set()
    first.join(5)
    second.join(5)
    assert len(results) == 2
    assert results[0] == results[1]
    assert builds == ["repoutils==0.7.0"]
    assert any("installing repoutils==0.7.0" in line for line in logs)

    # LRU eviction skips active environments and evicts oldest inactive ones.
    active = cache.prepare("version", "0.7.0", lambda _: None, lambda: False)
    try:
        # Touch mtimes so 0.7.0 is oldest, 0.8.0 is middle, 0.9.0 is newest.
        os.utime(cache_dir / "pypi-0.7.0" / ".ready", (100, 100))
        with cache.prepare("version", "0.8.0", lambda _: None, lambda: False):
            os.utime(cache_dir / "pypi-0.8.0" / ".ready", (200, 200))
        with cache.prepare("version", "0.9.0", lambda _: None, lambda: False):
            pass
        # Active 0.7.0 must survive even though it is oldest; 0.8.0 and 0.9.0 remain (max_cached=2 skips active).
        assert (cache_dir / "pypi-0.7.0").exists()
        assert (cache_dir / "pypi-0.9.0").exists()
    finally:
        active.close()

    # Now that 0.7.0 is inactive and oldest, building a 4th version evicts 0.7.0.
    with cache.prepare("version", "0.10.0", lambda _: None, lambda: False):
        pass
    assert not (cache_dir / "pypi-0.7.0").exists()
    assert (cache_dir / "pypi-0.10.0").exists()


def test_staging_cleaned_up_on_build_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache_dir = tmp_path / "cache"
    cache = EnvironmentCache(cache_dir, ["true"], allow_custom=True)

    def fail_uv(*_args: object) -> None:
        raise PrepareError("uv failed")

    monkeypatch.setattr(EnvironmentCache, "_run_uv", staticmethod(fail_uv))
    with pytest.raises(PrepareError, match="uv failed"):
        cache.prepare("version", "0.7.0", lambda _: None, lambda: False)
    assert list(cache_dir.iterdir()) == []


def test_run_uv_stops_when_cancelled(tmp_path: Path) -> None:
    stop = threading.Event()

    def trigger() -> None:
        time.sleep(0.05)
        stop.set()

    threading.Thread(target=trigger, daemon=True).start()
    with pytest.raises(PrepareError, match="Stopped while preparing"):
        EnvironmentCache._run_uv([sys.executable, "-c", "import time; time.sleep(30)"], lambda _: None, stop.is_set)


def test_relocatable_venv_runs_after_staging_rename(tmp_path: Path) -> None:
    """A console script in a built environment still starts after the staging directory is renamed."""
    pkg = tmp_path / "dummy_pkg"
    pkg.mkdir()
    (pkg / "pyproject.toml").write_text(
        '[build-system]\nrequires = []\nbuild-backend = "build_backend"\nbackend-path = ["."]\n'
        '[project]\nname = "dummy-repoutils"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    # Build a tiny local wheel with a `repoutils` console script using only stdlib so no network is needed.
    wheel_dir = tmp_path / "wheelhouse"
    wheel_dir.mkdir()
    wheel_path = wheel_dir / "repoutils-0.1.0-py3-none-any.whl"
    import zipfile  # noqa: PLC0415

    with zipfile.ZipFile(wheel_path, "w") as whl:
        whl.writestr("dummy_repoutils.py", 'def main():\n    print("relocated-ok")\n')
        whl.writestr("repoutils-0.1.0.dist-info/METADATA", "Metadata-Version: 2.1\nName: repoutils\nVersion: 0.1.0\n")
        whl.writestr(
            "repoutils-0.1.0.dist-info/WHEEL",
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        whl.writestr(
            "repoutils-0.1.0.dist-info/entry_points.txt",
            "[console_scripts]\nrepoutils = dummy_repoutils:main\n",
        )
        whl.writestr("repoutils-0.1.0.dist-info/RECORD", "")

    cache_dir = tmp_path / "cache"
    cache = EnvironmentCache(cache_dir, ["true"], allow_custom=True)
    key_dir = cache_dir / "pypi-0.1.0"
    cache._build_env("pypi-0.1.0", str(wheel_path), key_dir, lambda _: None, lambda: False)
    result = subprocess.run([str(key_dir / ".venv" / "bin" / "repoutils")], capture_output=True, text=True, check=True)
    assert result.stdout.strip() == "relocated-ok"
