import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any, override

import pytest
from django.contrib.auth.models import User
from pytest_django.live_server_helper import LiveServer

from swactory.core import jobs, worker_tokens
from swactory.core.models import Job, LogLine, Worker
from swactory.protocol import WorkerSettings
from swactory.worker import process, upgrade
from swactory.worker.client import CallError, Controller, Ending, Line
from swactory.worker.main import _UpgradeState, check_settings, work
from swactory.worker.repoutils import EnvironmentCache, PreparedRepoutils, PrepareError
from swactory.worker.runner import Runner, Settings, Stop, Timing
from swactory.worker.store import Store, StoredJob

# So that they can submit jobs for owner/repo.
pytestmark = pytest.mark.usefixtures("portfolio")

FAKE = [sys.executable, str(Path(__file__).with_name("fake_repoutils.py"))]
FAST = Timing(step=0.02, keepalive=0.05, claim=0.05, max_backoff=0.05, interrupt=10, farewell=0.2)
ISSUE = "https://github.com/owner/repo/issues/7"

type Start = Callable[..., Stop]


class Switchable(Controller):
    """A controller that can seem to be down."""

    down = False

    @override
    def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        if self.down:
            raise CallError("It's down.")
        return super()._post(path, body)


def wait_for(condition: Callable[[], object], seconds: float = 20) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "It took too long."
        time.sleep(0.02)


@pytest.fixture
def token(transactional_db: None) -> str:
    return worker_tokens.issue(Worker.objects.create(name="mac"))


@pytest.fixture
def controller(live_server: LiveServer, token: str) -> Switchable:
    # As an installed worker does, so that the controller holds back its jobs while it upgrades.
    return Switchable(live_server.url, token, version={"upgrades": True})


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    store = Store(tmp_path / "state")
    yield store
    store.close()


@pytest.fixture
def start(controller: Controller, store: Store, tmp_path: Path) -> Iterator[Start]:
    """Starts a worker in a thread, and stops it at the end of the test."""
    running: list[tuple[Stop, threading.Thread]] = []

    def call(
        repoutils: Sequence[str] = FAKE,
        timing: Timing = FAST,
        isolate: bool = True,
        slots: int = 1,
        *,
        repoutils_cache: EnvironmentCache | None = None,
        check: Callable[[WorkerSettings], str | None] = check_settings,
        upgrade_state: _UpgradeState | None = None,
        launch_upgrade: Callable[[str, Path], subprocess.Popen[bytes] | None] = upgrade.start_upgrade,
    ) -> Stop:
        Worker.objects.filter(name="mac").update(max_jobs=slots, isolate=isolate)
        cache = repoutils_cache or EnvironmentCache(tmp_path / "cache", repoutils)
        settings = Settings(repoutils, isolate, cache, timing)
        stop = Stop()
        thread = threading.Thread(
            target=work,
            args=(controller, store, settings, stop),
            kwargs={"check": check, "upgrade_state": upgrade_state, "launch_upgrade": launch_upgrade},
        )
        thread.start()
        running.append((stop, thread))
        return stop

    yield call
    for stop, thread in running:
        stop.request()
        thread.join(20)
        assert not thread.is_alive()


def submit(model: str = "", effort: str = "") -> Job:
    user, _ = User.objects.get_or_create(username="simon")
    return jobs.submit(command="plan-issue", url=ISSUE, harness="agy", requested_by=user, model=model, effort=effort)


def status(job: Job) -> str:
    job.refresh_from_db()
    return job.status


def log(job: Job) -> list[str]:
    return list(LogLine.objects.filter(job=job).order_by("sequence").values_list("text", flat=True))


