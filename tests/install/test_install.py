"""Tests for install/install.py, which uses only the standard library, so these don't use Django either."""

import contextlib
import datetime
import io
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import override
from unittest import mock

import pytest

from install import install

COMMIT = "0123456789abcdef0123456789abcdef01234567"
OLDER = "fedcba9876543210fedcba9876543210fedcba98"
REPO = Path(__file__).resolve().parents[2]


class FakeSystem(install.System):
    """A host with canned ``ip -j`` output, answers to prompts, and ARP replies."""

    def __init__(
        self,
        *,
        answers: Sequence[str] = (),
        interactive: bool = True,
        env_file: str | None = None,
        time_zone: str | None = "Etc/UTC",
        failing: Sequence[str] = (),
        files: bool = False,
        root: bool = True,
        active: bool = False,
        local_images: Sequence[str] = (),
        images: str = "",
        buildx: bool = True,
        no_installer: bool = False,
        installer_rc: int = 0,
    ) -> None:
        self.buildx = buildx
        self.no_installer = no_installer
        self.installer_rc = installer_rc
        self.installer_calls: list[tuple[Path, list[str]]] = []
        self.answers = list(answers)
        self.prompts: list[str] = []
        self._interactive = interactive
        self.env_file = env_file
        self._time_zone = time_zone
        self.failing = set(failing)
        self.warnings: list[str] = []
        self.files = files
        self.root = root
        self.active = active
        self.local_images = set(local_images)
        self.images = images
        self.commands: list[str] = []
        self.chowned: list[tuple[Path, int, int]] = []

    @override
    def run(self, args: Sequence[str], *, timeout: float = 60, show_output: bool = False) -> str:
        command = " ".join(args).removeprefix("/usr/bin/")
        self.commands.append(command)
        if any(command.startswith(prefix) for prefix in self.failing):
            raise install.InstallError(f"`{command}` failed")
        match command.split():
            case ["systemctl", *_]:
                return ""
            case ["docker", "image", "ls", *_]:
                return self.images
            case ["docker", "image", "rm", *_] | ["docker", "pull", *_] | ["docker", "buildx", "build", *_]:
                return ""
            case ["docker", "create", _]:
                return "c0ffee\n"
            case ["docker", "cp", "c0ffee:/app/host/.", destination]:
                if self.no_installer:
                    raise install.InstallError("`docker cp` failed: Could not find the file /app/host")
                # As the Dockerfile copies them into the image.
                shutil.copytree(
                    REPO / "install", Path(destination, "install"), ignore=shutil.ignore_patterns("__pycache__")
                )
                Path(destination, "compose").mkdir()
                shutil.copy(REPO / "compose" / "compose.yaml", Path(destination, "compose"))
                return ""
            case ["docker", "rm", "--volumes", "c0ffee"]:
                return ""
            case ["docker", *_]:
                return "29.1.3\n"
            case ["git", "-c", _, "-C", _, "rev-parse", "HEAD"]:
                return COMMIT + "\n"
            case [_, script, "--init-status", "--upgrade-dir", _] if script.endswith("upgrade.py"):
                return ""
            case _:
                raise AssertionError(command)

    @override
    def run_installer(self, script: Path, args: Sequence[str]) -> int:
        self.installer_calls.append((script, list(args)))
        return self.installer_rc

    @override
    def time_zone(self) -> str | None:
        return self._time_zone

    @override
    def read_env_file(self, path: Path) -> dict[str, str] | None:
        if self.files:
            return super().read_env_file(path)
        return None if self.env_file is None else install.parse_env_file(self.env_file)

    @override
    def succeeds(self, args: Sequence[str]) -> bool:
        command = " ".join(args).removeprefix("/usr/bin/")
        self.commands.append(command)
        match command.split():
            case ["systemctl", "is-active", *_]:
                return self.active
            case ["docker", "image", "inspect", image]:
                return image in self.local_images
            case ["docker", "buildx", "version"]:
                return self.buildx
            case _:
                raise AssertionError(command)

    @override
    def which(self, command: str) -> str | None:
        return f"/usr/bin/{command}"

    @override
    def is_root(self) -> bool:
        return self.root

    @override
    def chown(self, path: Path, uid: int, gid: int) -> None:
        self.chowned.append((path, uid, gid))

    @override
    def interactive(self) -> bool:
        return self._interactive

    @override
    def ask(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self.answers.pop(0)

    @override
    def warn(self, message: str) -> None:
        self.warnings.append(message)


def dry_run(system: FakeSystem, *args: str) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        status = install.main(["--dry-run", *args], system)
    return status, stdout.getvalue(), stderr.getvalue()


def env_values(stdout: str) -> dict[str, str]:
    return install.parse_env_file(stdout)


# --- The env file and time zone -----------------------------------------------------------------------------------


def test_parse_and_render_env_file() -> None:
    text = "# A comment\n\nSWACTORY_WEB_PORT = 8001\nSWACTORY_EXTRA=1\nnot a setting\nSWACTORY_IMAGE=x:y\n"
    values = install.parse_env_file(text)
    assert values == {"SWACTORY_WEB_PORT": "8001", "SWACTORY_EXTRA": "1", "SWACTORY_IMAGE": "x:y"}
    rendered = install.render_env_file(values)
    assert rendered.splitlines()[2:] == ["SWACTORY_IMAGE=x:y", "SWACTORY_WEB_PORT=8001", "SWACTORY_EXTRA=1"]
    assert install.parse_env_file(rendered) == values


def test_example_env_has_every_key() -> None:
    example = install.parse_env_file((Path(__file__).resolve().parents[2] / "compose" / "example.env").read_text())
    assert set(install.ENV_KEYS) <= set(example)


@pytest.mark.parametrize(
    ("target", "zone"),
    [
        ("/usr/share/zoneinfo/Etc/UTC", "Etc/UTC"),
        ("../usr/share/zoneinfo/America/Argentina/Buenos_Aires", "America/Argentina/Buenos_Aires"),
        ("/usr/share/zoneinfo/posix/Europe/Paris", "Europe/Paris"),
        ("/usr/share/zoneinfo/", None),
        ("/etc/somewhere", None),
    ],
)
def test_time_zone_from_localtime(target: str, zone: str | None) -> None:
    assert install.time_zone_from_localtime(target) == zone


# --- The whole dry run --------------------------------------------------------------------------------------------


def test_dry_run_first_install() -> None:
    system = FakeSystem(interactive=False)
    status, stdout, stderr = dry_run(system)
    assert (status, stderr) == (0, "")
    assert stdout.startswith("# Would write /etc/opt/swactory/swactory.env:\n")
    values = env_values(stdout)
    assert list(values) == [*install.ENV_KEYS, install.PASSWORD_KEY]
    assert len(values.pop(install.PASSWORD_KEY)) >= 20
    assert values == {
        "SWACTORY_IMAGE": f"ghcr.io/skissane/swactory:sha-{COMMIT}",
        "SWACTORY_DATA_DIR": "/var/opt/swactory/db",
        "SWACTORY_UPGRADE_DIR": "/var/opt/swactory/upgrade",
        "SWACTORY_TIME_ZONE": "Etc/UTC",
        "SWACTORY_WEB_PORT": "8387",
    }


def test_dry_run_env_file_and_unknown_time_zone() -> None:
    system = FakeSystem(time_zone=None)
    status, stdout, stderr = dry_run(system, "--env-file=/tmp/swactory-test.env")
    assert (status, stderr) == (0, "")
    assert stdout.startswith("# Would write /tmp/swactory-test.env:\n")
    assert env_values(stdout)["SWACTORY_TIME_ZONE"] == "UTC"
    assert system.warnings == ["can't determine the host's time zone; using UTC"]


def existing_env() -> str:
    values = {key: f"kept-{key}" for key in install.ENV_KEYS if key != "SWACTORY_WEB_PORT"}
    values["SWACTORY_LOG_DRIVER"] = "local"
    return install.render_env_file(values)


def test_dry_run_keeps_the_existing_env_file() -> None:
    system = FakeSystem(env_file=existing_env())
    status, stdout, stderr = dry_run(system)
    assert (status, stderr) == (0, "")
    values = env_values(stdout)
    assert values["SWACTORY_TIME_ZONE"] == "kept-SWACTORY_TIME_ZONE"
    assert values["SWACTORY_LOG_DRIVER"] == "local"
    # Only what was missing is filled in.
    assert values["SWACTORY_WEB_PORT"] == "8387"
    # The image is always this checkout's, since re-running install.py is the upgrade.
    assert values["SWACTORY_IMAGE"] == f"ghcr.io/skissane/swactory:sha-{COMMIT}"
    # The admin user exists already, so there's no initial password to add.
    assert install.PASSWORD_KEY not in values


def test_dry_run_image_flags() -> None:
    image = f"ghcr.io/skissane/swactory:sha-{OLDER}"
    status, stdout, stderr = dry_run(FakeSystem(env_file=existing_env()), f"--image={image}")
    assert status == 0, stderr
    assert env_values(stdout)["SWACTORY_IMAGE"] == image
    status, stdout, stderr = dry_run(FakeSystem(env_file=existing_env()), "--build")
    assert status == 0, stderr
    assert env_values(stdout)["SWACTORY_IMAGE"] == f"swactory:local-{COMMIT}"


def test_dry_run_public_hosts() -> None:
    status, stdout, stderr = dry_run(
        FakeSystem(env_file=existing_env()), "--public-hosts= A.example.com, b.example.com"
    )
    assert status == 0, stderr
    values = env_values(stdout)
    assert values["SWACTORY_PUBLIC_HOSTS"] == "a.example.com,b.example.com"
    assert list(values)[-2:] == ["SWACTORY_PUBLIC_HOSTS", "SWACTORY_LOG_DRIVER"]

    env = existing_env() + "SWACTORY_PUBLIC_HOSTS=a.example.com\n"
    # Kept on upgrades.
    status, stdout, stderr = dry_run(FakeSystem(env_file=env))
    assert status == 0, stderr
    assert env_values(stdout)["SWACTORY_PUBLIC_HOSTS"] == "a.example.com"
    # Given empty, removed.
    status, stdout, stderr = dry_run(FakeSystem(env_file=env), "--public-hosts=")
    assert status == 0, stderr
    assert "SWACTORY_PUBLIC_HOSTS" not in env_values(stdout)

    status, stdout, stderr = dry_run(FakeSystem(env_file=env), "--public-hosts=https://a.example.com")
    assert status == 1
    assert "--public-hosts: https://a.example.com: not a hostname" in stderr


@pytest.mark.parametrize(
    ("system", "args", "message"),
    [
        (FakeSystem(failing=["docker version"]), [], "`docker version"),
        (FakeSystem(failing=["docker compose"]), [], "`docker compose version"),
    ],
)
def test_dry_run_errors(system: FakeSystem, args: list[str], message: str) -> None:
    status, stdout, stderr = dry_run(system, *args)
    assert (status, stdout) == (1, "")
    assert "install.py: error: " in stderr
    assert re.search(message, stderr), stderr


# --- The real System ----------------------------------------------------------------------------------------------


def test_system_run() -> None:
    system = install.System()
    assert system.run([sys.executable, "-c", "print('hello')"]) == "hello\n"
    with pytest.raises(install.InstallError, match="no-such-command: command not found"):
        system.run(["no-such-command"])
    with pytest.raises(install.InstallError, match="failed: oops"):
        system.run([sys.executable, "-c", "import sys; sys.exit('oops')"])
    with pytest.raises(install.InstallError, match="failed: exit status 3"):
        system.run([sys.executable, "-c", "import sys; sys.exit(3)"])
    with (
        mock.patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("x", 60)),
        pytest.raises(install.InstallError, match="took too long"),
    ):
        system.run(["sleep", "100"])


