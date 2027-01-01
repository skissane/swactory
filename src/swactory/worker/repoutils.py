"""Resolving and caching repoutils environments for worker jobs.

Uses nothing from Django or `swactory.core`.
"""

import contextlib
import http.client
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
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import IO, Self

from swactory.protocol import (
    MAX_LINE_LENGTH,
    REPOUTILS_REPOSITORY,
    is_full_sha,
    is_valid_version,
    validate_repoutils,
)
from swactory.worker import process
from swactory.worker.client import TIMEOUT, USER_AGENT

PYPI_URL = "https://pypi.org/pypi/repoutils/json"
GITHUB_API_URL = f"https://api.github.com/repos/{REPOUTILS_REPOSITORY}/commits"
DEFAULT_MAX_CACHED = 10
_POLL_INTERVAL = 0.1
_STOP_GRACE = 5.0


class PrepareError(Exception):
    """Resolving or installing a requested repoutils version failed."""


class PreparedRepoutils:
    """A ready-to-run repoutils command and its resolved version or commit SHA."""

    def __init__(self, command: list[str], resolved: str, *, release: Callable[[], None] | None = None) -> None:
        self.command = command
        self.resolved = resolved
        self._release = release

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        if self._release is not None:
            release = self._release
            self._release = None
            release()


def _fetch_text(url: str, headers: dict[str, str]) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **headers})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            body: bytes = response.read(1024 * 1024)
            return body.decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        with e:
            raise PrepareError(f"HTTP {e.code} from {url}") from e
    except (OSError, http.client.HTTPException) as e:
        raise PrepareError(f"Couldn't reach {url}: {e}") from e


def resolve_latest() -> str:
    """The latest repoutils version on PyPI."""
    raw = _fetch_text(PYPI_URL, {"Accept": "application/json"})
    try:
        data = json.loads(raw)
        version = str(data["info"]["version"])
    except (ValueError, KeyError, TypeError) as e:
        raise PrepareError("Couldn't read the latest repoutils version from PyPI.") from e
    if not is_valid_version(version):
        raise PrepareError(f"PyPI returned an unexpected repoutils version: {version!r}.")
    return version


def resolve_git_ref(ref: str) -> str:
    """The full commit SHA that ref resolves to in sjktools/repoutils."""
    headers = {
        "Accept": "application/vnd.github.sha",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token.strip()}"
    url = f"{GITHUB_API_URL}/{urllib.parse.quote(ref, safe='')}"
    sha = _fetch_text(url, headers).strip()
    if not is_full_sha(sha):
        raise PrepareError(f"GitHub returned an unexpected commit SHA for {ref!r}.")
    return sha


def _parse_version_output(output: str) -> str:
    """Extract a valid PEP 440 version from `repoutils --version` output, or empty string."""
    for line in output.splitlines():
        tokens = line.strip().split()
        if tokens and is_valid_version(tokens[-1]):
            return tokens[-1]
    return ""


