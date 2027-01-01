import re
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.test import Client, override_settings
from django.utils import timezone

from swactory.core import jobs, views
from swactory.core.forms import WorkerSettingsForm
from swactory.core.models import Job, Portfolio, Worker

# So that they can submit jobs for owner/repo.
pytestmark = pytest.mark.usefixtures("portfolio")

ISSUE = "https://github.com/owner/repo/issues/7"
TIME = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _log_in(client: Client, user: User) -> None:
    client.force_login(user)


@pytest.fixture
def worker(db: None) -> Worker:
    return Worker.objects.create(name="mac", last_seen_at=timezone.now())


def submit(**fields: Any) -> Job:
    return jobs.submit(**{"command": "plan-issue", "url": ISSUE, "harness": "claude", "requested_by": None, **fields})


def start(worker: Worker) -> Job:
    submit()
    job = jobs.claim(worker, "a lease")
    assert job is not None
    return job


def report(job: Job, texts: list[str], first: int = 0, ending: jobs.Ending | None = None) -> None:
    assert job.worker is not None
    lines = [jobs.Line(number, TIME, text) for number, text in enumerate(texts, first)]
    jobs.update(job.pk, job.worker, job.lease, lines, ending)


def page(client: Client, path: str) -> str:
    response = client.get(path)
    assert response.status_code == 200
    return response.content.decode()


def log(html: str) -> list[str]:
    return re.findall(r"<span>(.*?)</span></div>", html)


def next_update(html: str) -> str | None:
    """Where a job's page, or an update to it, asks for the next update."""
    match = re.search(r'hx-get="([^"]+)"', html)
    return match[1] if match else None


def test_submitting_a_job(client: Client, user: User) -> None:
    assert "New job" in page(client, "/jobs/new/")
    fields = {"command": "implement-issue", "url": f"{ISSUE}/", "harness": "codex", "effort": "high", "plan": "on"}
    response = client.post("/jobs/new/", fields)
    job = Job.objects.get()
    assert response["Location"] == f"/jobs/{job.pk}/"
    assert (job.command, job.url, job.harness, job.effort) == ("implement-issue", ISSUE, "codex", "high")
    assert (job.plan, job.review, job.requested_by) == (True, False, user)
    html = page(client, f"/jobs/{job.pk}/")
    assert "waiting for a free worker" in html
    assert f'href="{ISSUE}"' in html


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"command": "review-pr"}, "Enter a pull request&#x27;s URL"),
        ({"url": "https://example.com/"}, "Enter an issue&#x27;s URL"),
        ({"url": "https://github.com/a/b/issues/1"}, "a/b isn&#x27;t in a portfolio"),
        ({"url": ""}, "This field is required"),
        ({"model": "--on-host"}, "Enter a model&#x27;s name"),
        ({"plan": "on"}, "Only implement-issue takes this option"),
    ],
)
def test_a_bad_submission(client: Client, fields: dict[str, str], message: str) -> None:
    response = client.post("/jobs/new/", {"command": "plan-issue", "url": ISSUE, "harness": "agy", **fields})
    assert response.status_code == 200
    assert message in response.content.decode()
    assert not Job.objects.exists()


def test_the_list_of_jobs(client: Client, worker: Worker, monkeypatch: pytest.MonkeyPatch) -> None:
    assert "There are no jobs yet" in page(client, "/")
    first = start(worker)
    submit()
    html = page(client, "/")
    assert "status-running" in html
    assert "status-queued" in html
    assert "owner/repo#7" in html
    assert "<td>mac</td>" in html
    monkeypatch.setattr(views, "JOBS_PER_PAGE", 1)
    assert "Older" in page(client, "/")
    html = page(client, "/?page=2")
    assert f'href="/jobs/{first.pk}/"' in html
    assert "Newer" in html