def test_system_files(tmp_path: Path) -> None:
    system = install.System()
    assert system.read_env_file(tmp_path / "missing.env") is None
    (tmp_path / "swactory.env").write_text("SWACTORY_WEB_PORT=8001\n")
    assert system.read_env_file(tmp_path / "swactory.env") == {"SWACTORY_WEB_PORT": "8001"}


def test_system_time_zone(tmp_path: Path) -> None:
    system = install.System()
    with mock.patch.object(os, "readlink", return_value="/usr/share/zoneinfo/Etc/UTC"):
        assert system.time_zone() == "Etc/UTC"
    timezone = tmp_path / "timezone"
    timezone.write_text("Etc/UTC\n")
    real_path = Path

    def fake_path(*parts: str) -> Path:
        return timezone if parts == ("/etc/timezone",) else real_path(*parts)

    with mock.patch.object(os, "readlink", side_effect=OSError), mock.patch.object(install, "Path", fake_path):
        assert system.time_zone() == "Etc/UTC"
        timezone.unlink()
        assert system.time_zone() is None


def test_system_prompts_and_warnings() -> None:
    system = install.System()
    stderr = io.StringIO()
    with mock.patch("builtins.input", return_value="y") as fake_input, contextlib.redirect_stderr(stderr):
        assert system.ask("Sure? ") == "y"
        system.warn("careful")
    fake_input.assert_called_once_with()
    assert stderr.getvalue() == "Sure? install.py: warning: careful\n"
    assert system.interactive() in (True, False)


