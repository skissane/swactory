"""The host owns status.json and upgrade.log. Only request is writable by the controller."""

import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from pydantic import AwareDatetime, BaseModel, ValidationError

from swactory.core import updates
from swactory.core.models import UpgradeRecord

PICKUP_TIMEOUT = timedelta(seconds=30)
MAX_LOG_BYTES = 128 * 1024


class Preflight(BaseModel, strict=True):
    ok: bool
    reason: str | None = None

    def problem(self) -> str:
        if self.ok:
            return ""
        return self.reason or "Host preflight failed."


class HostStatus(BaseModel, strict=True):
    state: Literal["idle", "running", "ok", "failed"]
    preflight: Preflight
    started_at: AwareDatetime | None = None
    finished_at: AwareDatetime | None = None
    from_sha: str | None = None
    to_sha: str | None = None
    exit_code: int | None = None


class UpgradeRequest(BaseModel, strict=True):
    requested_at: AwareDatetime
    requested_by: str = ""
    # The commit the page offered, which the host installs rather than main's head when it gets the request.
    target_sha: str = ""


@dataclass(frozen=True)
class Snapshot:
    state: str
    reason: str = ""
    started_at: datetime | None = None
    finished_at: datetime | None = None
    from_sha: str = ""
    to_sha: str = ""
    exit_code: int | None = None

    @property
    def active(self) -> bool:
        return self.state in ("requested", "running")

    @property
    def elapsed_seconds(self) -> int | None:
        end = timezone.now() if self.active else self.finished_at
        if end and self.started_at:
            return max(0, int((end - self.started_at).total_seconds()))
        return None

    def log(self) -> tuple[str, bool]:
        # Until the service starts, the file still contains the previous run's log.
        if self.state in ("requested", "not_picked_up"):
            return "", False
        return read_log()

    @property
    def can_upgrade(self) -> bool:
        return not self.reason and not self.active


def _record(snapshot: Snapshot, pending: UpgradeRequest | None) -> None:
    start = snapshot.started_at
    if snapshot.state not in ("ok", "failed") or not start:
        return
    requester = ""
    if pending and timedelta() <= start - pending.requested_at <= PICKUP_TIMEOUT:
        requester = pending.requested_by
    UpgradeRecord.objects.get_or_create(
        started_at=start,
        defaults={
            "finished_at": snapshot.finished_at,
            "outcome": snapshot.state,
            "from_sha": snapshot.from_sha,
            "to_sha": snapshot.to_sha,
            "exit_code": snapshot.exit_code,
            "duration_seconds": snapshot.elapsed_seconds,
            "requested_by": requester,
        },
    )


def expected_seconds() -> int:
    durations = UpgradeRecord.objects.filter(outcome="ok", duration_seconds__isnull=False).values_list(
        "duration_seconds", flat=True
    )[:10]
    return max(120, 2 * max((duration for duration in durations if duration is not None), default=0))


def read_status() -> Snapshot:
    directory: Path | None = settings.SWACTORY_UPGRADE_DIR
    if directory is None:
        return Snapshot("unconfigured", "The controller has no upgrade directory configured.")
    try:
        host = HostStatus.model_validate_json((directory / "status.json").read_bytes())
    except OSError:
        return Snapshot("missing_status", "Cannot read the host's status.json.")
    except ValidationError:
        return Snapshot("invalid_status", "The host's status.json is invalid.")

    path = directory / "request"
    try:
        pending = UpgradeRequest.model_validate_json(path.read_bytes())
    except OSError, ValidationError:
        pending = None
    reason = host.preflight.problem()
    if not reason and not (path.is_file() and os.access(path, os.W_OK)):
        reason = "The upgrade request file is missing or not writable."
    snapshot = Snapshot(
        host.state, reason, host.started_at, host.finished_at, host.from_sha or "", host.to_sha or "", host.exit_code
    )
    _record(snapshot, pending)
    if pending and host.state != "running" and (not host.started_at or pending.requested_at > host.started_at):
        state = "requested" if timezone.now() - pending.requested_at < PICKUP_TIMEOUT else "not_picked_up"
        return Snapshot(state, reason, pending.requested_at)
    return snapshot


@transaction.atomic
def request_upgrade(username: str) -> bool:
    """Serialize the check and write across web processes with SQLite's immediate transaction."""
    directory = settings.SWACTORY_UPGRADE_DIR
    target = updates.available_update()
    if directory is None or not target or not read_status().can_upgrade:
        return False
    payload = UpgradeRequest(requested_at=timezone.now(), requested_by=username, target_sha=target)
    # A bind-mounted file must keep its inode. Closing it triggers the systemd path unit.
    path = directory / "request"
    path.write_text(payload.model_dump_json() + "\n", encoding="utf-8")
    return True


def read_log() -> tuple[str, bool]:
    directory: Path | None = settings.SWACTORY_UPGRADE_DIR
    if directory is None:
        return "", False
    try:
        with (directory / "upgrade.log").open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, size - MAX_LOG_BYTES))
            return stream.read(MAX_LOG_BYTES).decode(errors="replace"), size > MAX_LOG_BYTES
    except OSError:
        return "", False
