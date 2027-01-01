import importlib.metadata
import io
import json
import os
import shutil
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
    cache = EnvironmentCache(tmp_path / "cache", [str(script)])
    with cache.prepare("bundled", "", lambda _: None, lambda: False) as prepared:
        assert prepared.command == [str(script)]
        assert prepared.resolved == "0.7.3"


def test_prepare_refuses_invalid_specs(tmp_path: Path) -> None:
    cache = EnvironmentCache(tmp_path / "cache", ["true"])
    with pytest.raises(process.JobError, match="PyPI version"):
        cache.prepare("version", "--bad", lambda _: None, lambda: False)


def test_cache_hit_concurrent_build_cleanup_and_lru_eviction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache_dir = tmp_path / "cache"
    leftover = cache_dir / ".tmp-old-123"
    leftover.mkdir(parents=True)
    cache = EnvironmentCache(cache_dir, ["true"], max_cached=2)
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
    cache = EnvironmentCache(cache_dir, ["true"])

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
    cache = EnvironmentCache(cache_dir, ["true"])
    key_dir = cache_dir / "pypi-0.1.0"
    cache._build_env("pypi-0.1.0", str(wheel_path), key_dir, lambda _: None, lambda: False)
    result = subprocess.run([str(key_dir / ".venv" / "bin" / "repoutils")], capture_output=True, text=True, check=True)
    assert result.stdout.strip() == "relocated-ok"


def _fake_build(builds: list[str]) -> Any:
    def build_env(_self: EnvironmentCache, _key: str, spec: str, key_dir: Path, *_args: object) -> None:
        builds.append(spec)
        (key_dir / ".venv" / "bin").mkdir(parents=True)
        (key_dir / ".ready").write_text("", encoding="utf-8")

    return build_env


def test_an_environment_evicted_before_its_claim_is_built_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_dir = tmp_path / "cache"
    cache = EnvironmentCache(cache_dir, ["true"])
    builds: list[str] = []
    monkeypatch.setattr(EnvironmentCache, "_build_env", _fake_build(builds))
    cache.prepare("version", "0.7.0", lambda _: None, lambda: False).close()
    real_claim = EnvironmentCache._claim

    def evict_first(self: EnvironmentCache, key: str) -> bool:
        # As another job's eviction would, just after the environment was found ready.
        monkeypatch.setattr(EnvironmentCache, "_claim", real_claim)
        shutil.rmtree(cache_dir / key)
        return real_claim(self, key)

    monkeypatch.setattr(EnvironmentCache, "_claim", evict_first)
    with cache.prepare("version", "0.7.0", lambda _: None, lambda: False) as prepared:
        assert Path(prepared.command[0]).parent.is_dir()
        # In use, so that eviction leaves it alone.
        assert cache._active == {"pypi-0.7.0": 1}
    assert builds == ["repoutils==0.7.0", "repoutils==0.7.0"]
    assert cache._active == {}


def test_an_environment_that_is_gone_once_built_is_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = EnvironmentCache(tmp_path / "cache", ["true"])
    monkeypatch.setattr(EnvironmentCache, "_build_env", lambda *_args: None)
    with pytest.raises(PrepareError, match="went missing"):
        cache.prepare("version", "0.7.0", lambda _: None, lambda: False)
    assert cache._active == {}