def test_runs_on_the_hosts_python() -> None:
    """The script runs as a program, with no third-party imports."""
    script = Path(install.__file__)
    assert os.access(script, os.X_OK)
    result = subprocess.run([sys.executable, "-I", str(script), "--help"], capture_output=True, text=True, check=True)
    assert "--dry-run" in result.stdout


def test_build_env_knows_every_key() -> None:
    with (
        mock.patch.object(install, "ENV_KEYS", ("SWACTORY_UNKNOWN",)),
        pytest.raises(AssertionError, match="SWACTORY_UNKNOWN"),
    ):
        install.build_env(
            FakeSystem(),
            existing=None,
            public_hosts=None,
            cf_access_team=None,
            cf_access_aud=None,
            cf_worker_aud=None,
            cf_api_aud=None,
            cf_api_client_ids=None,
            admin_email=None,
            github_token=None,
            github_client_id=None,
            image="swactory:test",
            data_dir=Path("/var/opt/swactory/db"),
            upgrade_dir=Path("/var/opt/swactory/upgrade"),
        )


# --- Compose, the unit and the images -----------------------------------------------------------------------------

COMPOSE = (Path(__file__).resolve().parents[2] / "compose" / "compose.yaml").read_text()


def test_required_variables() -> None:
    assert install.required_variables("a: ${ONE:?set ONE}\nb: ${TWO:-x}\nc: ${THREE:?}\nd: $FOUR\n") == {"ONE", "THREE"}
    # install.py writes everything compose.yaml can't do without.
    assert install.required_variables(COMPOSE) <= set(install.ENV_KEYS)


def test_render_unit() -> None:
    unit = install.render_unit("/usr/bin/docker", install.Paths(), install.ENV_FILE)
    compose = "/usr/bin/docker compose --env-file /etc/opt/swactory/swactory.env -f /opt/swactory/compose.yaml"
    assert f"ExecStart={compose} up -d --remove-orphans\n" in unit
    assert f"ExecStop={compose} down\n" in unit
    for line in ("Type=oneshot", "RemainAfterExit=yes", "After=docker.service network-online.target"):
        assert f"\n{line}\n" in unit
    assert unit.endswith("[Install]\nWantedBy=multi-user.target\n")


def test_render_upgrade_script() -> None:
    script = install.render_upgrade_script(Path("/srv/swactory"))
    assert script.startswith("#!/bin/sh\n")
    assert 'exec /usr/bin/env python3 /srv/swactory/install/upgrade.py "$@"\n' in script
    quoted = install.render_upgrade_script(Path("/srv/my repo/swactory"))
    assert "exec /usr/bin/env python3 '/srv/my repo/swactory/install/upgrade.py' \"$@\"\n" in quoted


