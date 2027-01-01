"""Tests for `swactory worker-install` and `swactory worker-service`, which use nothing from Django."""

import io
import json
import os
import plistlib
import shlex
import stat
import sys
import tarfile
import urllib.error
from collections.abc import Mapping, Sequence
from email.message import Message
from pathlib import Path
from typing import override
from unittest import mock

import pytest

from swactory import cli
from swactory.protocol import WorkerSettings
from swactory.worker import install
from swactory.worker import main as worker_main

COMMIT = "0123456789abcdef0123456789abcdef01234567"
OLDER = "fedcba9876543210fedcba9876543210fedcba98"
HEAD_URL = "https://api.github.com/repos/skissane/swactory/commits/main"


def tarball(commit: str, top: str | None = None) -> bytes:
    """GitHub's tarball of ``commit``: its files in ``swactory-<commit>/``."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, text in (("pyproject.toml", "[project]\n"), ("src/swactory/__init__.py", "")):
            data = text.encode()
            info = tarfile.TarInfo(f"{top or f'swactory-{commit}'}/{name}")
            info.size = len(data)
            info.mode = 0o644
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def tarball_url(commit: str) -> str:
    return f"https://codeload.github.com/skissane/swactory/tar.gz/{commit}"


class FakeSystem(install.System):
    """A host that records its commands, answers the questions, and serves GitHub's answers."""

    def __init__(
        self,
        *,
        system: str = "linux",
        machine: str = "x86_64",
        root: bool = False,
        uv: str | None = "/usr/bin/uv",
        loaded: int = 0,
        head: bytes = f"{COMMIT}\n".encode(),
        tarballs: Mapping[str, bytes] | None = None,
        controller: str = "https://swactory.example.com",
        token: str = "swactory_worker_abc-1",
        client_id: str = "0123abcd.access",
        client_secret: str = "c0ffee",
        release_rc: int = 0,
        lingers: bool = True,
    ) -> None:
        self.system = system
        self.lingers = lingers
        self._machine = machine
        self.root = root
        self.uv = uv
        # How many times `launchctl print` finds the agent loaded.
        self.loaded = loaded
        self.slept = 0
        served = {COMMIT: tarball(COMMIT)} if tarballs is None else tarballs
        self.responses = {HEAD_URL: head} | {tarball_url(commit): body for commit, body in served.items()}
        self.controller = controller
        self.token = token
        self.client_id = client_id
        self.client_secret = client_secret
        self.release_rc = release_rc
        self.questions = 0
        self.commands: list[str] = []
        self.environments: list[Mapping[str, str | None]] = []
        self.release_calls: list[tuple[Path, list[str]]] = []
        self.said: list[str] = []

    @override
    def platform(self) -> str:
        return self.system

    @override
    def machine(self) -> str:
        return self._machine

    @override
    def uid(self) -> int:
        return 501

    @override
    def is_root(self) -> bool:
        return self.root

    @override
    def linger_off(self) -> bool:
        return not self.lingers

    @override
    def which(self, command: str) -> str | None:
        return self.uv

    @override
    def run(self, args: Sequence[str], env: Mapping[str, str | None] | None = None) -> None:
        self.commands.append(" ".join(args))
        if env is not None:
            self.environments.append(env)
        if args[1:2] == ["sync"]:
            # As uv makes the release's environment.
            command = Path(args[3]) / ".venv" / "bin" / "swactory"
            command.parent.mkdir(parents=True)
            command.write_text("")
            (command.parent / "python").symlink_to(sys.executable)

    @override
    def succeeds(self, args: Sequence[str]) -> bool:
        self.commands.append(" ".join(args))
        self.loaded -= 1
        return self.loaded >= 0

    @override
    def sleep(self, seconds: float) -> None:
        self.slept += 1

    @override
    def run_release(self, command: Path, args: Sequence[str]) -> int:
        self.release_calls.append((command, list(args)))
        return self.release_rc

    @override
    def http_get(self, url: str, headers: Mapping[str, str], limit: int) -> bytes:
        if url not in self.responses:
            raise install.InstallError(f"{url}: HTTP 404")
        return self.responses[url]

    @override
    def ask(self, prompt: str) -> str:
        self.questions += 1
        return f" {self.client_id if 'client ID' in prompt else self.controller} "

    @override
    def ask_secret(self, prompt: str) -> str:
        self.questions += 1
        return self.client_secret if "client secret" in prompt else self.token

    @override
    def say(self, message: str) -> None:
        self.said.append(message)