def test_filtering_the_list_of_jobs_by_repository_and_status(client: Client, worker: Worker) -> None:
    Portfolio.objects.get().repositories.create(name="owner/other")
    other_worker = Worker.objects.create(name="linux", last_seen_at=timezone.now())
    other_issue = "https://github.com/owner/other/issues/3"

    running = start(worker)
    submit(url=other_issue)
    cancelling = jobs.claim(other_worker, "other lease")
    assert cancelling is not None
    jobs.cancel(cancelling.pk)
    queued = submit()
    queued_other = submit(url=other_issue)

    html = page(client, "/?repository=%20Owner/Repo%20")
    assert f'href="/jobs/{running.pk}/"' in html
    assert f'href="/jobs/{queued.pk}/"' in html
    assert f'href="/jobs/{cancelling.pk}/"' not in html
    assert f'href="/jobs/{queued_other.pk}/"' not in html
    assert "<code>owner/repo</code>" in html
    assert '<a class="clear" href="/">Clear</a>' in html
    assert next_update(html) == "?repository=owner%2Frepo&amp;page=1"

    html = page(client, "/?status=RUNNING")
    assert f'href="/jobs/{running.pk}/"' in html
    assert f'href="/jobs/{cancelling.pk}/"' not in html
    assert f'href="/jobs/{queued.pk}/"' not in html
    assert '<span class="status status-running">Running</span>' in html

    for query in ("/?status=running&status=cancelling", "/?status=%20running,%20cancelling,running"):
        html = page(client, query)
        assert f'href="/jobs/{running.pk}/"' in html
        assert f'href="/jobs/{cancelling.pk}/"' in html
        assert f'href="/jobs/{queued.pk}/"' not in html
        assert f'href="/jobs/{queued_other.pk}/"' not in html
        assert next_update(html) == "?status=running&amp;status=cancelling&amp;page=1"

    html = page(client, "/?repository=owner/other&status=cancelling")
    assert f'href="/jobs/{cancelling.pk}/"' in html
    assert f'href="/jobs/{running.pk}/"' not in html
    assert f'href="/jobs/{queued_other.pk}/"' not in html
    assert next_update(html) == "?repository=owner%2Fother&amp;status=cancelling&amp;page=1"


def test_filtering_the_list_of_jobs_handles_invalid_and_empty_filters(client: Client) -> None:
    queued = submit()

    html = page(client, "/?repository=%20&status=%20")
    assert f'href="/jobs/{queued.pk}/"' in html
    assert 'class="filters"' not in html
    assert next_update(html) == "?page=1"

    html = page(client, "/?status=bogus")
    assert f'href="/jobs/{queued.pk}/"' in html
    assert "Filtered by:" not in html
    assert "Ignored unknown status:</span>" in html
    assert "<code>bogus</code>" in html
    assert next_update(html) == "?page=1"

    html = page(client, "/?status=queued,bogus,%3Cb%3E&status=bogus")
    assert f'href="/jobs/{queued.pk}/"' in html
    assert "Filtered by:" in html
    assert "Ignored unknown statuses:</span>" in html
    assert html.count("<code>bogus</code>") == 1
    assert "<code>&lt;b&gt;</code>" in html
    assert next_update(html) == "?status=queued&amp;page=1"

    html = page(client, "/?repository=other/missing")
    assert "No jobs match these filters." in html
    assert "There are no jobs yet" not in html
    assert "<code>other/missing</code>" in html
    assert '<a class="clear" href="/">Clear</a>' in html


def test_filtering_the_list_of_jobs_expires_leases_first(client: Client, worker: Worker) -> None:
    job = start(worker)
    Job.objects.filter(pk=job.pk).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
    assert f'href="/jobs/{job.pk}/"' in page(client, "/?status=lost")
    assert "No jobs match these filters." in page(client, "/?status=running")