def test_render_upgrade_units() -> None:
    path_unit = install.render_upgrade_path(Path("/var/opt/swactory/upgrade/request"))
    assert "PathChanged=/var/opt/swactory/upgrade/request\n" in path_unit
    assert "Unit=swactory-upgrade.service\n" in path_unit
    assert path_unit.endswith("[Install]\nWantedBy=multi-user.target\n")

    service_unit = install.render_upgrade_service(
        Path("/var/opt/swactory/upgrade"),
        Path("/usr/local/sbin/swactory-upgrade"),
        Path("/srv/swactory"),
    )
    assert "Type=oneshot\n" in service_unit
    assert "TimeoutStartSec=30min\n" in service_unit
    assert (
        "ExecStart=/usr/bin/env python3 /srv/swactory/install/upgrade.py"
        " --service --upgrade-dir /var/opt/swactory/upgrade"
        " --upgrade-script /usr/local/sbin/swactory-upgrade\n" in service_unit
    )
    assert "[Install]" not in service_unit

    quoted = install.render_upgrade_service(
        Path("/var/my upgrade"),
        Path("/usr/local/sbin/my upgrade"),
        Path("/srv/my repo"),
    )
    assert (
        "ExecStart=/usr/bin/env python3 '/srv/my repo/install/upgrade.py'"
        " --service --upgrade-dir '/var/my upgrade'"
        " --upgrade-script '/usr/local/sbin/my upgrade'\n" in quoted
    )


def image_line(reference: str, created: str) -> str:
    repository, tag = reference.rsplit(":", 1)
    return json.dumps({"Repository": repository, "Tag": tag, "ID": "0123", "CreatedAt": f"{created} +0000 UTC"})


IMAGES = "\n".join(
    [
        image_line("ghcr.io/skissane/swactory:sha-5", "2026-11-29 10:00:00"),
        image_line("ghcr.io/skissane/swactory:latest", "2026-11-29 10:00:00"),
        image_line("swactory:local-4", "2026-11-28 10:00:00"),
        image_line("ghcr.io/skissane/swactory:sha-3", "2026-11-27 10:00:00"),
        image_line("ghcr.io/skissane/swactory:sha-2", "2026-11-26 10:00:00"),
        image_line("swactory:local-1", "2026-11-25 10:00:00"),
        image_line("swactory:latest", "2026-11-24 10:00:00"),
        image_line("python:3.14-slim", "2026-01-01 10:00:00"),
        "",
        json.dumps({"Repository": "<none>", "Tag": "<none>", "ID": "4567", "CreatedAt": "x"}),
        "",
    ]
)


def test_parse_images() -> None:
    images = install.parse_images(IMAGES)
    assert len(images) == 8
    assert images[0] == install.Image(
        "ghcr.io/skissane/swactory:sha-5", datetime.datetime(2026, 11, 29, 10, tzinfo=datetime.UTC)
    )


def test_images_to_prune() -> None:
    images = install.parse_images(IMAGES)
    # Only install.py's own images, and not the three newest of those.
    assert install.images_to_prune(images, "ghcr.io/skissane/swactory:sha-5") == [
        "ghcr.io/skissane/swactory:sha-2",
        "swactory:local-1",
    ]
    # Never the one in use, even when it's older (after a rollback).
    assert install.images_to_prune(reversed(images), "ghcr.io/skissane/swactory:sha-2") == ["swactory:local-1"]


# --- Installing, upgrading and uninstalling -----------------------------------------------------------------------


def paths(root: Path) -> install.Paths:
    return install.Paths(
        compose_dir=root / "opt",
        config_dir=root / "etc",
        state_dir=root / "var",
        unit_file=root / "systemd" / "swactory.service",
        upgrade_script=root / "sbin" / "swactory-upgrade",
    )


def make_release(where: install.Paths, commit: str = COMMIT) -> Path:
    """A release of ``commit``, as install.py copies it out of the image (but with an empty install/)."""
    release = where.releases_dir / commit
    (release / "compose").mkdir(parents=True, exist_ok=True)
    shutil.copy(REPO / "compose" / "compose.yaml", release / "compose")
    (release / "install").mkdir(exist_ok=True)
    return release.resolve()


def run_main(
    system: FakeSystem, where: install.Paths, *args: str, release: str | None = COMMIT
) -> tuple[int, str, str]:
    """Run install.py from ``release``'s release, or with None from this checkout."""
    stdout, stderr = io.StringIO(), io.StringIO()
    source = make_release(where, release) if release is not None else install.REPO_DIR
    with (
        mock.patch.object(install, "REPO_DIR", source),
        contextlib.redirect_stdout(stdout),
        contextlib.redirect_stderr(stderr),
    ):
        status = install.main(list(args), system, where)
    return status, stdout.getvalue(), stderr.getvalue()


def mode(path: Path) -> int:
    return path.stat().st_mode & 0o7777