def run_main(system: FakeSystem, home: Path, *args: str, release: str | None = None) -> int:
    """Run worker-install from ``release``'s release, or with None from somewhere else, such as a checkout."""
    paths = install.Paths(home)
    if release is None:
        source = home / "checkout" / "src" / "swactory" / "worker" / "install.py"
    else:
        source = paths.releases_dir / release / ".venv" / "lib" / "swactory" / "worker" / "install.py"
    return install.main(list(args), system, paths, source)


def make_release(paths: install.Paths, commit: str, mtime: float = 0) -> Path:
    """A complete release of ``commit``, made at ``mtime``."""
    release = paths.releases_dir / commit
    release.mkdir(parents=True, exist_ok=True)
    (release / install.MARKER).write_text(commit)
    if mtime:
        os.utime(release / install.MARKER, (mtime, mtime))
    return release


def writable(path: Path) -> bool:
    return bool(path.lstat().st_mode & 0o222)


def test_install_makes_the_release_and_hands_off_to_it(tmp_path: Path) -> None:
    paths = install.Paths(tmp_path)
    system = FakeSystem(release_rc=3)
    assert run_main(system, tmp_path) == 3

    release = paths.releases_dir / COMMIT
    assert system.commands == [
        f"/usr/bin/uv sync --project {release} --frozen --no-dev --group repoutils --no-editable --managed-python"
        " --compile-bytecode",
    ]
    assert system.environments == [{"UV_PROJECT_ENVIRONMENT": None, "UV_PYTHON_INSTALL_DIR": str(paths.python_dir)}]
    assert system.release_calls == [(release / ".venv/bin/swactory", ["worker-install", "--target", COMMIT])]
    assert (release / "pyproject.toml").read_text() == "[project]\n"
    assert (release / install.MARKER).read_text() == f"{COMMIT}\n"
    # Read-only, apart from the links into the Python it runs on.
    entries = [release, *release.rglob("*")]
    assert not any(writable(entry) for entry in entries if not entry.is_symlink())
    assert writable(Path(sys.executable).resolve())
    assert sorted(entry.name for entry in paths.releases_dir.iterdir()) == [COMMIT]
    # The release does the rest.
    assert not paths.env_file.exists()
    assert not paths.current.exists()

    # A complete release is used as it is.
    system = FakeSystem(tarballs={})
    assert run_main(system, tmp_path, "--target", COMMIT) == 0
    assert system.commands == []
    assert len(system.release_calls) == 1


def test_a_half_made_release_is_made_again(tmp_path: Path) -> None:
    paths = install.Paths(tmp_path)
    stale = paths.releases_dir / COMMIT / "stale"
    stale.mkdir(parents=True)
    install.make_read_only(paths.releases_dir / COMMIT)
    system = FakeSystem()
    assert run_main(system, tmp_path) == 0
    assert not stale.exists()
    assert install.is_complete(paths.releases_dir / COMMIT)


@pytest.mark.parametrize(
    ("system", "args", "message"),
    [
        (FakeSystem(head=b"<html>"), [], f"{HEAD_URL}: not a commit"),
        (FakeSystem(tarballs={}), [], f"{tarball_url(COMMIT)}: HTTP 404"),
        (FakeSystem(tarballs={COMMIT: tarball(COMMIT, top="other")}), [], "0123456: the tarball isn't one commit's"),
        (FakeSystem(uv=None), [], "uv: command not found"),
        (FakeSystem(), ["--target", "abc1234"], "--target: abc1234: not a full commit SHA"),
        (FakeSystem(), ["--purge"], "--purge requires --uninstall"),
        (FakeSystem(), ["--uninstall", f"--target={COMMIT}"], "--target can't be used with --uninstall"),
        (FakeSystem(root=True), [], "not as root"),
    ],
)
def test_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], system: FakeSystem, args: list[str], message: str
) -> None:
    assert run_main(system, tmp_path, *args) == 1
    assert message in capsys.readouterr().err
    assert system.release_calls == []
    # Nothing is left half made.
    releases = install.Paths(tmp_path).releases_dir
    assert not releases.exists() or list(releases.iterdir()) == []