def test_run_uv_leaves_nothing_running(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    # Like a build backend that uv started and that outlives it, holding its output open.
    script = (
        "import subprocess, sys; "
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
        f"open({str(pid_file)!r}, 'w').write(str(child.pid)); print('started')"
    )
    lines: list[str] = []
    started = time.monotonic()
    EnvironmentCache._run_uv([sys.executable, "-c", script], lines.append, lambda: False)
    assert time.monotonic() - started < repoutils._STOP_GRACE
    assert lines == ["started"]
    child = int(pid_file.read_text(encoding="utf-8"))
    deadline = time.monotonic() + 5
    while process.start_time(child):
        assert time.monotonic() < deadline, "uv's child is still running."
        time.sleep(0.02)


def test_run_uv_stops_uv_on_an_exception(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"

    def should_stop() -> bool:
        if pid_file.exists() and pid_file.read_text(encoding="utf-8"):
            raise KeyboardInterrupt
        return False

    script = f"import os, time; open({str(pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(30)"
    started = time.monotonic()
    with pytest.raises(KeyboardInterrupt):
        EnvironmentCache._run_uv([sys.executable, "-c", script], lambda _: None, should_stop)
    assert time.monotonic() - started < repoutils._STOP_GRACE
    assert not process.start_time(int(pid_file.read_text(encoding="utf-8")))


def test_run_uv_reports_a_failure_and_a_missing_uv() -> None:
    with pytest.raises(PrepareError, match="status 3"):
        EnvironmentCache._run_uv([sys.executable, "-c", "raise SystemExit(3)"], lambda _: None, lambda: False)
    with pytest.raises(PrepareError, match="Couldn't run"):
        EnvironmentCache._run_uv(["/nonexistent/uv"], lambda _: None, lambda: False)


def test_eviction_skips_what_isnt_a_ready_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache_dir = tmp_path / "cache"
    cache = EnvironmentCache(cache_dir, ["true"], max_cached=1)
    monkeypatch.setattr(EnvironmentCache, "_build_env", _fake_build([]))
    (cache_dir / "half-built").mkdir(parents=True)
    (cache_dir / "stray").write_text("", encoding="utf-8")
    (cache_dir / ".lock").write_text("", encoding="utf-8")
    with cache.prepare("version", "0.7.0", lambda _: None, lambda: False):
        pass
    os.utime(cache_dir / "pypi-0.7.0" / ".ready", (100, 100))
    with cache.prepare("version", "0.8.0", lambda _: None, lambda: False):
        pass
    assert sorted(entry.name for entry in cache_dir.iterdir()) == [".lock", "half-built", "pypi-0.8.0", "stray"]


def test_two_jobs_share_an_environment_until_both_are_done(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = EnvironmentCache(tmp_path / "cache", ["true"])
    builds: list[str] = []
    monkeypatch.setattr(EnvironmentCache, "_build_env", _fake_build(builds))
    first = cache.prepare("version", "0.7.0", lambda _: None, lambda: False)
    second = cache.prepare("version", "0.7.0", lambda _: None, lambda: False)
    assert cache._active == {"pypi-0.7.0": 2}
    first.close()
    first.close()
    assert cache._active == {"pypi-0.7.0": 1}
    second.close()
    assert cache._active == {}
    assert builds == ["repoutils==0.7.0"]


def test_prepare_resolves_latest_and_git_refs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache_dir = tmp_path / "cache"
    cache = EnvironmentCache(cache_dir, ["true"])
    builds: list[str] = []
    monkeypatch.setattr(EnvironmentCache, "_build_env", _fake_build(builds))
    sha = "b" * 40
    monkeypatch.setattr(repoutils, "resolve_latest", lambda: "0.9.1")
    monkeypatch.setattr(repoutils, "resolve_git_ref", lambda ref: sha if ref == "main" else "")
    with cache.prepare("latest", "", lambda _: None, lambda: False) as prepared:
        assert prepared.resolved == "0.9.1"
        assert prepared.command == [str(cache_dir / "pypi-0.9.1" / ".venv" / "bin" / "repoutils")]
    with cache.prepare("git", "main", lambda _: None, lambda: False) as prepared:
        assert prepared.resolved == sha
        assert prepared.command == [str(cache_dir / f"git-{sha}" / ".venv" / "bin" / "repoutils")]
    with cache.prepare("main", "", lambda _: None, lambda: False) as prepared:
        assert prepared.resolved == sha
    new_sha = "c" * 40
    monkeypatch.setattr(repoutils, "resolve_git_ref", lambda ref: new_sha if ref == "main" else "")
    with cache.prepare("main", "", lambda _: None, lambda: False) as prepared:
        assert prepared.resolved == new_sha
    assert builds == [
        "repoutils==0.9.1",
        f"git+https://github.com/sjktools/repoutils.git@{sha}",
        f"git+https://github.com/sjktools/repoutils.git@{new_sha}",
    ]


def test_prepare_stops_once_resolved_if_asked(tmp_path: Path) -> None:
    cache = EnvironmentCache(tmp_path / "cache", ["true"])
    with pytest.raises(PrepareError, match="Stopped"):
        cache.prepare("version", "0.7.0", lambda _: None, lambda: True)
    assert not (tmp_path / "cache" / "pypi-0.7.0").exists()


def test_resolve_git_ref_without_a_token(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[urllib.request.Request] = []

    def ok(request: urllib.request.Request, timeout: float = 0) -> _FakeResponse:
        seen.append(request)
        return _FakeResponse(b"c" * 40)

    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.setattr(urllib.request, "urlopen", ok)
    assert repoutils.resolve_git_ref("main") == "c" * 40
    assert seen[0].get_header("Authorization") is None


def _script(tmp_path: Path, body: str) -> str:
    script = tmp_path / "fake-repoutils"
    script.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    script.chmod(0o755)
    return str(script)


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("echo 'something else'; echo 'repoutils, version 0.7.4'", "0.7.4"),
        ("echo 'no version here'", ""),
        (r"printf '\377'", ""),
        ("exit 2", ""),
        ("echo 'repoutils " + "9" * 300 + "'", ""),
    ],
)
def test_bundled_version_output(tmp_path: Path, body: str, expected: str) -> None:
    cache = EnvironmentCache(tmp_path / "cache", [_script(tmp_path, body)])
    assert cache.prepare("bundled", "", lambda _: None, lambda: False).resolved == expected
    # Found once, as it doesn't change while the worker runs.
    Path(cache._bundled[0]).unlink()
    assert cache.prepare("bundled", "", lambda _: None, lambda: False).resolved == expected


def test_bundled_version_of_a_missing_or_own_repoutils(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    missing = EnvironmentCache(tmp_path / "cache", [str(tmp_path / "missing")])
    assert missing.prepare("bundled", "", lambda _: None, lambda: False).resolved == ""
    own = str(Path(sys.executable).parent / "repoutils")
    # None is what importlib.metadata gives for metadata without a Version, where later Pythons raise KeyError.
    for version, expected in (("1.2.3", "1.2.3"), ("not a version", ""), (None, "")):
        monkeypatch.setattr(importlib.metadata, "version", lambda _name, version=version: version)
        cache = EnvironmentCache(tmp_path / "cache", [own])
        assert cache.prepare("bundled", "", lambda _: None, lambda: False).resolved == expected

    def no_version(_name: str) -> str:
        raise KeyError("Version")

    monkeypatch.setattr(importlib.metadata, "version", no_version)
    assert EnvironmentCache(tmp_path / "cache", [own]).bundled_version() == ""


def test_an_install_without_repoutils_is_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache_dir = tmp_path / "cache"
    cache = EnvironmentCache(cache_dir, ["true"])

    def fake_run_uv(args: list[str], *_args: object) -> None:
        if args[1] == "venv":
            (Path(args[-1]) / "bin").mkdir(parents=True)

    monkeypatch.setattr(EnvironmentCache, "_run_uv", staticmethod(fake_run_uv))
    with pytest.raises(PrepareError, match="wasn't found"):
        cache.prepare("version", "0.7.0", lambda _: None, lambda: False)
    assert list(cache_dir.iterdir()) == []


def test_a_build_replaces_an_environment_that_was_never_ready(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache_dir = tmp_path / "cache"
    (cache_dir / "pypi-0.7.0" / "junk").mkdir(parents=True)
    cache = EnvironmentCache(cache_dir, ["true"])

    def fake_run_uv(args: list[str], *_args: object) -> None:
        bin_dir = Path(args[-1]) / "bin" if args[1] == "venv" else Path(args[4]).parent
        bin_dir.mkdir(parents=True, exist_ok=True)
        (bin_dir / "repoutils").write_text("", encoding="utf-8")

    monkeypatch.setattr(EnvironmentCache, "_run_uv", staticmethod(fake_run_uv))
    with cache.prepare("version", "0.7.0", lambda _: None, lambda: False):
        pass
    assert sorted(entry.name for entry in (cache_dir / "pypi-0.7.0").iterdir()) == [".ready", ".venv"]