def test_success(start: Start, store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(process.TOKEN_VARIABLE, "secret")
    monkeypatch.setenv(process.CF_ACCESS_CLIENT_SECRET_VARIABLE, "secret")
    job = submit("m", effort="high")
    start()
    wait_for(lambda: status(job) == "succeeded")
    assert job.exit_code == 0
    assert json.loads(job.result) == {
        "args": ["plan-issue", ISSUE, "--harness=agy", "--isolate", "--model=m", "--effort=high"],
        "token": False,
        "stdin": "",
    }
    assert log(job) == ["Starting é"]
    wait_for(lambda: store.jobs() == [])


def test_failure(start: Start) -> None:
    job = submit("fail")
    start()
    wait_for(lambda: status(job) == "failed")
    assert job.exit_code == 3
    assert log(job) == ["Starting é", "Failed"]


def test_cancelling(start: Start) -> None:
    job = submit("wait")
    start()
    wait_for(lambda: log(job))
    assert status(job) == "running"
    jobs.cancel(job.pk)
    wait_for(lambda: status(job) == "cancelled")
    assert job.exit_code == 130
    assert log(job) == ["Starting é", "swactory: Stopping, as someone cancelled the job.", "Cleaned up"]


def test_a_command_that_ignores_the_interrupt_is_killed(start: Start) -> None:
    job = submit("stubborn")
    start(timing=FAST._replace(interrupt=0.1))
    wait_for(lambda: "Ignoring" in log(job))
    jobs.cancel(job.pk)
    wait_for(lambda: status(job) == "cancelled")
    assert job.exit_code == -signal.SIGKILL
    assert "killing it" in log(job)[-1]


def test_long_output(start: Start) -> None:
    job = submit("long")
    start()
    wait_for(lambda: status(job) == "succeeded")
    assert log(job) == ["Starting é", "x" * 4_000, "x" * 1_000, "\ufffd"]
    assert len(job.result) == 200_000
    assert job.result.endswith("[The rest is cut off.]")


def test_many_lines(start: Start) -> None:
    job = submit("many")
    start()
    wait_for(lambda: status(job) == "succeeded")
    assert log(job) == ["Starting é", *map(str, range(1_200))]


def test_something_left_running_is_killed(start: Start, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(process, "_OUTPUT_GRACE", 0.2)
    job = submit("leak")
    start()
    wait_for(lambda: status(job) == "succeeded")
    assert json.loads(job.result)["args"]


def test_an_outage(start: Start, controller: Switchable, store: Store) -> None:
    controller.down = True
    job = submit("many")
    start()
    time.sleep(0.2)
    controller.down = False
    wait_for(lambda: status(job) == "running")
    controller.down = True
    # The controller marks the job running before the worker has stored it.
    wait_for(lambda: (stored := store.jobs()) and stored[0].ended)
    assert status(job) == "running"
    controller.down = False
    wait_for(lambda: status(job) == "succeeded")
    assert len(log(job)) == 1_201
    assert job.result


def test_stopping_the_worker(start: Start, store: Store) -> None:
    job = submit("wait")
    stop = start()
    wait_for(lambda: log(job))
    stop.request()
    wait_for(lambda: status(job) == "failed")
    assert log(job)[1:] == ["swactory: Stopping, as the worker is stopping.", "Cleaned up"]
    wait_for(lambda: store.jobs() == [])


def test_stopping_during_an_outage_keeps_the_rest(start: Start, controller: Switchable, store: Store) -> None:
    job = submit("wait")
    stop = start()
    wait_for(lambda: log(job))
    controller.down = True
    stop.request()
    wait_for(lambda: store.jobs()[0].ended)
    time.sleep(0.5)
    controller.down = False
    assert status(job) == "running"
    start()
    wait_for(lambda: status(job) == "failed")
    assert log(job)[-1] == "Cleaned up"


def test_a_job_that_the_controller_gave_up_on(start: Start, store: Store) -> None:
    job = submit("wait")
    start()
    wait_for(lambda: log(job))
    Job.objects.filter(pk=job.pk).update(lease="another")
    wait_for(lambda: store.jobs() == [])
    assert status(job) == "running"
    # The worker is free for the next one.
    after = submit()
    wait_for(lambda: status(after) == "succeeded")


def test_two_jobs_at_once(start: Start) -> None:
    both = [submit("wait"), submit("wait")]
    start(slots=2)
    wait_for(lambda: all(status(job) == "running" for job in both))


def test_a_claim_with_a_used_lease(start: Start, controller: Controller, store: Store) -> None:
    first, second = submit(), submit()
    lease = store.next_lease()
    assert store.next_lease() == lease
    assert controller.claim(lease).job
    controller.update(first.pk, lease, [], Ending(0, ""))
    start()
    wait_for(lambda: status(second) == "succeeded")


def test_a_restart_after_a_crash(live_server: LiveServer, token: str, tmp_path: Path) -> None:
    """The worker runs as its owner runs it, from a shell's background job, which ignores SIGINT."""
    Worker.objects.filter(name="mac").update(isolate=False)
    job = submit("wait")
    args = ["--controller", live_server.url]
    args += ["--directory", str(tmp_path / "state"), "--repoutils", " ".join(FAKE)]
    code = "import signal; signal.signal(signal.SIGINT, signal.SIG_IGN); "
    code += "from swactory.cli import main; raise SystemExit(main())"

    def run() -> subprocess.Popen[bytes]:
        return subprocess.Popen(
            [sys.executable, "-c", code, "worker", *args], env={**os.environ, process.TOKEN_VARIABLE: token}
        )

    with run() as crashed:
        wait_for(lambda: log(job))
        crashed.kill()
    assert status(job) == "running"
    with run() as restarted:
        wait_for(lambda: status(job) == "failed")
        assert log(job)[-1] == "swactory: The worker restarted, which ended this job."
        after = submit("wait")
        wait_for(lambda: log(after))
        restarted.send_signal(signal.SIGTERM)
        assert restarted.wait(20) == 0
    assert status(after) == "failed"
    assert log(after)[-1] == "Cleaned up"


@pytest.fixture
def worker_settings(tmp_path: Path) -> Settings:
    return Settings(FAKE, True, EnvironmentCache(tmp_path / "cache", FAKE), FAST)


@pytest.mark.parametrize("model", ["wait", "stubborn"])
def test_resuming_stops_what_was_left_running(
    controller: Controller, store: Store, model: str, worker_settings: Settings
) -> None:
    job = submit(model)
    claimed = controller.claim(lease := store.next_lease()).job
    assert claimed is not None
    store.add_job(job.pk, lease)
    worker_settings = worker_settings._replace(timing=FAST._replace(interrupt=0.5))
    seen: list[str] = []
    left = process.Command(process.build_command(FAKE, claimed, isolate=True), seen.append)
    wait_for(lambda: len(seen) == (2 if model == "stubborn" else 1))
    store.set_process(job.pk, left.identity)
    Runner(controller, store, worker_settings, Stop(), store.jobs()[0]).resume()
    left.finish()
    assert left.poll() == (130 if model == "wait" else -signal.SIGKILL)
    assert status(job) == "failed"


def test_resuming_a_job_that_never_started(controller: Controller, store: Store, worker_settings: Settings) -> None:
    job = submit()
    lease = store.next_lease()
    assert controller.claim(lease).job
    store.add_job(job.pk, lease)
    Runner(controller, store, worker_settings, Stop(), store.jobs()[0]).resume()
    assert status(job) == "failed"
    assert log(job) == ["swactory: The worker restarted, which ended this job."]


def test_a_job_that_the_worker_refuses(controller: Controller, store: Store, worker_settings: Settings) -> None:
    job = submit()
    lease = store.next_lease()
    claimed = controller.claim(lease).job
    assert claimed is not None
    store.add_job(job.pk, lease)
    changed = {**claimed, "command": "tidy"}
    Runner(controller, store, worker_settings, Stop(), StoredJob(job.pk, lease, None, ended=False)).run(changed)
    assert status(job) == "failed"
    assert log(job) == ["swactory: This worker doesn't run tidy."]


def test_a_worker_that_fails_stops_the_command(
    controller: Controller, store: Store, monkeypatch: pytest.MonkeyPatch, worker_settings: Settings
) -> None:
    job = submit("wait")
    lease = store.next_lease()
    claimed = controller.claim(lease).job
    assert claimed is not None
    store.add_job(job.pk, lease)
    runner = Runner(controller, store, worker_settings, Stop(), store.jobs()[0])

    def fail(job_id: int) -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr(store, "batch", fail)
    with pytest.raises(OSError, match="No space"):
        runner.run(claimed)
    left = store.jobs()[0].process
    assert left is not None
    assert not process.is_running(left)


def test_repoutils_missing(start: Start) -> None:
    job = submit()
    start(repoutils=["/nowhere/repoutils"])
    wait_for(lambda: status(job) == "failed")
    assert "No such file" in log(job)[0]


PULL = "https://github.com/owner/repo/pull/9"


def job_fields(**fields: Any) -> dict[str, Any]:
    default = {"command": "plan-issue", "url": ISSUE, "harness": "claude", "model": "", "effort": ""}
    return {**default, "plan": False, "review": False, **fields}


@pytest.mark.parametrize(
    ("fields", "isolate", "expected"),
    [
        # plan-issue has no --on-host.
        ({}, False, ["plan-issue", ISSUE, "--harness=claude"]),
        ({"command": "review-pr", "url": PULL}, False, ["review-pr", PULL, "--harness=claude", "--on-host"]),
        (
            {"command": "implement-issue", "plan": True, "review": True, "model": "--on-host"},
            True,
            ["implement-issue", ISSUE, "--harness=claude", "--isolate", "--model=--on-host", "--plan", "--review"],
        ),
    ],
)
def test_build_command(fields: dict[str, Any], isolate: bool, expected: list[str]) -> None:
    args = process.build_command(["repoutils"], job_fields(**fields), isolate=isolate)
    assert args == ["repoutils", *expected]


@pytest.mark.parametrize(
    "fields",
    [
        {"command": "tidy"},
        {"command": "review-pr"},
        {"url": "--help"},
        {"url": PULL},
    ],
)
def test_build_command_refuses(fields: dict[str, Any]) -> None:
    with pytest.raises(process.JobError):
        process.build_command(["repoutils"], job_fields(**fields), isolate=True)


def test_start_time(monkeypatch: pytest.MonkeyPatch) -> None:
    assert process.start_time(os.getpid())
    with subprocess.Popen(["true"]) as ended:
        # It's a zombie until something waits for it.
        wait_for(lambda: process.start_time(ended.pid) == "")

    def no_ps(*args: object, **kwargs: object) -> None:
        raise FileNotFoundError

    monkeypatch.setattr(subprocess, "run", no_ps)
    assert process.start_time(os.getpid()) == ""


def test_a_batch_stays_small(store: Store) -> None:
    store.add_job(1, "lease")
    for _ in range(60):
        store.add_line(1, "2026-01-01T00:00:00+00:00", "x" * 4_000)
    store.end_job(1, Ending(0, "done"))
    first = store.batch(1)
    assert (len(first.lines), first.ending) == (50, None)
    store.confirm(1, first)
    second = store.batch(1)
    assert second.lines[0] == Line(50, "2026-01-01T00:00:00+00:00", "x" * 4_000)
    assert (len(second.lines), second.ending) == (10, Ending(0, "done"))


def test_a_failed_write_changes_nothing(store: Store) -> None:
    store.add_job(1, "lease")
    lease = store.next_lease()
    with pytest.raises(sqlite3.IntegrityError):
        store.add_job(1, lease)
    assert store.next_lease() == lease


def test_store_migrates_existing_database(tmp_path: Path) -> None:
    state_dir = tmp_path / "legacy"
    state_dir.mkdir()
    db = sqlite3.connect(state_dir / "worker.sqlite3")
    db.executescript(
        """
        CREATE TABLE claim (lease TEXT NOT NULL);
        CREATE TABLE job (
            id INTEGER PRIMARY KEY,
            lease TEXT NOT NULL,
            next_sequence INTEGER NOT NULL DEFAULT 0,
            pid INTEGER,
            pid_started TEXT,
            exit_code INTEGER,
            result TEXT
        );
        CREATE TABLE line (
            job_id INTEGER NOT NULL REFERENCES job (id) ON DELETE CASCADE,
            sequence INTEGER NOT NULL,
            time TEXT NOT NULL,
            text TEXT NOT NULL,
            PRIMARY KEY (job_id, sequence)
        );
        INSERT INTO job (id, lease) VALUES (42, 'old-lease');
        """
    )
    db.close()
    store = Store(state_dir)
    try:
        assert store.jobs() == [StoredJob(42, "old-lease", None, ended=False)]
        store.set_repoutils_resolved(42, "0.7.0")
        batch = store.batch(42)
        assert batch.repoutils_resolved == "0.7.0"
        store.confirm(42, batch)
        assert store.batch(42).repoutils_resolved is None
    finally:
        store.close()


def test_latest_main(start: Start, monkeypatch: pytest.MonkeyPatch) -> None:
    sha = "a" * 40

    def prepare(self: EnvironmentCache, source: str, ref: str, *_args: object) -> PreparedRepoutils:
        assert (source, ref) == ("main", "")
        return PreparedRepoutils(list(FAKE), sha)

    monkeypatch.setattr(EnvironmentCache, "prepare", prepare)
    user = User.objects.create(username="staff", is_staff=True)
    job = jobs.submit(command="plan-issue", url=ISSUE, harness="agy", requested_by=user, repoutils_source="main")
    start()
    wait_for(lambda: status(job) == "succeeded")
    assert job.repoutils_resolved == sha


def _custom_job(model: str = "") -> Job:
    user, _ = User.objects.get_or_create(username="staff", defaults={"is_staff": True})
    return jobs.submit(
        command="plan-issue",
        url=ISSUE,
        harness="agy",
        requested_by=user,
        model=model,
        repoutils_source="version",
        repoutils_ref="0.9.0",
    )


def test_repoutils_resolved_is_reported_and_retried_on_outage(
    start: Start, controller: Switchable, store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = EnvironmentCache(tmp_path / "cache", FAKE)

    def prepare(*_args: object) -> PreparedRepoutils:
        # The controller goes down once it has given out the job, before the worker can say what it resolved.
        controller.down = True
        return PreparedRepoutils(list(FAKE), "0.9.0")

    monkeypatch.setattr(cache, "prepare", prepare)
    job = _custom_job("wait")

    def resolved() -> str:
        job.refresh_from_db()
        return job.repoutils_resolved

    start(repoutils_cache=cache)
    wait_for(lambda: store.jobs() and store.batch(job.pk).repoutils_resolved == "0.9.0")
    time.sleep(0.2)
    assert resolved() == ""
    assert store.batch(job.pk).repoutils_resolved == "0.9.0"
    controller.down = False
    wait_for(lambda: resolved() == "0.9.0")
    wait_for(lambda: store.batch(job.pk).repoutils_resolved is None)
    jobs.cancel(job.pk)
    wait_for(lambda: status(job) == "cancelled")
    assert job.repoutils_resolved == "0.9.0"


def test_the_bundled_version_is_reported(start: Start, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = EnvironmentCache(tmp_path / "cache", FAKE)
    monkeypatch.setattr(cache, "_detect_bundled_version", lambda: "0.7.3")
    job = submit()
    start(repoutils_cache=cache)
    wait_for(lambda: status(job) == "succeeded")
    assert job.repoutils_resolved == "0.7.3"


def test_a_failure_to_prepare_fails_the_job(start: Start, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = EnvironmentCache(tmp_path / "cache", FAKE)

    def prepare(*_args: object) -> PreparedRepoutils:
        raise PrepareError("uv exited with status 2.")

    monkeypatch.setattr(cache, "prepare", prepare)
    job = _custom_job()
    start(repoutils_cache=cache)
    wait_for(lambda: status(job) == "failed")
    assert log(job) == ["swactory: uv exited with status 2."]
    assert job.repoutils_resolved == ""


def test_cancelling_while_preparing(start: Start, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = EnvironmentCache(tmp_path / "cache", FAKE)
    released: list[bool] = []

    def prepare(_source: str, _ref: str, on_line: Callable[[str], None], should_stop: Callable[[], bool]) -> Any:
        on_line("Preparing")
        # The worker keeps talking to the controller meanwhile, which is how it learns of the cancel.
        while not should_stop():
            time.sleep(0.01)
        return PreparedRepoutils(list(FAKE), "0.9.0", release=lambda: released.append(True))

    monkeypatch.setattr(cache, "prepare", prepare)
    job = _custom_job()
    start(repoutils_cache=cache)
    wait_for(lambda: log(job) == ["Preparing"])
    jobs.cancel(job.pk)
    wait_for(lambda: status(job) == "cancelled")
    wait_for(lambda: len(log(job)) == 2)
    assert log(job)[1] == "swactory: Stopping, as someone cancelled the job."
    assert released == [True]


def test_lowering_max_jobs_keeps_running_jobs_and_raising_claims_more(start: Start) -> None:
    first, second = submit("wait"), submit("wait")
    start(slots=2)
    wait_for(lambda: status(first) == "running" and status(second) == "running")
    Worker.objects.filter(name="mac").update(max_jobs=1)
    third = submit("wait")
    time.sleep(0.2)
    # Neither running job was stopped, and the third waits until running count drops below 1.
    assert (status(first), status(second), status(third)) == ("running", "running", "queued")
    jobs.cancel(first.pk)
    wait_for(lambda: status(first) == "cancelled")
    time.sleep(0.2)
    assert (status(second), status(third)) == ("running", "queued")
    # Raising max_jobs while at capacity is picked up via heartbeat without waiting for second to finish.
    Worker.objects.filter(name="mac").update(max_jobs=2)
    wait_for(lambda: status(third) == "running")


def test_changing_isolate_applies_to_later_claims(start: Start, store: Store) -> None:
    first = submit()
    start(isolate=True)
    wait_for(lambda: status(first) == "succeeded")
    assert "--isolate" in json.loads(first.result)["args"]
    assert store.get_settings() == WorkerSettings(1, True)

    Worker.objects.filter(name="mac").update(isolate=False)
    second = submit()
    wait_for(lambda: status(second) == "succeeded")
    assert "--isolate" not in json.loads(second.result)["args"]
    assert store.get_settings() == WorkerSettings(1, False)


def test_refused_settings_reported_and_recovered(start: Start) -> None:
    job = submit()

    def intel_mac(s: WorkerSettings) -> str | None:
        return check_settings(s, system="darwin", machine="x86_64")

    start(isolate=True, check=intel_mac)
    wait_for(lambda: Worker.objects.get(name="mac").settings_error)
    assert "Apple silicon" in Worker.objects.get(name="mac").settings_error
    assert status(job) == "queued"

    Worker.objects.filter(name="mac").update(isolate=False)
    wait_for(lambda: status(job) == "succeeded")
    assert Worker.objects.get(name="mac").settings_error == ""
    assert "--isolate" not in json.loads(job.result)["args"]


def test_cached_settings_survive_restart(tmp_path: Path) -> None:
    state_dir = tmp_path / "cached"
    store = Store(state_dir)
    try:
        assert store.get_settings() is None
        store.set_settings(WorkerSettings(3, False))
        assert store.get_settings() == WorkerSettings(3, False)
        store.set_settings(WorkerSettings(2, True))
    finally:
        store.close()
    reopened = Store(state_dir)
    try:
        assert reopened.get_settings() == WorkerSettings(2, True)
    finally:
        reopened.close()


def test_upgrade_drains_running_job_and_launches_once(start: Start, tmp_path: Path) -> None:
    old_sha = "a" * 40
    target_sha = "b" * 40
    state_dir = tmp_path / "state"
    launched: list[tuple[str, Path]] = []

    def fake_launch(target: str, directory: Path) -> None:
        launched.append((target, directory))

    first = submit("wait")
    upg = _UpgradeState(old_sha, state_dir)
    start(slots=2, upgrade_state=upg, launch_upgrade=fake_launch)
    wait_for(lambda: status(first) == "running")

    # Request upgrade while first is running; submit a second job that must stay queued.
    Worker.objects.filter(name="mac").update(upgrade_target_sha=target_sha)
    second = submit()
    wait_for(lambda: upg.pending_target == target_sha)
    time.sleep(0.15)
    assert launched == []
    assert status(second) == "queued"

    # Once first finishes, the worker launches the upgrade exactly once.
    jobs.cancel(first.pk)
    wait_for(lambda: status(first) == "cancelled")
    wait_for(lambda: launched == [(target_sha, state_dir)])
    time.sleep(0.15)
    assert launched == [(target_sha, state_dir)]
    assert status(second) == "queued"


def test_upgrade_launch_failure_reports_error_and_resumes_claiming(start: Start, tmp_path: Path) -> None:
    old_sha = "a" * 40
    target_sha = "b" * 40
    state_dir = tmp_path / "state"

    def failing_launch(target: str, directory: Path) -> None:
        raise upgrade.UpgradeLaunchError("systemd-run: command not found")

    Worker.objects.filter(name="mac").update(sha=old_sha, upgrade_target_sha=target_sha)
    job = submit()
    start(upgrade_state=_UpgradeState(old_sha, state_dir), launch_upgrade=failing_launch)

    wait_for(lambda: Worker.objects.get(name="mac").upgrade_error == "systemd-run: command not found")
    assert Worker.objects.get(name="mac").upgrade_target_sha == ""
    wait_for(lambda: status(job) == "succeeded")


def test_upgrade_result_failure_reports_error_and_resumes_claiming(start: Start, tmp_path: Path) -> None:
    old_sha = "a" * 40
    target_sha = "b" * 40
    state_dir = tmp_path / "state"

    def fake_launch(target: str, directory: Path) -> None:
        upgrade.write_result(directory, upgrade.UpgradeResult(target, 1, "uv sync failed"))

    Worker.objects.filter(name="mac").update(sha=old_sha, upgrade_target_sha=target_sha)
    job = submit()
    start(upgrade_state=_UpgradeState(old_sha, state_dir), launch_upgrade=fake_launch)

    wait_for(lambda: Worker.objects.get(name="mac").upgrade_error == "uv sync failed")
    assert Worker.objects.get(name="mac").upgrade_target_sha == ""
    wait_for(lambda: status(job) == "succeeded")
    assert not upgrade.result_path(state_dir).exists()


def test_startup_failed_upgrade_result_is_reported(start: Start, tmp_path: Path) -> None:
    old_sha = "a" * 40
    target_sha = "b" * 40
    state_dir = tmp_path / "state"
    upgrade.write_result(state_dir, upgrade.UpgradeResult(target_sha, 1, "previous upgrade failed"))

    start(upgrade_state=_UpgradeState(old_sha, state_dir))
    wait_for(lambda: Worker.objects.get(name="mac").upgrade_error == "previous upgrade failed")
    assert not upgrade.result_path(state_dir).exists()


def test_checkout_worker_reports_error_when_asked_to_upgrade(start: Start, tmp_path: Path) -> None:
    target_sha = "b" * 40
    Worker.objects.filter(name="mac").update(upgrade_target_sha=target_sha)
    start(upgrade_state=_UpgradeState(None, tmp_path / "state"))
    wait_for(lambda: "not running from an installed release" in Worker.objects.get(name="mac").upgrade_error)
    assert Worker.objects.get(name="mac").upgrade_target_sha == ""