def test_the_release_sets_up_systemd(tmp_path: Path) -> None:
    paths = install.Paths(tmp_path)
    make_release(paths, COMMIT)
    system = FakeSystem()
    assert run_main(system, tmp_path, f"--target={COMMIT}", release=COMMIT) == 0
    settings = paths.env_file.read_text()
    assert (
        "\nSWACTORY_CONTROLLER=https://swactory.example.com\nSWACTORY_WORKER_TOKEN=swactory_worker_abc-1\n" in settings
    )
    assert "\nSWACTORY_WORKER_OPTIONS=" not in settings
    assert "\n#SWACTORY_WORKER_OPTIONS=\n" in settings
    assert stat.S_IMODE(paths.env_file.stat().st_mode) == 0o600
    assert paths.current.readlink() == paths.releases_dir / COMMIT
    assert paths.unit_file.read_text() == install.render_unit(paths.current)
    commands = [
        "systemctl --user daemon-reload",
        "systemctl --user enable --quiet swactory-worker",
        "systemctl --user restart swactory-worker",
    ]
    assert system.commands == commands
    assert system.release_calls == []

    # Again, keeping the settings.
    paths.env_file.write_text("kept")
    system = FakeSystem()
    assert run_main(system, tmp_path, release=COMMIT) == 0
    assert (system.questions, system.commands) == (0, commands)
    assert paths.env_file.read_text() == "kept"
    assert not any("linger" in line for line in system.said)


def test_the_release_warns_when_linger_is_off(tmp_path: Path) -> None:
    make_release(install.Paths(tmp_path), COMMIT)
    system = FakeSystem(lingers=False)
    assert run_main(system, tmp_path, f"--target={COMMIT}", release=COMMIT) == 0
    assert any("linger is off" in line and install.ENABLE_LINGER in line for line in system.said)


@pytest.mark.parametrize(
    ("systemd", "lingering", "expected"),
    [(True, False, True), (True, True, False), (False, False, False)],
)
def test_linger_off(tmp_path: Path, systemd: bool, lingering: bool, expected: bool) -> None:
    runtime = tmp_path / "run/systemd/system"
    linger = tmp_path / "var/lib/systemd/linger"
    linger.mkdir(parents=True)
    if systemd:
        runtime.mkdir(parents=True)
    if lingering:
        (linger / "taba").touch()
    assert install.linger_off("taba", linger_dir=linger, runtime_dir=runtime) is expected


def test_linger_off_for_this_user(tmp_path: Path) -> None:
    runtime = tmp_path / "system"
    runtime.mkdir()
    assert install.linger_off(linger_dir=tmp_path / "linger", runtime_dir=runtime)
    # An unknown user can't be told apart from one whose linger is on.
    with mock.patch("pwd.getpwuid", side_effect=KeyError):
        assert not install.linger_off(linger_dir=tmp_path / "linger", runtime_dir=runtime)