def test_filtering_the_list_of_jobs_preserves_filters_across_pagination_and_escapes(
    client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    Portfolio.objects.get().repositories.create(name="owner/other")
    first = submit()
    second = submit()
    submit(url="https://github.com/owner/other/issues/3")
    monkeypatch.setattr(views, "JOBS_PER_PAGE", 1)

    html = page(client, "/?repository=owner/repo&status=queued")
    assert f'href="/jobs/{second.pk}/"' in html
    assert f'href="/jobs/{first.pk}/"' not in html
    assert next_update(html) == "?repository=owner%2Frepo&amp;status=queued&amp;page=1"
    assert 'href="?repository=owner%2Frepo&amp;status=queued&amp;page=2">Older</a>' in html

    html = page(client, "/?repository=owner/repo&status=queued&page=2")
    assert f'href="/jobs/{first.pk}/"' in html
    assert next_update(html) == "?repository=owner%2Frepo&amp;status=queued&amp;page=2"
    assert 'href="?repository=owner%2Frepo&amp;status=queued&amp;page=1">Newer</a>' in html

    unfiltered = page(client, "/")
    assert next_update(unfiltered) == "?page=1"
    assert 'href="?page=2">Older</a>' in unfiltered
    assert 'class="filters"' not in unfiltered

    escaped = page(client, "/?repository=owner/%3Cscript%3E%26x%3D1")
    assert "<code>owner/&lt;script&gt;&amp;x=1</code>" in escaped
    assert "<script>" not in escaped
    assert next_update(escaped) == "?repository=owner%2F%3Cscript%3E%26x%3D1&amp;page=1"


def test_following_a_job(client: Client, worker: Worker) -> None:
    job = start(worker)
    report(job, ["One", "Two"])
    html = page(client, f"/jobs/{job.pk}/")
    assert log(html) == ["One", "Two"]
    path = next_update(html)
    assert path == f"/jobs/{job.pk}/updates/running/2/"

    # Nothing new, so neither the log nor the cancel button is sent again.
    html = page(client, path)
    assert "hx-swap-oob" not in html
    assert next_update(html) == path

    report(job, ["Three"], first=2)
    html = page(client, path)
    assert log(html) == ["Three"]
    assert "job-result" not in html
    path = next_update(html)
    assert path == f"/jobs/{job.pk}/updates/running/3/"

    report(job, ["Four"], first=3, ending=jobs.Ending(0, "See https://github.com/owner/repo/pull/9"))
    html = page(client, path)
    assert log(html) == ["Four"]
    assert "status-succeeded" in html
    assert 'href="https://github.com/owner/repo/pull/9"' in html
    assert "Cancel job" not in html
    assert next_update(html) is None
    assert next_update(page(client, f"/jobs/{job.pk}/")) is None


def test_a_long_log(client: Client, worker: Worker, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(views, "MAX_LOG_LINES", 2)
    job = start(worker)
    report(job, list("abcde"), ending=jobs.Ending(1, ""))
    html = page(client, f"/jobs/{job.pk}/")
    assert log(html) == ["d", "e"]
    assert "partway through the log" in html
    # A page that's behind catches up, though the job has ended.
    seen = []
    path: str | None = f"/jobs/{job.pk}/updates/running/0/"
    while path is not None:
        html = page(client, path)
        seen.append(log(html))
        path = next_update(html)
    assert seen == [["a", "b"], ["c", "d"], ["e"]]


def test_output_is_escaped(client: Client, worker: Worker) -> None:
    job = start(worker)
    report(job, ["<script>1</script>"], ending=jobs.Ending(0, "<b>2</b> javascript:3"))
    for path in (f"/jobs/{job.pk}/", f"/jobs/{job.pk}/updates/running/0/"):
        html = page(client, path)
        assert "&lt;script&gt;1&lt;/script&gt;" in html
        assert "&lt;b&gt;2&lt;/b&gt; javascript:3" in html


def test_the_whole_log(client: Client, worker: Worker) -> None:
    job = start(worker)
    report(job, ["<One>", "Two"])
    response = client.get(f"/jobs/{job.pk}/log/")
    assert response["Content-Type"] == "text/plain; charset=utf-8"
    assert response["X-Content-Type-Options"] == "nosniff"
    assert response.content.decode() == "2026-01-02T03:04:05Z <One>\n2026-01-02T03:04:05Z Two\n"


def test_cancelling(client: Client, worker: Worker) -> None:
    job = start(worker)
    assert "Cancel job" in page(client, f"/jobs/{job.pk}/")
    assert client.get(f"/jobs/{job.pk}/cancel/").status_code == 405
    assert client.post(f"/jobs/{job.pk}/cancel/")["Location"] == f"/jobs/{job.pk}/"
    html = page(client, f"/jobs/{job.pk}/")
    assert "Cancelling" in html
    assert "Cancel job" not in html
    # Someone else's page may still have the button.
    assert client.post(f"/jobs/{job.pk}/cancel/").status_code == 302
    report(job, [], ending=jobs.Ending(130, ""))
    html = page(client, f"/jobs/{job.pk}/updates/cancelling/0/")
    assert "status-cancelled" in html


def test_a_lost_job(client: Client, worker: Worker) -> None:
    job = start(worker)
    Job.objects.filter(pk=job.pk).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
    html = page(client, f"/jobs/{job.pk}/updates/running/0/")
    assert "The worker went quiet" in html
    assert "Cancel job" in html
    # It may come back.
    assert next_update(html)
    client.post(f"/jobs/{job.pk}/cancel/")
    html = page(client, f"/jobs/{job.pk}/")
    assert "will then be asked to stop it" in html
    assert "Cancel job" not in html


def test_the_list_of_workers(client: Client) -> None:
    assert "There are no workers yet" in page(client, "/workers/")
    busy = Worker.objects.create(name="mac", last_seen_at=timezone.now(), max_jobs=2, isolate=True)
    Worker.objects.create(name="new", isolate=False, settings_error="<script>bad</script>")
    Worker.objects.create(name="old", last_seen_at=timezone.now() - timedelta(hours=1), enabled=False)
    job = start(busy)
    html = page(client, "/workers/")
    assert "Linger off" not in html
    Worker.objects.filter(name="old").update(linger_off=True)
    html = page(client, "/workers/")
    assert html.count("Linger off") == 1
    assert "sudo loginctl enable-linger" in html
    assert html.count("Not connected") == 2
    assert html.count("Connected") == 1
    assert "Never" in html
    assert "takes no new jobs" in html
    assert "Isolated, 2 jobs" in html
    assert "On host, 1 job" in html
    assert "Settings refused" in html
    assert "&lt;script&gt;bad&lt;/script&gt;" in html
    assert "<script>bad</script>" not in html
    assert f'href="/workers/{busy.pk}/settings/"' not in html
    assert f'<a href="/jobs/{job.pk}/">Job {job.pk}</a>' in html


def test_editing_worker_settings(client: Client, user: User) -> None:
    worker = Worker.objects.create(name="mac", settings_error="Isolated mode needs Apple silicon.")
    path = f"/workers/{worker.pk}/settings/"
    assert client.get(path).status_code == 403
    assert client.post(path, {"max_jobs": "2"}).status_code == 403

    user.is_staff = True
    user.save()
    assert f'href="{path}"' in page(client, "/workers/")
    assert client.get("/workers/999/settings/").status_code == 404
    html = page(client, path)
    assert "mac settings" in html
    assert "Isolated mode needs Apple silicon." in html

    bad = client.post(path, {"max_jobs": "0"})
    assert bad.status_code == 200
    assert "greater than or equal to 1" in bad.content.decode()

    response = client.post(path, {"max_jobs": "3"})
    assert (response.status_code, response["Location"]) == (302, "/workers/")
    worker.refresh_from_db()
    assert (worker.max_jobs, worker.isolate, worker.settings_error) == (3, False, "")
    assert worker.settings_updated_at is not None

    # Saving the same settings again keeps a refusal the worker reported meanwhile.
    Worker.objects.filter(pk=worker.pk).update(settings_error="Still refused.")
    assert client.post(path, {"max_jobs": "3"}).status_code == 302
    worker.refresh_from_db()
    assert worker.settings_error == "Still refused."


def test_worker_settings_form_saves_only_its_fields() -> None:
    worker = Worker.objects.create(name="mac")
    form = WorkerSettingsForm({"max_jobs": "2", "isolate": "on"}, instance=Worker.objects.get(pk=worker.pk))
    assert form.is_valid()
    form.save(commit=False)
    assert Worker.objects.get(pk=worker.pk).max_jobs == 1
    # A heartbeat that lands before the save keeps its version.
    Worker.objects.filter(pk=worker.pk).update(sha="a" * 40)
    form.save()
    worker.refresh_from_db()
    assert (worker.max_jobs, worker.sha) == (2, "a" * 40)


@pytest.mark.parametrize("path", ["", "log/", "updates/running/0/"])
def test_a_missing_job(client: Client, path: str) -> None:
    assert client.get(f"/jobs/1/{path}").status_code == 404


def test_an_update_after_the_login_ends_reloads_the_page(client: Client) -> None:
    client.logout()
    response = client.get("/", headers={"HX-Request": "true"})
    assert response.status_code == 204
    assert response["HX-Refresh"] == "true"


def test_repoutils_version_fields_are_staff_only(client: Client, user: User) -> None:
    assert "Repoutils version" not in page(client, "/jobs/new/")
    # Even a crafted POST from a non-staff user ignores the repoutils fields and queues bundled.
    response = client.post(
        "/jobs/new/",
        {"command": "plan-issue", "url": ISSUE, "harness": "claude", "repoutils_source": "main"},
    )
    assert response.status_code == 302
    assert Job.objects.get().repoutils_source == "bundled"

    user.is_staff = True
    user.save()
    form = page(client, "/jobs/new/")
    assert "Repoutils version" in form
    assert "Latest main" in form
    assert "Swactory is tested only with its bundled repoutils" in form
    bad = client.post(
        "/jobs/new/",
        {
            "command": "plan-issue",
            "url": ISSUE,
            "harness": "claude",
            "repoutils_source": "version",
            "repoutils_ref": "",
        },
    )
    assert bad.status_code == 200
    assert "Enter a PyPI version" in bad.content.decode()
    good = client.post(
        "/jobs/new/",
        {
            "command": "plan-issue",
            "url": ISSUE,
            "harness": "claude",
            "repoutils_source": "main",
        },
    )
    assert good.status_code == 302
    created = Job.objects.order_by("-pk").first()
    assert created is not None
    assert (created.repoutils_source, created.repoutils_ref) == ("main", "")


def test_job_status_displays_repoutils_versions(client: Client, worker: Worker) -> None:
    sha = "a1b2c3d4e5f6" + "0" * 28
    queued_git = submit(repoutils_source="git", repoutils_ref="main")
    html = page(client, f"/jobs/{queued_git.pk}/")
    assert "Git ref: main" in html
    assert "It's waiting for a free worker." in html

    claimed = jobs.claim(worker, "lease-git")
    assert claimed == queued_git
    jobs.update(queued_git.pk, worker, "lease-git", [], repoutils_resolved=sha)
    html = page(client, f"/jobs/{queued_git.pk}/")
    assert f'href="https://github.com/sjktools/repoutils/commit/{sha}"' in html
    assert "<code>a1b2c3d4e5f6</code>" in html

    main = submit(repoutils_source="main")
    assert "Latest main" in page(client, f"/jobs/{main.pk}/")
    jobs.claim(worker, "lease-main")
    jobs.update(main.pk, worker, "lease-main", [], repoutils_resolved=sha)
    html = page(client, f"/jobs/{main.pk}/")
    assert (
        f'Latest main (<a href="https://github.com/sjktools/repoutils/commit/{sha}"><code>a1b2c3d4e5f6</code></a>)'
        in html
    )

    latest = submit(repoutils_source="latest")
    assert "Latest release" in page(client, f"/jobs/{latest.pk}/")
    jobs.claim(worker, "lease-latest")
    jobs.update(latest.pk, worker, "lease-latest", [], repoutils_resolved="0.8.0")
    assert "0.8.0 (latest)" in page(client, f"/jobs/{latest.pk}/")

    bundled = submit()
    jobs.claim(worker, "lease-bundled")
    jobs.update(bundled.pk, worker, "lease-bundled", [], repoutils_resolved="0.7.0")
    assert "0.7.0 (bundled)" in page(client, f"/jobs/{bundled.pk}/")

    specific = submit(repoutils_source="version", repoutils_ref="0.6.0")
    assert "0.6.0" in page(client, f"/jobs/{specific.pk}/")


@pytest.mark.parametrize("command", Job.Command.values)
def test_job_shortcut(client: Client, command: str) -> None:
    url = ISSUE.replace("/issues/", "/pull/") if command == Job.Command.REVIEW_PR else ISSUE
    response = client.get("/jobs/new/", {"command": command, "url": url, "repoutils_source": "main"})
    form = response.context["form"]
    assert form["command"].value() == command
    assert form["url"].value() == url
    assert "repoutils_source" not in form.fields
    assert not Job.objects.exists()
    client.post("/jobs/new/?command=bad&url=bad", {"url": url, "command": command, "harness": "codex"})
    assert Job.objects.get().url == url


@pytest.mark.parametrize("command,url", [("review-pr", ISSUE), ("bad", ISSUE), ("plan-issue", "https://example.org")])
def test_invalid_job_shortcut(client: Client, command: str, url: str) -> None:
    defaults = client.get("/jobs/new/").context["form"].initial
    assert client.get("/jobs/new/", {"command": command, "url": url}).context["form"].initial == defaults


def test_worker_versions(admin_client: Client) -> None:
    worker = Worker.objects.create(name="box", sha="a" * 40, repoutils_version="1.2.3")
    with override_settings(SWACTORY_IMAGE="image:sha-" + "a" * 39 + "b", SWACTORY_COMMIT_URL_BASE="/commits/"):
        for path in ("/workers/", "/admin/core/worker/", f"/admin/core/worker/{worker.pk}/change/"):
            html = page(admin_client, path)
            assert f'href="/commits/{worker.sha}" title="{worker.sha}"><code>aaaaaaa</code>' in html
            assert "Out of date" in html and "1.2.3" in html
        worker.sha = ""
        assert not worker.is_out_of_date
    worker.refresh_from_db()
    with override_settings(SWACTORY_IMAGE="image:sha-aaaaaaa"):
        assert "Out of date" not in page(admin_client, "/workers/")
    with override_settings(SWACTORY_IMAGE="", SWACTORY_COMMIT_ID=""):
        assert not worker.is_out_of_date


def test_worker_upgrade_views(client: Client, admin_client: Client, user: User) -> None:
    running = "b" * 40
    old = "a" * 40
    outdated = Worker.objects.create(
        name="old-box", sha=old, upgrade_error="<script>alert(1)</script>", self_upgrades=True
    )
    current = Worker.objects.create(name="new-box", sha=running)
    unknown = Worker.objects.create(name="mystery")

    with override_settings(SWACTORY_IMAGE=f"image:sha-{running}"):
        # Regular users see no upgrade buttons and get 403 on POST.
        user_html = page(client, "/workers/")
        assert "Upgrade all" not in user_html
        assert 'aria-label="Upgrade old-box"' not in user_html
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in user_html
        assert "<script>alert(1)</script>" not in user_html
        assert client.post(f"/workers/{outdated.pk}/upgrade/").status_code == 403
        assert client.post("/workers/upgrade/").status_code == 403

        # Staff see Upgrade for out-of-date workers and Upgrade all.
        staff_html = page(admin_client, "/workers/")
        assert "Upgrade all" in staff_html
        assert 'aria-label="Upgrade old-box"' in staff_html
        assert 'aria-label="Upgrade new-box"' not in staff_html
        assert 'aria-label="Upgrade mystery"' not in staff_html

        # Staff POST for one worker sets target, clears error, and redirects.
        resp = admin_client.post(f"/workers/{outdated.pk}/upgrade/")
        assert (resp.status_code, resp.headers["Location"]) == (302, "/workers/")
        outdated.refresh_from_db()
        assert outdated.upgrade_target_sha == running
        assert outdated.upgrade_requested_at is not None
        assert outdated.upgrade_error == ""

        # Pending state shows Upgrading and Cancel, and hides Upgrade / Upgrade all.
        pending_html = page(admin_client, "/workers/")
        assert "Upgrading" in pending_html
        assert 'aria-label="Upgrade old-box"' not in pending_html
        assert 'aria-label="Cancel the upgrade of old-box"' in pending_html
        assert "Upgrade all" not in pending_html
        assert 'aria-label="Cancel the upgrade of old-box"' not in page(client, "/workers/")

        # Cancel is staff-only, and withdraws the request so that Upgrade is offered again.
        assert client.post(f"/workers/{outdated.pk}/upgrade/cancel/").status_code == 403
        resp = admin_client.post(f"/workers/{outdated.pk}/upgrade/cancel/")
        assert (resp.status_code, resp.headers["Location"]) == (302, "/workers/")
        cancelled = Worker.objects.get(pk=outdated.pk)
        assert (cancelled.upgrade_target_sha, cancelled.upgrade_requested_at) == ("", None)
        assert 'aria-label="Upgrade old-box"' in page(admin_client, "/workers/")
        assert admin_client.post(f"/workers/{outdated.pk}/upgrade/").status_code == 302

        # Up-to-date and unknown-SHA workers are untouched by single POST.
        assert admin_client.post(f"/workers/{current.pk}/upgrade/").status_code == 302
        assert admin_client.post(f"/workers/{unknown.pk}/upgrade/").status_code == 302
        current.refresh_from_db()
        unknown.refresh_from_db()
        assert current.upgrade_target_sha == ""
        assert unknown.upgrade_target_sha == ""

        # Upgrade all updates every out-of-date worker not already pending for running.
        second_old = Worker.objects.create(
            name="old-box-2", sha="c" * 40, upgrade_error="old error", self_upgrades=True
        )
        resp = admin_client.post("/workers/upgrade/")
        assert (resp.status_code, resp.headers["Location"]) == (302, "/workers/")
        second_old.refresh_from_db()
        current.refresh_from_db()
        unknown.refresh_from_db()
        assert second_old.upgrade_target_sha == running
        assert second_old.upgrade_error == ""
        assert current.upgrade_target_sha == ""
        assert unknown.upgrade_target_sha == ""

    # Abbreviated running_sha hides upgrade buttons and makes POST a no-op.
    third_old = Worker.objects.create(name="old-box-3", sha="d" * 40, self_upgrades=True)
    with override_settings(SWACTORY_IMAGE="image:sha-bbbbbbb", SWACTORY_COMMIT_ID=""):
        assert "Upgrade all" not in page(admin_client, "/workers/")
        assert admin_client.post(f"/workers/{third_old.pk}/upgrade/").status_code == 302
        assert admin_client.post("/workers/upgrade/").status_code == 302
        third_old.refresh_from_db()
        assert third_old.upgrade_target_sha == ""


def test_a_worker_too_old_to_upgrade_itself(admin_client: Client) -> None:
    running = "b" * 40
    too_old = Worker.objects.create(name="ancient", sha="a" * 40)
    with override_settings(SWACTORY_IMAGE=f"image:sha-{running}"):
        html = page(admin_client, "/workers/")
        assert "Upgrade by hand" in html
        assert 'aria-label="Upgrade ancient"' not in html
        assert "Upgrade all" not in html

        # Asking anyway is refused with an error, once.
        resp = admin_client.post(f"/workers/{too_old.pk}/upgrade/", follow=True)
        assert resp.status_code == 200
        assert "ancient can&#x27;t upgrade itself" in resp.content.decode()
        assert "can&#x27;t upgrade itself" not in page(admin_client, "/workers/")

        # Upgrade all passes over it.
        assert admin_client.post("/workers/upgrade/").status_code == 302
        too_old.refresh_from_db()
        assert too_old.upgrade_target_sha == ""