def test_first_install(tmp_path: Path) -> None:
    where = paths(tmp_path)
    system = FakeSystem(files=True, images=IMAGES)
    status, stdout, stderr = run_main(system, where, "--public-hosts=swactory.example.com")
    assert status == 0, stderr
    image = f"ghcr.io/skissane/swactory:sha-{COMMIT}"

    assert where.compose_file.read_text() == COMPOSE
    assert mode(where.compose_file) == 0o644
    assert mode(where.env_file) == 0o600
    values = install.parse_env_file(where.env_file.read_text())
    assert values["SWACTORY_IMAGE"] == image
    assert values["SWACTORY_DATA_DIR"] == str(where.data_dir)
    assert values["SWACTORY_UPGRADE_DIR"] == str(where.upgrade_dir)
    password = values[install.PASSWORD_KEY]
    assert f"Admin user: admin\nInitial password: {password}\n" in stdout

    for directory in (where.data_dir, where.data_dir / "backups"):
        assert mode(directory) == 0o700
        assert (directory, 10001, 10001) in system.chowned
    assert mode(where.upgrade_dir) == 0o755
    request_file = where.upgrade_dir / "request"
    assert request_file.is_file()
    assert mode(request_file) == 0o660
    assert (request_file, 10001, 10001) in system.chowned
    assert where.unit_file.read_text() == install.render_unit("/usr/bin/docker", where, where.env_file)
    assert mode(where.unit_file) == 0o644
    assert where.current.readlink() == (where.releases_dir / COMMIT).resolve()
    assert where.upgrade_script.read_text() == install.render_upgrade_script(where.current)
    assert mode(where.upgrade_script) == 0o755
    assert where.upgrade_unit_file.read_text() == install.render_upgrade_service(
        where.upgrade_dir, where.upgrade_script, where.current
    )
    assert mode(where.upgrade_unit_file) == 0o644
    assert where.upgrade_path_file.read_text() == install.render_upgrade_path(request_file)
    assert mode(where.upgrade_path_file) == 0o644

    init_status_cmd = (
        f"{sys.executable} {where.current / 'install' / 'upgrade.py'} --init-status --upgrade-dir {where.upgrade_dir}"
    )
    assert system.commands[-12:] == [
        f"docker image inspect {image}",
        f"docker pull {image}",
        init_status_cmd.removeprefix("/usr/bin/"),
        "systemctl daemon-reload",
        "systemctl enable --quiet swactory",
        "systemctl is-active --quiet swactory-upgrade.path",
        "systemctl enable --now --quiet swactory-upgrade.path",
        "systemctl is-active --quiet swactory",
        "systemctl start swactory",
        "docker image ls --format {{json .}}",
        # The listing hasn't the new image in it, so it keeps three more.
        "docker image rm ghcr.io/skissane/swactory:sha-2",
        "docker image rm swactory:local-1",
    ]
    assert "Removed old image swactory:local-1" in stdout
    assert "Web UI: http://127.0.0.1:8387/" in stdout
    assert "Web UI: https://swactory.example.com/" in stdout
    assert f"Health check: sudo {where.current}/install/install.py --check" in stdout


def upgrade_env(where: install.Paths) -> str:
    values = {key: f"kept-{key}" for key in install.ENV_KEYS if key != "SWACTORY_TIME_ZONE"}
    values["SWACTORY_DATA_DIR"] = str(where.data_dir)
    values["SWACTORY_UPGRADE_DIR"] = str(where.upgrade_dir)
    values["SWACTORY_IMAGE"] = "ghcr.io/skissane/swactory:sha-old"
    values["SWACTORY_WEB_PORT"] = "8001"
    return install.render_env_file(values)


def test_upgrade(tmp_path: Path) -> None:
    where = paths(tmp_path)
    where.config_dir.mkdir()
    where.env_file.write_text(upgrade_env(where))
    image = f"ghcr.io/skissane/swactory:sha-{COMMIT}"
    system = FakeSystem(files=True, active=True, local_images=[image])
    status, stdout, stderr = run_main(system, where)
    assert status == 0, stderr

    values = install.parse_env_file(where.env_file.read_text())
    # The new image, and the value the newer compose.yaml needs, but nothing else changed.
    assert values["SWACTORY_IMAGE"] == image
    assert values["SWACTORY_TIME_ZONE"] == "Etc/UTC"
    assert values["SWACTORY_WEB_PORT"] == "8001"
    assert install.PASSWORD_KEY not in values
    assert "initial password" not in stdout
    # The image was here already, so it isn't pulled again.
    assert f"docker pull {image}" not in system.commands
    assert "systemctl restart swactory" in system.commands
    assert "http://127.0.0.1:8001/" in stdout

    # Running it again changes nothing; even rewriting the upgrade wrapper or upgrade units doesn't restart swactory.
    where.upgrade_script.write_text("#!/bin/sh\n# outdated\n")
    where.upgrade_unit_file.write_text("# outdated\n")
    where.upgrade_path_file.write_text("# outdated\n")
    system = FakeSystem(files=True, active=True, local_images=[image])
    status, stdout, stderr = run_main(system, where)
    assert status == 0, stderr
    assert where.upgrade_script.read_text() == install.render_upgrade_script(where.current)
    assert mode(where.upgrade_script) == 0o755
    assert "swactory is already running and up to date" in stdout
    assert "systemctl restart swactory-upgrade.path" in system.commands
    assert "systemctl restart swactory" not in system.commands
    assert "systemctl start swactory" not in system.commands
    assert "systemctl restart swactory-upgrade.service" not in system.commands


def test_install_with_build_needs_buildx(tmp_path: Path) -> None:
    where = paths(tmp_path)
    where.config_dir.mkdir()
    where.env_file.write_text(upgrade_env(where))
    system = FakeSystem(files=True, buildx=False)
    status, _, stderr = run_main(system, where, "--build", release=None)
    assert status == 1
    assert stderr == "install.py: error: docker buildx not found; install docker-buildx\n"
    assert not any(command.startswith("docker buildx build") for command in system.commands)
    assert not where.unit_file.exists()


def test_install_when_the_pull_fails(tmp_path: Path) -> None:
    where = paths(tmp_path)
    system = FakeSystem(files=True, failing=["docker pull"])
    status, _stdout, stderr = run_main(system, where)
    assert status == 1
    assert "use --build" in stderr
    # Nothing was written, besides the release run_main made.
    assert list(tmp_path.iterdir()) == [where.compose_dir]
    assert list(where.compose_dir.iterdir()) == [where.releases_dir]


def test_install_when_the_service_fails(tmp_path: Path) -> None:
    system = FakeSystem(files=True, failing=["systemctl start"])
    status, _stdout, stderr = run_main(system, paths(tmp_path))
    assert status == 1
    assert "See: journalctl -u swactory" in stderr