def test_the_release_sets_up_launchd(tmp_path: Path) -> None:
    paths = install.Paths(tmp_path)
    make_release(paths, COMMIT)
    system = FakeSystem(system="darwin", machine="arm64")
    assert run_main(system, tmp_path, release=COMMIT) == 0
    agent = plistlib.loads(paths.plist_file.read_bytes())
    assert agent["ProgramArguments"] == [
        str(paths.current / ".venv/bin/swactory"),
        "worker-service",
        str(paths.env_file),
    ]
    assert agent["KeepAlive"] == {"SuccessfulExit": False}
    assert agent["ExitTimeOut"] == 90
    assert agent["EnvironmentVariables"]["PATH"].startswith(f"{tmp_path}/.local/bin:/opt/homebrew/bin:")
    assert agent["StandardErrorPath"] == str(paths.log_file)
    assert paths.log_file.parent.is_dir()
    target = "gui/501/io.github.skissane.swactory-worker"
    assert system.commands == [f"launchctl print {target}", f"launchctl bootstrap gui/501 {paths.plist_file}"]
    assert not paths.unit_file.exists()

    # Reloaded, to read the agent again, once launchd has unloaded it.
    system = FakeSystem(system="darwin", machine="arm64", loaded=2)
    assert run_main(system, tmp_path, release=COMMIT) == 0
    assert system.commands == [
        f"launchctl print {target}",
        f"launchctl bootout {target}",
        f"launchctl print {target}",
        f"launchctl print {target}",
        f"launchctl bootstrap gui/501 {paths.plist_file}",
    ]
    assert system.slept == 1