class EnvironmentCache:
    """Manages cached virtual environments for non-bundled repoutils versions."""

    def __init__(
        self,
        cache_dir: Path,
        bundled: Sequence[str],
        *,
        max_cached: int = DEFAULT_MAX_CACHED,
    ) -> None:
        self._cache_dir = cache_dir
        self._bundled = list(bundled)
        self._max_cached = max_cached
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}
        self._active: dict[str, int] = {}
        self._cached_bundled_version: str | None = None
        if cache_dir.exists():
            self._cleanup_leftover_staging()

    def _cleanup_leftover_staging(self) -> None:
        for entry in self._cache_dir.iterdir():
            if entry.name.startswith(".tmp-"):
                shutil.rmtree(entry, ignore_errors=True)

    def _key_lock(self, key: str) -> threading.Lock:
        with self._guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._locks[key] = lock
            return lock

    def bundled_version(self) -> str:
        """The cached version shipped with this worker, or an empty string if unavailable."""
        with self._guard:
            if self._cached_bundled_version is not None:
                return self._cached_bundled_version
        version = self._detect_bundled_version()
        if not is_valid_version(version):
            # Such as an odd version from the package's metadata, which the controller would refuse.
            version = ""
        with self._guard:
            self._cached_bundled_version = version
        return version

    def _detect_bundled_version(self) -> str:
        bundled_bin = str(Path(sys.executable).parent / "repoutils")
        if self._bundled == [bundled_bin]:
            # A KeyError, or None, where the metadata has no Version, which is then unknown.
            with contextlib.suppress(importlib.metadata.PackageNotFoundError, KeyError, OSError, UnicodeError):
                return importlib.metadata.version("repoutils") or ""
        try:
            result = subprocess.run(
                [*self._bundled, "--version"],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
                env=process.clean_env(),
            )
        except OSError, subprocess.SubprocessError, UnicodeError:
            return ""
        if result.returncode != 0:
            return ""
        return _parse_version_output(result.stdout)

    def prepare(
        self,
        source: str,
        ref: str,
        on_line: Callable[[str], None],
        should_stop: Callable[[], bool],
    ) -> PreparedRepoutils:
        """Resolve and prepare the repoutils executable for (source, ref)."""
        if error := validate_repoutils(source, ref):
            raise process.JobError(error)
        if source == "bundled":
            return PreparedRepoutils(list(self._bundled), self.bundled_version())
        key, spec, resolved = self._resolve(source, ref)
        if should_stop():
            raise PrepareError("Stopped while preparing repoutils.")
        key_dir = self._cache_dir / key
        with self._key_lock(key):
            # Check and claim the environment together, under the guard that _evict holds, so that it can't go
            # between the two.
            if not self._claim(key):
                self._build_env(key, spec, key_dir, on_line, should_stop)
                if not self._claim(key):
                    raise PrepareError(f"The environment for {spec} went missing as soon as it was built.")
        self._evict()
        executable = str(key_dir / ".venv" / "bin" / "repoutils")
        return PreparedRepoutils([executable], resolved, release=lambda: self._release(key))

    @staticmethod
    def _resolve(source: str, ref: str) -> tuple[str, str, str]:
        if source == "version":
            return f"pypi-{ref}", f"repoutils=={ref}", ref
        if source == "latest":
            version = resolve_latest()
            return f"pypi-{version}", f"repoutils=={version}", version
        sha = resolve_git_ref("main" if source == "main" else ref)
        return f"git-{sha}", f"git+https://github.com/{REPOUTILS_REPOSITORY}.git@{sha}", sha

    def _build_env(
        self,
        key: str,
        spec: str,
        key_dir: Path,
        on_line: Callable[[str], None],
        should_stop: Callable[[], bool],
    ) -> None:
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        staging = self._cache_dir / f".tmp-{key}-{os.getpid()}-{threading.get_ident()}"
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True)
        try:
            venv_dir = staging / ".venv"
            on_line(f"swactory: Preparing repoutils ({spec})...")
            # --relocatable keeps the installed scripts working after staging is renamed to key_dir.
            self._run_uv(
                ["uv", "venv", "--relocatable", "--python", sys.executable, str(venv_dir)],
                on_line,
                should_stop,
            )
            self._run_uv(
                ["uv", "pip", "install", "--python", str(venv_dir / "bin" / "python"), spec],
                on_line,
                should_stop,
            )
            if not (venv_dir / "bin" / "repoutils").exists():
                raise PrepareError(f"Installed {spec}, but repoutils wasn't found in the environment.")
            (staging / ".ready").write_text("", encoding="utf-8")
            if key_dir.exists():
                shutil.rmtree(key_dir, ignore_errors=True)
            os.replace(staging, key_dir)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise

    @staticmethod
    def _run_uv(
        args: Sequence[str],
        on_line: Callable[[str], None],
        should_stop: Callable[[], bool],
    ) -> None:
        try:
            proc = subprocess.Popen(
                args,
                env=process.clean_env(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError as e:
            raise PrepareError(f"Couldn't run {args[0]}: {e}") from e
        assert proc.stdout is not None

        def read_output(stream: IO[bytes]) -> None:
            with io.TextIOWrapper(stream, encoding="utf-8", errors="replace") as text:
                while line := text.readline(MAX_LINE_LENGTH):
                    on_line(line.rstrip("\r\n"))

        reader = threading.Thread(target=read_output, args=(proc.stdout,), daemon=True)
        reader.start()
        try:
            while (exit_code := proc.poll()) is None:
                if should_stop():
                    process.interrupt(proc.pid)
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        proc.wait(_STOP_GRACE)
                    raise PrepareError("Stopped while preparing repoutils.")
                time.sleep(_POLL_INTERVAL)
        finally:
            # However it ended, even by an exception, leave nothing of uv's running, such as a build backend.
            process.kill_group(proc.pid)
            proc.wait()
            reader.join(_STOP_GRACE)
        if exit_code != 0:
            raise PrepareError(f"uv exited with status {exit_code}.")

    def _claim(self, key: str) -> bool:
        """Mark the environment for key as in use, and as just used, if it's ready."""
        ready = self._cache_dir / key / ".ready"
        with self._guard:
            try:
                # Not touch(), which would make the marker again in an environment that's gone.
                os.utime(ready)
            except OSError:
                return False
            self._active[key] = self._active.get(key, 0) + 1
            return True

    def _release(self, key: str) -> None:
        with self._guard:
            count = self._active.get(key, 0)
            if count <= 1:
                self._active.pop(key, None)
            else:
                self._active[key] = count - 1

    def _evict(self) -> None:
        to_delete: list[Path] = []
        with self._guard:
            ready_entries: list[tuple[float, Path]] = []
            for entry in self._cache_dir.iterdir():
                if entry.name.startswith("."):
                    continue
                try:
                    # Skipping anything that isn't a ready environment, such as a stray file.
                    ready_entries.append(((entry / ".ready").stat().st_mtime, entry))
                except OSError:
                    continue
            ready_entries.sort(key=lambda item: item[0], reverse=True)
            for _mtime, entry in ready_entries[self._max_cached :]:
                if self._active.get(entry.name, 0) > 0:
                    continue
                stale = self._cache_dir / f".tmp-evict-{entry.name}-{os.getpid()}-{threading.get_ident()}"
                with contextlib.suppress(OSError):
                    os.replace(entry, stale)
                    to_delete.append(stale)
        for path in to_delete:
            shutil.rmtree(path, ignore_errors=True)