def test_install_when_an_old_image_is_in_use(tmp_path: Path) -> None:
    system = FakeSystem(files=True, images=IMAGES, failing=["docker image rm"])
    status, _stdout, stderr = run_main(system, paths(tmp_path))
    assert status == 0, stderr
    assert system.warnings == [
        f"can't remove old image {image}: `docker image rm {image}` failed"
        for image in ("ghcr.io/skissane/swactory:sha-2", "swactory:local-1")
    ]


def test_install_needs_everything_compose_needs(tmp_path: Path) -> None:
    system = FakeSystem(files=True)
    with mock.patch.object(install, "required_variables", return_value={"SWACTORY_NEW", "SWACTORY_IMAGE"}):
        status, _stdout, stderr = run_main(system, paths(tmp_path))
    assert status == 1
    assert "compose.yaml requires variables install.py doesn't set: SWACTORY_NEW" in stderr


def test_install_needs_the_compose_file(tmp_path: Path) -> None:
    where = paths(tmp_path)
    release = where.releases_dir / COMMIT
    release.mkdir(parents=True)
    with (
        mock.patch.object(install, "REPO_DIR", release.resolve()),
        contextlib.redirect_stdout(io.StringIO()),
        contextlib.redirect_stderr(io.StringIO()) as stderr_buffer,
    ):
        status = install.main([], FakeSystem(files=True), where)
    stderr = stderr_buffer.getvalue()
    assert status == 1
    assert "compose/compose.yaml not found" in stderr


def test_install_needs_docker_on_the_path(tmp_path: Path) -> None:
    system = FakeSystem(files=True)
    with mock.patch.object(system, "which", return_value=None):
        status, _stdout, stderr = run_main(system, paths(tmp_path))
    assert status == 1
    assert "docker: command not found" in stderr


def installed(tmp_path: Path) -> install.Paths:
    where = paths(tmp_path)
    for directory in (
        where.compose_dir,
        where.config_dir,
        where.data_dir,
        where.upgrade_dir,
        where.unit_file.parent,
        where.upgrade_script.parent,
    ):
        directory.mkdir(parents=True)
    where.compose_file.write_text(COMPOSE)
    where.env_file.write_text(upgrade_env(where))
    (where.data_dir / "swactory.sqlite3").write_text("")
    (where.upgrade_dir / "request").write_text("")
    where.unit_file.write_text("[Unit]\n")
    where.upgrade_unit_file.write_text("[Unit]\n")
    where.upgrade_path_file.write_text("[Path]\n")
    where.upgrade_script.write_text("#!/bin/sh\n")
    return where


def test_uninstall(tmp_path: Path) -> None:
    where = installed(tmp_path)
    where.current.symlink_to(make_release(where))
    system = FakeSystem(files=True)
    status, stdout, stderr = run_main(system, where, "--uninstall")
    assert status == 0, stderr
    assert system.commands == [
        "systemctl disable --now --quiet swactory-upgrade.path",
        "systemctl stop --quiet swactory-upgrade.service",
        "systemctl disable --now --quiet swactory",
        "systemctl daemon-reload",
    ]
    assert not where.unit_file.exists()
    assert not where.upgrade_unit_file.exists()
    assert not where.upgrade_path_file.exists()
    assert not where.compose_dir.exists()
    assert not where.upgrade_script.exists()
    assert f"Removed {where.upgrade_script}" in stdout
    assert where.env_file.exists()
    assert (where.data_dir / "swactory.sqlite3").exists()
    assert "(use --purge to remove them)" in stdout


def test_uninstall_without_the_unit(tmp_path: Path) -> None:
    where = installed(tmp_path)
    where.unit_file.unlink()
    where.upgrade_unit_file.unlink()
    where.upgrade_path_file.unlink()
    system = FakeSystem(files=True)
    status, _stdout, stderr = run_main(system, where, "--uninstall")
    assert status == 0, stderr
    assert system.commands == [
        f"docker compose --env-file {where.env_file} -f {where.compose_file} down",
    ]
    # And again, with nothing left to do.
    system = FakeSystem(files=True)
    assert run_main(system, where, "--uninstall")[0] == 0
    assert system.commands == []


def test_purge(tmp_path: Path) -> None:
    where = installed(tmp_path)
    system = FakeSystem(files=True, answers=["y"])
    status, stdout, stderr = run_main(system, where, "--uninstall", "--purge")
    assert status == 0, stderr
    assert "Delete the settings and database" in system.prompts[0]
    assert sorted(path.name for path in tmp_path.iterdir()) == ["sbin", "systemd"]
    assert f"Removed {where.state_dir}" in stdout