def test_launchd_doesnt_unload(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    paths = install.Paths(tmp_path)
    make_release(paths, COMMIT)
    system = FakeSystem(system="darwin", machine="arm64", loaded=1000)
    assert run_main(system, tmp_path, release=COMMIT) == 1
    assert "launchd hasn't unloaded io.github.skissane.swactory-worker after 120 seconds" in capsys.readouterr().err
    assert system.slept == 120


def test_intel_mac_installs_without_refusing_options(tmp_path: Path) -> None:
    paths = install.Paths(tmp_path)
    make_release(paths, COMMIT)
    system = FakeSystem(system="darwin", machine="x86_64")
    assert run_main(system, tmp_path, release=COMMIT) == 0
    assert system.commands


def test_migrate_env_file_strips_moved_options(tmp_path: Path) -> None:
    paths = install.Paths(tmp_path)
    make_release(paths, COMMIT)
    paths.env_file.parent.mkdir(parents=True)
    paths.env_file.write_text(
        "SWACTORY_CONTROLLER=https://swactory.example.com\n"
        "# A comment, and a blank line, which stay.\n"
        "\n"
        "SWACTORY_WORKER_TOKEN=tok\n"
        'SWACTORY_WORKER_OPTIONS="--on-host --jobs 3 --directory /tmp/state --allow-http"\n'
    )
    paths.env_file.chmod(0o600)
    system = FakeSystem()
    assert run_main(system, tmp_path, release=COMMIT) == 0
    assert stat.S_IMODE(paths.env_file.stat().st_mode) == 0o600
    assert "# A comment, and a blank line, which stay.\n\n" in paths.env_file.read_text()
    assert install.parse_env_file(paths.env_file.read_text()) == {
        "SWACTORY_CONTROLLER": "https://swactory.example.com",
        "SWACTORY_WORKER_TOKEN": "tok",
        "SWACTORY_WORKER_OPTIONS": "--directory /tmp/state --allow-http",
    }
    migrated = paths.migrated_settings_file
    assert migrated.parent == paths.env_file.parent
    assert stat.S_IMODE(migrated.stat().st_mode) == 0o600
    assert json.loads(migrated.read_text()) == {"max_jobs": 3, "isolate": False}
    assert any("Removed --isolate/--on-host/--jobs" in line for line in system.said)


def test_migrate_env_file_comments_out_empty_options(tmp_path: Path) -> None:
    paths = install.Paths(tmp_path)
    make_release(paths, COMMIT)
    paths.env_file.parent.mkdir(parents=True)
    paths.env_file.write_text(
        "SWACTORY_CONTROLLER=https://swactory.example.com\n"
        "SWACTORY_WORKER_TOKEN=tok\n"
        "SWACTORY_WORKER_OPTIONS=--isolate --jobs=2\n"
    )
    assert run_main(FakeSystem(), tmp_path, release=COMMIT) == 0
    assert "\n#SWACTORY_WORKER_OPTIONS=\n" in paths.env_file.read_text()
    assert json.loads(paths.migrated_settings_file.read_text()) == {"max_jobs": 2, "isolate": True}


def test_migrate_env_file_keeps_a_lone_quoted_option(tmp_path: Path) -> None:
    paths = install.Paths(tmp_path)
    paths.env_file.parent.mkdir(parents=True)
    paths.env_file.write_text("SWACTORY_WORKER_OPTIONS=\"--isolate '--directory=/tmp/my worker'\"\n")
    install.migrate_env_file(FakeSystem(), paths)
    options = install.parse_env_file(paths.env_file.read_text())["SWACTORY_WORKER_OPTIONS"]
    assert shlex.split(options) == ["--directory=/tmp/my worker"]


def test_migrate_env_file_leaves_other_options(tmp_path: Path) -> None:
    paths = install.Paths(tmp_path)
    paths.env_file.parent.mkdir(parents=True)
    text = "SWACTORY_WORKER_OPTIONS=--allow-http\n"
    paths.env_file.write_text(text)
    install.migrate_env_file(FakeSystem(), paths)
    assert paths.env_file.read_text() == text
    assert not paths.migrated_settings_file.exists()


@pytest.mark.parametrize(
    ("options", "max_jobs"),
    [("--jobs x", 1), ("--jobs=x", 1), ("--jobs", 1), ("--jobs 99", 64), ("--jobs=0", 1)],
)
def test_migrate_env_file_odd_jobs(options: str, max_jobs: int) -> None:
    assert install._extract_moved_options(shlex.split(options)) == ([], WorkerSettings(max_jobs, True))


def test_replace_private_file_cleans_up_after_a_failure(tmp_path: Path) -> None:
    path = tmp_path / "file"
    with mock.patch.object(os, "replace", side_effect=OSError("full")), pytest.raises(OSError, match="full"):
        install.replace_private_file(path, "text")
    assert list(tmp_path.iterdir()) == []


def test_migrate_env_file_invalid_quotes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    paths = install.Paths(tmp_path)
    make_release(paths, COMMIT)
    paths.env_file.parent.mkdir(parents=True)
    paths.env_file.write_text('SWACTORY_WORKER_OPTIONS="--isolate\n')
    assert run_main(FakeSystem(), tmp_path, release=COMMIT) == 1
    assert "invalid SWACTORY_WORKER_OPTIONS" in capsys.readouterr().err


def test_old_releases_are_pruned(tmp_path: Path) -> None:
    paths = install.Paths(tmp_path)
    for day, commit in enumerate(("1" * 40, "2" * 40, "3" * 40, "4" * 40), start=1):
        make_release(paths, commit, mtime=day * 86400)
    # The current one is kept even if it's the oldest, as after a rollback.
    make_release(paths, COMMIT, mtime=1)
    (paths.releases_dir / f".{OLDER}.unpack").mkdir()
    (paths.releases_dir / OLDER).mkdir()
    install.make_read_only(paths.releases_dir / ("1" * 40))
    system = FakeSystem()
    assert run_main(system, tmp_path, release=COMMIT) == 0
    assert sorted(entry.name for entry in paths.releases_dir.iterdir()) == sorted([COMMIT, "3" * 40, "4" * 40])
    assert f"Removed old release {'1' * 40}" in system.said
    assert f"Removed old release .{OLDER}.unpack" in system.said


def test_uninstall(tmp_path: Path) -> None:
    paths = install.Paths(tmp_path)
    make_release(paths, COMMIT)
    assert run_main(FakeSystem(), tmp_path, release=COMMIT) == 0
    install.make_read_only(paths.releases_dir / COMMIT)
    system = FakeSystem()
    assert run_main(system, tmp_path, "--uninstall") == 0
    assert system.commands == [
        "systemctl --user disable --now --quiet swactory-worker",
        "systemctl --user daemon-reload",
    ]
    assert not paths.unit_file.exists()
    assert not paths.data_dir.exists()
    assert f"Kept {paths.env_file} (use --purge to remove it)" in system.said

    system = FakeSystem()
    assert run_main(system, tmp_path, "--uninstall", "--purge") == 0
    assert system.commands == []
    assert not paths.env_file.exists()
    assert run_main(FakeSystem(), tmp_path, "--uninstall") == 0


def test_uninstall_on_macos(tmp_path: Path) -> None:
    paths = install.Paths(tmp_path)
    make_release(paths, COMMIT)
    assert run_main(FakeSystem(system="darwin", machine="arm64"), tmp_path, release=COMMIT) == 0
    system = FakeSystem(system="darwin", loaded=1)
    assert run_main(system, tmp_path, "--uninstall") == 0
    target = "gui/501/io.github.skissane.swactory-worker"
    assert system.commands == [f"launchctl print {target}", f"launchctl bootout {target}", f"launchctl print {target}"]
    assert not paths.plist_file.exists()


def test_own_release(tmp_path: Path) -> None:
    paths = install.Paths(tmp_path)
    inside = paths.releases_dir / COMMIT / ".venv" / "lib" / "install.py"
    assert install.own_release(paths, inside) == COMMIT
    assert install.own_release(paths, paths.releases_dir / "abc" / "install.py") is None
    assert install.own_release(paths, tmp_path / "checkout" / "install.py") is None


def test_parse_env_file() -> None:
    text = '# comment\n; also\n\nA=1\n B = \'two words\' \nC="x"\nD="\nnot a setting\n'
    assert install.parse_env_file(text) == {"A": "1", "B": "two words", "C": "x", "D": '"'}


def test_the_unit() -> None:
    unit = install.render_unit(Path("/home/a user/100%/$x/current"))
    assert (
        'ExecStart="/home/a user/100%%/$$x/current/.venv/bin/swactory" worker'
        " --controller ${SWACTORY_CONTROLLER} $SWACTORY_WORKER_OPTIONS\n" in unit
    )
    # The default would send SIGTERM to repoutils, which leaves its agent running.
    assert "\nKillMode=mixed\n" in unit


@pytest.mark.parametrize(
    "system",
    [
        FakeSystem(controller="swactory.example.com", token="abc"),
        FakeSystem(controller="https://x", token="two\nlines"),
        FakeSystem(token="", client_id=""),
        FakeSystem(token="", client_secret="a=b"),
    ],
)
def test_bad_answers(tmp_path: Path, system: FakeSystem) -> None:
    make_release(install.Paths(tmp_path), COMMIT)
    assert run_main(system, tmp_path, release=COMMIT) == 1
    assert not install.Paths(tmp_path).env_file.exists()


def test_a_service_token_alone(tmp_path: Path) -> None:
    paths = install.Paths(tmp_path)
    make_release(paths, COMMIT)
    system = FakeSystem(token=" ")
    assert run_main(system, tmp_path, f"--target={COMMIT}", release=COMMIT) == 0
    assert system.questions == 4
    assert install.parse_env_file(paths.env_file.read_text()) == {
        "SWACTORY_CONTROLLER": "https://swactory.example.com",
        "SWACTORY_CF_ACCESS_CLIENT_ID": "0123abcd.access",
        "SWACTORY_CF_ACCESS_CLIENT_SECRET": "c0ffee",
    }


def test_settings_need_a_token_or_a_service_token() -> None:
    with pytest.raises(install.InstallError, match="needs a token or a service token"):
        install.render_env_file("https://swactory.example.com", "")


def test_worker_service(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    env_file = tmp_path / "worker.env"
    env_file.write_text(
        "SWACTORY_CONTROLLER=https://swactory.example.com\nSWACTORY_WORKER_TOKEN=t\n"
        "SWACTORY_WORKER_OPTIONS=--directory /tmp/state --allow-http\n"
    )
    calls: list[list[str]] = []

    def worker(args: list[str]) -> int:
        calls.append(args)
        return 4

    with mock.patch.dict(os.environ):
        assert install.service_main([str(env_file)], worker) == 4
        assert os.environ["SWACTORY_WORKER_TOKEN"] == "t"
    assert calls == [["--controller", "https://swactory.example.com", "--directory", "/tmp/state", "--allow-http"]]

    assert install.service_main([], worker) == 2
    assert install.service_main(["--help"], worker) == 2
    assert "usage: swactory worker-service ENV_FILE" in capsys.readouterr().err
    assert install.service_main([str(tmp_path / "missing")], worker) == 1
    assert "swactory worker-service: error:" in capsys.readouterr().err
    assert len(calls) == 1


def test_the_command_line() -> None:
    with mock.patch.object(install, "main", return_value=5) as main:
        assert cli.main(["worker-install", "--target", COMMIT]) == 5
    main.assert_called_once_with(["--target", COMMIT])
    with mock.patch.object(install, "service_main", return_value=6) as service:
        assert cli.main(["worker-service", "worker.env"]) == 6
    service.assert_called_once_with(["worker.env"], worker_main.main)
    with mock.patch("swactory.worker.upgrade.run_upgrade", return_value=7) as run_upgrade:
        assert cli.main(["worker-upgrade", "--target", COMMIT, "--directory", "/tmp/d"]) == 7
    run_upgrade.assert_called_once_with(["--target", COMMIT, "--directory", "/tmp/d"])


class Response(io.BytesIO):
    status = 200


def test_the_real_system(tmp_path: Path) -> None:
    system = install.System()
    assert system.platform() == sys.platform
    assert system.machine()
    assert system.uid() == os.getuid()
    assert system.is_root() == (os.geteuid() == 0)
    assert system.which("no-such-command") is None

    script = "import os, sys; sys.exit(0 if os.environ.get('A') == '1' and 'HOME' not in os.environ else 3)"
    system.run([sys.executable, "-c", script], env={"A": "1", "HOME": None})
    with pytest.raises(install.InstallError, match="failed: exit status 3"):
        system.run([sys.executable, "-c", script])
    with pytest.raises(install.InstallError, match="no-such-command: command not found"):
        system.run(["no-such-command"])
    assert system.succeeds([sys.executable, "-c", ""]) is True
    assert system.succeeds([sys.executable, "-c", "raise SystemExit(1)"]) is False
    assert system.succeeds(["no-such-command"]) is False
    command = tmp_path / "swactory"
    command.write_text("#!/bin/sh\nexit 7\n")
    command.chmod(0o755)
    assert system.run_release(command, ["worker-install"]) == 7

    with mock.patch("urllib.request.urlopen", return_value=Response(b"body")) as urlopen:
        assert system.http_get("https://example.com/", {"Accept": "x"}, 4) == b"body"
    request = urlopen.call_args.args[0]
    assert (request.get_header("Accept"), request.get_header("User-agent")) == ("x", "swactory-worker-install")
    with (
        mock.patch("urllib.request.urlopen", return_value=Response(b"bodies")),
        pytest.raises(install.InstallError, match="more than 4 bytes"),
    ):
        system.http_get("https://example.com/", {}, 4)
    error = urllib.error.HTTPError("https://example.com/", 404, "Not Found", Message(), io.BytesIO())
    with (
        mock.patch("urllib.request.urlopen", side_effect=error),
        pytest.raises(install.InstallError, match=r"^https://example\.com/: HTTP 404$"),
    ):
        system.http_get("https://example.com/", {}, 4)
    with (
        mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError("no route")),
        pytest.raises(install.InstallError, match=r"^https://example\.com/: no route$"),
    ):
        system.http_get("https://example.com/", {}, 4)

    with mock.patch("builtins.input", return_value="a"), mock.patch("getpass.getpass", return_value="b"):
        assert (system.ask("?"), system.ask_secret("?")) == ("a", "b")


def test_say(capsys: pytest.CaptureFixture[str]) -> None:
    with mock.patch("time.sleep") as sleep:
        install.System().sleep(2)
    sleep.assert_called_once_with(2)
    install.System().say("hello")
    assert capsys.readouterr().out == "hello\n"
    with mock.patch.object(install, "linger_off", return_value=True):
        assert install.System().linger_off()


def test_remove(tmp_path: Path) -> None:
    assert install.remove(tmp_path / "missing") is False
    (tmp_path / "file").write_text("")
    assert install.remove(tmp_path / "file") is True
