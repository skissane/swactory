"""Tests for the read-only REST API under /api/v1/ (swactory.api.v1).

Its service tokens are tested with the rest of Cloudflare Access, in test_cf_access.py.
"""

from datetime import UTC, datetime
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from swactory.core import jobs
from swactory.core.models import Job, LogLine, Portfolio, UpdateCheck, UpgradeRecord, Worker

pytestmark = pytest.mark.django_db

TIME = datetime(2027, 1, 1, 12, tzinfo=UTC)
RESOURCES = {
    "workers": "worker_id",
    "portfolios": "portfolio_id",
    "portfolio-repositories": "portfolio_repository_id",
    "jobs": "job_id",
    "log-lines": "log_line_id",
    "update-checks": "update_check_id",
    "upgrade-records": "upgrade_record_id",
}


@pytest.fixture
def reader(client: Client, user: User) -> Client:
    """Any logged-in user may read the API, as they may see the pages."""
    client.force_login(user)
    return client


@pytest.mark.parametrize("name", ["api-v1:openapi-view", "api-v1:openapi-json"])
def test_docs_need_a_login(client: Client, user: User, name: str) -> None:
    url = reverse(name)
    response = client.get(url)
    assert (response.status_code, response.headers["Location"]) == (302, f"/login/?next={url}")
    client.force_login(user)
    assert client.get(url).status_code == 200


def test_docs(reader: Client) -> None:
    assert reverse("api-v1:openapi-view") == "/api/v1/docs"
    assert b"swagger-ui" in reader.get("/api/v1/docs").content
    schema = reader.get("/api/v1/openapi.json").json()
    expected: set[str] = set()
    for resource, parameter in RESOURCES.items():
        url = f"/api/v1/{resource}"
        expected.update((url, f"{url}/{{{parameter}}}"))
    assert set(schema["paths"]) == expected
    assert all(set(methods) == {"get"} for methods in schema["paths"].values())
    for component in schema["components"]["schemas"].values():
        assert not {"lease", "token", "token_hash", "cf_access_client_id", "requested_by", "error"} & set(
            component.get("properties", {})
        )
    assert schema["components"]["securitySchemes"]["ServiceTokenAuth"]["name"] == "Cf-Access-Jwt-Assertion"
    # The workers' API keeps its own docs.
    assert "/api/v1/workers" not in reader.get("/api/openapi.json").json()["paths"]


@pytest.mark.parametrize("resource", RESOURCES)
def test_read_only(reader: Client, resource: str) -> None:
    url = f"/api/v1/{resource}"
    for path in (url, f"{url}/1"):
        assert Client().get(path).status_code == 401
        assert reader.post(path).status_code == 405
    assert reader.get(url).json() == {"count": 0, "items": []}
    assert reader.get(f"{url}/1").status_code == 404
    assert reader.get(f"{url}/bad").status_code == 422
    for params in ({"limit": 1001}, {"limit": 0}, {"offset": -1}):
        assert reader.get(url, params).status_code == 422


def check(reader: Client, resource: str, pk: int, **filters: str | int) -> dict[str, Any]:
    """Read row ``pk`` of ``resource``, and find it, alone, in its list with ``filters``."""
    url = f"/api/v1/{resource}"
    item: dict[str, Any] = reader.get(f"{url}/{pk}").json()
    assert item["id"] == pk
    assert reader.get(url, filters).json() == {"count": 1, "items": [item]}
    return item


@pytest.mark.usefixtures("portfolio")
def test_records(reader: Client, user: User) -> None:
    worker = Worker.objects.create(
        name="taba246",
        cf_access_client_id="secret.access",
        last_seen_at=timezone.now(),
        sha="a" * 40,
        repoutils_version="0.7.0",
        version_reported_at=TIME,
        max_jobs=3,
        isolate=False,
        settings_error="none",
        settings_updated_at=TIME,
    )
    Worker.objects.create(name="spare", enabled=False)
    job = jobs.submit(
        command=Job.Command.IMPLEMENT_ISSUE,
        url="https://github.com/Owner/Repo/issues/1",
        harness=Job.Harness.AGY,
        requested_by=user,
    )
    jobs.submit(
        command=Job.Command.PLAN_ISSUE,
        url="https://github.com/owner/repo/issues/2",
        harness=Job.Harness.AGY,
        requested_by=None,
    )
    assert jobs.claim(worker, "l" * 32) == job
    Worker.objects.filter(pk=worker.pk).update(
        upgrade_target_sha="b" * 40,
        upgrade_requested_at=TIME,
        upgrade_error="secret upgrade diagnostic",
    )
    for sequence in (1, 0):
        LogLine.objects.create(job=job, sequence=sequence, time=TIME, text=f"line {sequence}")
    UpdateCheck.objects.create(pk=1, checked_at=TIME, running_sha="a" * 40, error="a secret diagnostic")
    UpgradeRecord.objects.create(started_at=TIME, outcome=UpgradeRecord.Outcome.OK, requested_by="simon")

    item = check(reader, "workers", worker.pk, enabled="true")
    assert (item["sha"], item["repoutils_version"]) == ("a" * 40, "0.7.0")
    assert item["version_reported_at"]
    assert (item["max_jobs"], item["isolate"], item["settings_error"]) == (3, False, "none")
    assert item["settings_updated_at"]
    assert item["upgrade_target_sha"] == "b" * 40
    assert item["upgrade_requested_at"]
    assert "upgrade_error" not in item
    assert (item["name"], item["is_connected"]) == ("taba246", True)
    portfolio = Portfolio.objects.get()
    check(reader, "portfolios", portfolio.pk, name="Mine")
    repository = portfolio.repositories.get()
    item = check(reader, "portfolio-repositories", repository.pk, name="Owner/Repo", portfolio_id=portfolio.pk)
    assert item["name"] == "owner/repo"
    item = check(reader, "jobs", job.pk, status="running", command="implement-issue", repository="OWNER/repo")
    assert (item["worker_id"], item["repository"]) == (worker.pk, "owner/repo")
    assert check(reader, "jobs", job.pk, worker_id=worker.pk) == item
    assert reader.get("/api/v1/jobs", {"status": "bogus"}).status_code == 422
    # A job's lines come in their order in its log, not the order they came in.
    lines = reader.get("/api/v1/log-lines", {"job_id": job.pk}).json()
    assert [line["text"] for line in lines["items"]] == ["line 0", "line 1"]
    assert reader.get("/api/v1/log-lines", {"job_id": job.pk, "limit": 1, "offset": 1}).json() == {
        "count": 2,
        "items": [lines["items"][1]],
    }
    check(reader, "update-checks", 1)
    check(reader, "upgrade-records", UpgradeRecord.objects.get().pk, outcome="ok")
    # None of the fields the registry leaves out get through.
    for resource in RESOURCES:
        content = reader.get(f"/api/v1/{resource}").content
        for secret in (
            b"secret.access",
            b"a secret diagnostic",
            b"secret upgrade diagnostic",
            b"l" * 32,
            b'"simon"',
        ):
            assert secret not in content