def test_purge_keeps_a_data_dir_elsewhere(tmp_path: Path) -> None:
    where = installed(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    elsewhere_upgrade = tmp_path / "elsewhere-upgrade"
    elsewhere_upgrade.mkdir()
    where.env_file.write_text(f"SWACTORY_DATA_DIR={elsewhere}\nSWACTORY_UPGRADE_DIR={elsewhere_upgrade}\n")
    system = FakeSystem(files=True)
    status, _stdout, stderr = run_main(system, where, "--uninstall", "--purge", "--yes")
    assert status == 0, stderr
    assert system.warnings == [
        f"not removing {elsewhere} (outside {where.state_dir})",
        f"not removing {elsewhere_upgrade} (outside {where.state_dir})",
    ]
    assert elsewhere.exists()
    assert elsewhere_upgrade.exists()


@pytest.mark.parametrize(
    ("system", "args", "message"),
    [
        (FakeSystem(interactive=False), ["--uninstall", "--purge"], "use --yes to confirm --purge"),
        (FakeSystem(answers=["n"]), ["--uninstall", "--purge"], "aborted"),
        (FakeSystem(), ["--purge"], "--purge requires --uninstall"),
        (FakeSystem(), ["--uninstall", "--dry-run"], "--dry-run can't be used with --uninstall"),
        (FakeSystem(root=False), [], "must be run as root"),
        (FakeSystem(root=False), ["--uninstall"], "must be run as root"),
    ],
)
def test_install_errors(tmp_path: Path, system: FakeSystem, args: list[str], message: str) -> None:
    where = installed(tmp_path)
    status, _stdout, stderr = run_main(system, where, *args)
    assert status == 1
    assert re.search(message, stderr), stderr
    assert where.env_file.exists()


def test_image_and_build_conflict() -> None:
    with contextlib.redirect_stderr(io.StringIO()), pytest.raises(SystemExit):
        install.parse_args(["--image=x", "--build"])


# --- The real System's files and commands -------------------------------------------------------------------------


def test_system_write_file(tmp_path: Path) -> None:
    system = install.System()
    path = tmp_path / "new" / "file"
    assert system.read_text(path) is None
    assert system.write_file(path, "one\n", 0o600) is True
    assert (path.read_text(), mode(path)) == ("one\n", 0o600)
    assert system.write_file(path, "one\n", 0o600) is False
    assert system.write_file(path, "one\n", 0o644) is True
    assert mode(path) == 0o644
    assert system.write_file(path, "two\n", 0o644) is True
    assert system.read_text(path) == "two\n"
    assert [child.name for child in path.parent.iterdir()] == ["file"]


def test_system_directories(tmp_path: Path) -> None:
    system = install.System()
    directory = tmp_path / "a" / "b"
    with mock.patch.object(os, "chown") as chown:
        system.make_dir(directory, 0o2770, owner=(10001, 10001))
    chown.assert_called_once_with(directory, 10001, 10001)
    assert mode(directory) == 0o2770
    system.make_dir(directory, 0o755)
    assert mode(directory) == 0o755
    file = directory / "file"
    file.write_text("")
    assert system.exists(file)
    assert system.remove(file) is True
    assert system.remove(file) is False
    assert system.remove(tmp_path / "a") is True
    assert not system.exists(tmp_path / "a")


def test_system_ensure_file(tmp_path: Path) -> None:
    system = install.System()
    request = tmp_path / "upgrade" / "request"
    uid, gid = os.getuid(), os.getgid()
    with mock.patch.object(os, "chown") as chown:
        system.ensure_file(request, 0o660, owner=(10001, 10001))
    assert request.is_file()
    assert mode(request) == 0o660
    chown.assert_called_once_with(request, 10001, 10001)

    # Already matching owner and mode -> no chown and no chmod.
    with mock.patch.object(os, "chown") as chown, mock.patch.object(os, "chmod") as chmod:
        system.ensure_file(request, 0o660, owner=(uid, gid))
    chown.assert_not_called()
    chmod.assert_not_called()

    # Different mode -> chmod runs, content is preserved.
    request.write_text("keep")
    request.chmod(0o600)
    with mock.patch.object(os, "chown") as chown:
        system.ensure_file(request, 0o660, owner=(uid, gid))
    chown.assert_not_called()
    assert mode(request) == 0o660
    assert request.read_text() == "keep"


def test_system_commands() -> None:
    system = install.System()
    assert system.succeeds([sys.executable, "-c", ""]) is True
    assert system.succeeds([sys.executable, "-c", "import sys; sys.exit(1)"]) is False
    assert system.succeeds(["no-such-command"]) is False
    assert system.which("no-such-command") is None
    assert system.is_root() == (os.geteuid() == 0)
    with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
        assert system.run(["true"], show_output=True) == ""
    run.assert_called_once_with(["true"], capture_output=False, text=True, timeout=60)
    stdout = io.StringIO()
    with contextlib.redirect_stdout(stdout):
        system.say("hello")
    assert stdout.getvalue() == "hello\n"


def test_head_commit_trusts_a_checkout_owned_by_another_user(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # As root without sudo, git sees the checkout as someone else's; this makes git treat any repository that way.
    env = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, env={**os.environ, **env})
    subprocess.run(
        ["git", "-C", str(tmp_path), "commit", "-q", "--allow-empty", "-m", "x"],
        check=True,
        env={
            **os.environ,
            **env,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        },
    )
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
    with pytest.raises(install.InstallError, match="dubious ownership"):
        install.System().run(["git", "-C", str(tmp_path), "rev-parse", "HEAD"])
    assert re.fullmatch("[0-9a-f]{40}", install.head_commit(install.System(), tmp_path))


def test_github_token(tmp_path: Path) -> None:
    where = paths(tmp_path)
    system = FakeSystem(files=True, images=IMAGES)
    for args in (["--github-token=test-token"], [], ["--github-token="]):
        status, stdout, stderr = run_main(system, where, "--yes", *args)
        assert status == 0, stderr
        values = install.parse_env_file(where.env_file.read_text())
        assert values.get("SWACTORY_GITHUB_TOKEN") == (None if args == ["--github-token="] else "test-token")
        assert "test-token" not in stdout + stderr
    status, stdout, stderr = dry_run(FakeSystem(env_file=existing_env()), "--github-token=test-token")
    assert status == 0
    assert "test-token" not in stdout + stderr


def test_github_client_id(tmp_path: Path) -> None:
    where = paths(tmp_path)
    system = FakeSystem(files=True, images=IMAGES)
    for args in (["--github-client-id=Ov23liExample"], [], ["--github-client-id="]):
        status, stdout, stderr = run_main(system, where, "--yes", *args)
        assert status == 0, stderr
        values = install.parse_env_file(where.env_file.read_text())
        expected = None if args == ["--github-client-id="] else "Ov23liExample"
        assert values.get("SWACTORY_GITHUB_CLIENT_ID") == expected
        assert "Ov23liExample" not in stdout + stderr
    status, stdout, stderr = dry_run(FakeSystem(env_file=existing_env()), "--github-client-id=Ov23liExample")
    assert status == 0
    assert "Ov23liExample" not in stdout + stderr
    assert env_values(stdout)["SWACTORY_GITHUB_CLIENT_ID"] == "<redacted>"


def test_parse_github_client_id() -> None:
    assert install.parse_github_client_id(" Ov23li.ab-c_1 ") == "Ov23li.ab-c_1"
    assert not install.parse_github_client_id("")
    with pytest.raises(install.InstallError, match="invalid client ID format"):
        install.parse_github_client_id("a=b")


def test_dry_run_cf_access() -> None:
    args = ("--cf-access-team=Team.cloudflareaccess.com", "--cf-access-aud=abc123", "--cf-worker-aud=def456")
    status, stdout, stderr = dry_run(FakeSystem(env_file=existing_env()), *args)
    assert status == 0, stderr
    values = env_values(stdout)
    assert values["SWACTORY_CF_ACCESS_TEAM_DOMAIN"] == "https://team.cloudflareaccess.com"
    assert values["SWACTORY_CF_ACCESS_AUD"] == "abc123"
    assert values["SWACTORY_CF_WORKER_AUD"] == "def456"
    env = (
        existing_env()
        + "SWACTORY_CF_ACCESS_TEAM_DOMAIN=https://team.cloudflareaccess.com\nSWACTORY_CF_ACCESS_AUD=abc123\n"
    )
    # Kept on upgrades, and removed when given empty.
    status, stdout, stderr = dry_run(FakeSystem(env_file=env))
    assert env_values(stdout)["SWACTORY_CF_ACCESS_AUD"] == "abc123"
    status, stdout, stderr = dry_run(FakeSystem(env_file=env), "--cf-access-team=", "--cf-access-aud=")
    assert status == 0, stderr
    assert "SWACTORY_CF_ACCESS_TEAM_DOMAIN" not in env_values(stdout)
    assert "SWACTORY_CF_ACCESS_AUD" not in env_values(stdout)


def test_parse_cf_access() -> None:
    assert install.parse_cf_access_team("https://team.cloudflareaccess.com/") == "https://team.cloudflareaccess.com"
    assert not install.parse_cf_access_team(" ")
    with pytest.raises(install.InstallError, match="not a Cloudflare Access team domain"):
        install.parse_cf_access_team("http://team.cloudflareaccess.com")
    assert install.parse_cf_access_aud(" abc ") == "abc"
    with pytest.raises(install.InstallError, match="whitespace"):
        install.parse_cf_access_aud("a b")
    assert install.parse_cf_worker_aud(" def ") == "def"
    with pytest.raises(install.InstallError, match="--cf-worker-aud: a b: must not contain whitespace"):
        install.parse_cf_worker_aud("a b")


def test_dry_run_cf_api() -> None:
    args = ("--cf-api-aud=abc123", "--cf-api-client-ids= one.access, ,two.access ")
    status, stdout, stderr = dry_run(FakeSystem(env_file=existing_env()), *args)
    assert status == 0, stderr
    values = env_values(stdout)
    assert values["SWACTORY_CF_API_AUD"] == "abc123"
    assert values["SWACTORY_CF_API_CLIENT_IDS"] == "one.access,two.access"
    env = existing_env() + "SWACTORY_CF_API_AUD=abc123\nSWACTORY_CF_API_CLIENT_IDS=one.access\n"
    # Kept on upgrades, and removed when given empty.
    status, stdout, stderr = dry_run(FakeSystem(env_file=env))
    assert env_values(stdout)["SWACTORY_CF_API_CLIENT_IDS"] == "one.access"
    status, stdout, stderr = dry_run(FakeSystem(env_file=env), "--cf-api-aud=", "--cf-api-client-ids=")
    assert status == 0, stderr
    assert "SWACTORY_CF_API_AUD" not in env_values(stdout)
    assert "SWACTORY_CF_API_CLIENT_IDS" not in env_values(stdout)


def test_parse_cf_api() -> None:
    assert install.parse_cf_api_aud(" abc ") == "abc"
    with pytest.raises(install.InstallError, match="--cf-api-aud: a b: must not contain whitespace"):
        install.parse_cf_api_aud("a b")
    assert not install.parse_cf_api_client_ids(" , ")
    with pytest.raises(install.InstallError, match="--cf-api-client-ids: a=b: not a client ID"):
        install.parse_cf_api_client_ids("one.access,a=b")


def test_dry_run_admin_email() -> None:
    status, stdout, stderr = dry_run(FakeSystem(env_file=existing_env()), "--admin-email= you@example.com ")
    assert status == 0, stderr
    assert env_values(stdout)["SWACTORY_ADMIN_EMAIL"] == "you@example.com"
    status, stdout, stderr = dry_run(FakeSystem(env_file=existing_env()), "--admin-email=you")
    assert status == 1
    assert "not an email address" in stderr


def test_parse_github_token() -> None:
    assert install.parse_github_token(" abc_DEF-123 ") == "abc_DEF-123"
    assert not install.parse_github_token("")
    with pytest.raises(install.InstallError, match="invalid token format"):
        install.parse_github_token("bad token")
