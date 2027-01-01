"""Takes the screenshots that CI posts to pull requests, into the screenshots directory.

It runs the development server with a database of made-up jobs, and saves PNG
files of its pages with Playwright (the screenshots dependency group).
"""

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from datetime import timedelta
from pathlib import Path

import django
from django.core.management import call_command
from playwright.sync_api import Page, sync_playwright

DIRECTORY = Path("screenshots")
PASSWORD = "only for the screenshots"

LOG = """\
Fetching owner/website#41...
Running the agent in a microVM...
[agent] Read src/website/export.py
[agent] Bash: rg --line-number "content-disposition" src tests
[agent] Safari ignores the download when the header has no filename, so set one.
[agent] Edit src/website/export.py
[agent] Bash: uv run pytest -q tests/test_export.py
[agent] 14 passed in 0.82s
"""

# Runs manage.py with made-up answers about the controller's token and its sign-in, so that nothing calls GitHub.
SERVER = """\
import sys
from datetime import UTC, datetime
import django
from django.core.management import execute_from_command_line
# The dashboard imports the models, so Django has to be set up first.
django.setup()
from swactory.core import dashboard, github
info = github.TokenInfo(
    login="simon",
    name="Simon",
    scopes=["read:org", "repo"],
    expires=datetime(2030, 1, 31, 9, 30, tzinfo=UTC),
    limit="5000",
    remaining="4988",
    resets=datetime(2030, 1, 1, 12, 45, tzinfo=UTC),
)
github.token_info = lambda: info
sign_in = github.SignIn("only-for-the-screenshots", "WDJB-MJHT", "https://github.com/login/device", 900, 3600)
github.start_sign_in = lambda: sign_in
github.finish_sign_in = lambda device_code, interval: github.Wait(interval)
github.list_environments = lambda repository: ["production", "staging"]
dashboard.refresh_snapshots = lambda repositories, **kwargs: dashboard.get_snapshots(repositories)
execute_from_command_line(["manage.py", *sys.argv[1:]])
"""


def add_jobs() -> tuple[int, int]:
    """Make the jobs, and return the running one's ID and the finished one's."""
    # Imported here, as Django must be set up first.
    from django.contrib.auth.models import User  # noqa: PLC0415
    from django.utils import timezone  # noqa: PLC0415

    from swactory.core import jobs  # noqa: PLC0415
    from swactory.core.models import (  # noqa: PLC0415
        GitHubLogin,
        Job,
        Portfolio,
        PortfolioRepository,
        RepositoryOpenItems,
        RepositorySnapshot,
        RepositoryWorkflows,
        UpdateCheck,
        Worker,
    )

    user = User.objects.create_superuser("simon", password=PASSWORD)
    GitHubLogin.objects.create(token="gho_only-for-the-screenshots", signed_in_by=user)
    now = timezone.now()
    UpdateCheck.objects.create(
        pk=1,
        checked_at=now,
        running_sha=os.environ["SWACTORY_COMMIT_ID"],
        latest_sha="c35e089a" * 5,
        ahead_by=3,
        image_published=True,
    )
    directory = Path(os.environ["SWACTORY_UPGRADE_DIR"])
    started = now - timedelta(days=1)
    (directory / "request").write_text(json.dumps({"requested_at": started.isoformat(), "requested_by": user.username}))
    (directory / "status.json").write_text(
        json.dumps(
            {
                "state": "ok",
                "preflight": {"ok": True},
                "started_at": started.isoformat(),
                "finished_at": (started + timedelta(seconds=48)).isoformat(),
                "exit_code": 0,
                "from_sha": "7b89a240" * 5,
                "to_sha": os.environ["SWACTORY_COMMIT_ID"],
            }
        )
    )
    (directory / "upgrade.log").write_text("Installed the controller release.\nController healthy.")
    contents = {"Shop": ["owner/website", "owner/tools", "partner/payments"], "Side projects": ["simon/garden"]}
    for name, repositories in contents.items():
        portfolio = Portfolio.objects.create(name=name)
        for repository in repositories:
            PortfolioRepository.objects.create(portfolio=portfolio, name=repository)
    RepositoryOpenItems.objects.create(
        repository="owner/website",
        fetched_at=now,
        pages={
            "pullRequests": {
                "items": [
                    {"number": 82, "title": "Show delivery dates at checkout", "draft": True, "checks": "PENDING"},
                    {"number": 79, "title": "Update translations", "checks": "SUCCESS"},
                ],
            },
            "issues": {
                "items": [
                    {
                        "number": 81,
                        "title": "Keep the shopping basket when a customer signs in from the checkout page",
                        "labels": ["bug", "checkout"],
                    },
                    {"number": 76, "title": "Add a link to the returns policy"},
                ],
            },
        },
    )
    RepositoryWorkflows.objects.create(
        repository="owner/website",
        fetched_at=now,
        workflows_meta={
            ".github/workflows/deploy.yml": {"id": 101, "state": "active", "name": "Deploy"},
            ".github/workflows/pr-fixes.yml": {"id": 102, "state": "active", "name": "PR Fixes"},
            ".github/workflows/nightly.yml": {"id": 103, "state": "disabled_inactivity", "name": "Nightly audit"},
        },
        runs={
            "deploy.yml": {
                "etag": '"deploy-etag"',
                "branch": "main",
                "latest": {
                    "status": "completed",
                    "conclusion": "success",
                    "bucket": "passed",
                    "label": "Success",
                    "url": "https://github.com/owner/website/actions/runs/501",
                    "created_at": now.isoformat(),
                    "event": "workflow_dispatch",
                },
                "counts": {"success": 18, "failure": 2},
                "total": 20,
            },
            "pr-fixes.yml": {"etag": '"pr-etag"', "branch": "main", "latest": None, "counts": {}, "total": 0},
            "nightly.yml": {
                "etag": '"nightly-etag"',
                "branch": "main",
                "latest": {
                    "status": "completed",
                    "conclusion": "failure",
                    "bucket": "failed",
                    "label": "Failure",
                    "url": "https://github.com/owner/website/actions/runs/499",
                    "created_at": (now - timedelta(days=65)).isoformat(),
                    "event": "schedule",
                },
                "counts": {"success": 12, "failure": 3, "cancelled": 1},
                "total": 16,
            },
        },
    )
    fetched = now - timedelta(minutes=2)
    RepositorySnapshot.objects.create(
        repository="owner/website",
        default_branch="main",
        commit_count=142,
        latest_commit_sha="a1b2c3d" + "0" * 33,
        latest_commit_url=f"https://github.com/owner/website/commit/{'a1b2c3d' + '0' * 33}",
        latest_commit_at=now - timedelta(hours=3),
        checks_state="PENDING",
        checks=[
            {
                "name": "ci / lint",
                "kind": "check_run",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "bucket": "passed",
                "url": "https://github.com/owner/website/runs/101",
            },
            {
                "name": "ci / test",
                "kind": "check_run",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "bucket": "passed",
                "url": "https://github.com/owner/website/runs/102",
            },
            {
                "name": "ci / screenshots",
                "kind": "check_run",
                "status": "IN_PROGRESS",
                "conclusion": "",
                "bucket": "pending",
                "url": "https://github.com/owner/website/runs/103",
            },
        ],
        checks_total_count=3,
        open_prs=2,
        open_issues=2,
        workflows=[
            {
                "file": "deploy.yml",
                "name": "Deploy",
                "has_schedule": False,
                "has_dispatch": True,
                "inputs": [
                    {
                        "name": "environment",
                        "description": "Target deployment environment",
                        "required": True,
                        "default": "staging",
                        "type": "environment",
                        "options": [],
                    },
                    {
                        "name": "mode",
                        "description": "Rollout strategy",
                        "required": True,
                        "default": "rolling",
                        "type": "choice",
                        "options": ["rolling", "canary", "recreate"],
                    },
                    {
                        "name": "dry_run",
                        "description": "Plan changes without deploying",
                        "required": False,
                        "default": False,
                        "type": "boolean",
                        "options": [],
                    },
                    {
                        "name": "reason",
                        "description": "Optional note for the deployment log",
                        "required": False,
                        "default": None,
                        "type": "string",
                        "options": [],
                    },
                ],
            },
            {
                "file": "nightly.yml",
                "name": "Nightly audit",
                "has_schedule": True,
                "has_dispatch": False,
                "inputs": [],
            },
            {
                "file": "pr-fixes.yml",
                "name": "PR Fixes",
                "has_schedule": False,
                "has_dispatch": True,
                "inputs": [],
            },
        ],
        has_repoutils=True,
        repoutils_version="0.7.0",
        fetched_at=fetched,
    )
    RepositorySnapshot.objects.create(
        repository="owner/tools",
        default_branch="main",
        commit_count=68,
        latest_commit_sha="9f8e7d6" + "0" * 33,
        latest_commit_url=f"https://github.com/owner/tools/commit/{'9f8e7d6' + '0' * 33}",
        latest_commit_at=now - timedelta(days=1),
        checks_state="FAILURE",
        checks=[
            {
                "name": "ci / test",
                "kind": "check_run",
                "status": "COMPLETED",
                "conclusion": "FAILURE",
                "bucket": "failed",
                "url": "https://github.com/owner/tools/runs/201",
            },
            {
                "name": "ci / lint",
                "kind": "check_run",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "bucket": "passed",
                "url": "https://github.com/owner/tools/runs/202",
            },
        ],
        checks_total_count=2,
        open_prs=1,
        open_issues=4,
        has_repoutils=True,
        repoutils_version="0.7.0",
        fetched_at=fetched,
    )
    RepositorySnapshot.objects.create(
        repository="partner/payments",
        is_archived=True,
        default_branch="main",
        commit_count=310,
        latest_commit_sha="1234567" + "0" * 33,
        latest_commit_url=f"https://github.com/partner/payments/commit/{'1234567' + '0' * 33}",
        latest_commit_at=now - timedelta(days=180),
        checks_state="",
        checks=[],
        checks_total_count=0,
        open_prs=0,
        open_issues=0,
        has_repoutils=False,
        repoutils_version="",
        fetched_at=fetched,
    )
    mac = Worker.objects.create(
        name="mac-mini",
        last_seen_at=now,
        sha=os.environ["SWACTORY_COMMIT_ID"],
        repoutils_version="0.7.0",
        version_reported_at=now,
        max_jobs=2,
        isolate=True,
    )
    linux = Worker.objects.create(
        name="linux-box",
        last_seen_at=now,
        sha="b" * 40,
        repoutils_version="0.6.0",
        version_reported_at=now,
        max_jobs=1,
        isolate=False,
        linger_off=True,
    )
    Worker.objects.create(
        name="old-laptop",
        last_seen_at=now - timedelta(days=9),
        enabled=False,
        settings_error="Isolated mode needs Apple silicon on macOS; switch this worker to on-host.",
    )

    def submit(command: str, target: str, harness: str = "claude", **options: str | bool) -> Job:
        url = f"https://github.com/owner/{target}"
        return jobs.submit(command=command, url=url, harness=harness, requested_by=user, **options)

    def run(
        worker: Worker,
        log: str,
        minutes: int,
        ending: jobs.Ending | None = None,
        *,
        repoutils_resolved: str = "0.7.0",
    ) -> Job:
        """Run the job that was just submitted."""
        lease = f"lease {Job.objects.count()}"
        job = jobs.claim(worker, lease)
        assert job is not None
        start = now - timedelta(minutes=minutes)
        lines = [jobs.Line(i, start + timedelta(seconds=7 * i), text) for i, text in enumerate(log.splitlines())]
        jobs.update(job.pk, worker, lease, lines, ending, repoutils_resolved=repoutils_resolved)
        times = {"created_at": start, "started_at": start}
        if ending is not None:
            times["finished_at"] = start + timedelta(minutes=9, seconds=41)
        Job.objects.filter(pk=job.pk).update(**times)
        return job

    submit("plan-issue", "website/issues/41", "codex", effort="high")
    result = "Posted plan to https://github.com/owner/website/issues/41#issuecomment-1\n\nCost: $0.42"
    finished = run(linux, LOG, 58, jobs.Ending(0, result))
    submit("review-pr", "tools/pull/12", "agy")
    run(mac, LOG, 31, jobs.Ending(1, ""))
    submit(
        "implement-issue",
        "website/issues/41",
        plan=True,
        review=True,
        repoutils_source="main",
    )
    running = run(
        mac,
        LOG,
        4,
        repoutils_resolved="a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2",
    )
    submit("plan-issue", "tools/issues/13")
    jobs.cancel(run(linux, LOG, 2).pk)
    submit("review-pr", "website/pull/42", "codex")
    return running.pk, finished.pk


def take(page: Page, url: str, running: int, finished: int) -> None:
    def save(name: str) -> None:
        page.screenshot(path=DIRECTORY / f"{name}.png", full_page=True)

    page.goto(f"{url}/login/")
    save("01-login")
    page.fill("[name=username]", "simon")
    page.fill("[name=password]", PASSWORD)
    page.click("main button")
    page.wait_for_url(f"{url}/")
    save("02-jobs")
    page.goto(f"{url}/jobs/new/")
    save("03-new-job")
    page.goto(f"{url}/jobs/{running}/")
    save("04-running-job")
    page.emulate_media(color_scheme="dark")
    page.goto(f"{url}/jobs/{finished}/")
    save("05-finished-job-dark")
    page.emulate_media(color_scheme="light")
    page.goto(f"{url}/workers/")
    save("06-workers")
    page.get_by_label("Edit mac-mini").click()
    save("23-edit-worker")
    page.goto(f"{url}/portfolios/")
    save("07-portfolios")
    page.get_by_label("Edit Shop").click()
    save("08-edit-portfolio")
    page.goto(f"{url}/portfolios/")
    page.get_by_role("link", name="Shop", exact=True).click()
    page.locator(".dashboard-table").wait_for()
    save("16-portfolio-dashboard")
    # htmx has set up the refreshed table once it has settled, which is after the button is enabled again.
    with page.expect_event("console", lambda message: message.text == "settled"):
        page.evaluate("document.body.addEventListener('htmx:afterSettle', () => console.log('settled'), {once: true})")
        page.get_by_role("button", name="Refresh now").click()
    pulls = page.get_by_label("2 open pull requests in owner/website")
    # A load that fails can be retried by clicking the count again.
    page.route("**/open-items/", lambda route: route.fulfill(status=500), times=1)
    pulls.click()
    page.get_by_text("Couldn't load the items", exact=False).wait_for()
    pulls.click()
    page.get_by_text("Show delivery dates", exact=False).wait_for()
    save("18-open-items")
    page.get_by_label("2 open issues in owner/website").click()
    page.get_by_text("Keep the shopping basket", exact=False).wait_for()
    save("20-open-issues")
    page.get_by_label("3 workflows in owner/website").click()
    page.get_by_text("Nightly audit", exact=False).wait_for()
    save("21-repository-workflows")
    page.get_by_role("link", name="Run workflow").first.click()
    page.get_by_role("heading", name="Run Deploy").wait_for()
    save("22-workflow-dispatch")
    page.goto(f"{url}/portfolios/")
    page.get_by_role("link", name="Shop", exact=True).click()
    page.locator(".dashboard-table").wait_for()
    page.get_by_label("2 open issues in owner/website").click()
    page.get_by_text("Keep the shopping basket", exact=False).wait_for()
    page.set_viewport_size({"width": 390, "height": 800})
    save("19-open-items-phone")
    page.set_viewport_size({"width": 1200, "height": 800})
    page.goto(f"{url}/portfolios/settings/")
    save("17-dashboard-settings")
    page.goto(f"{url}/github/")
    save("09-github")
    page.get_by_role("button", name="Sign out").click()
    page.get_by_role("button", name="Sign in to GitHub").click()
    page.get_by_text("WDJB-MJHT").wait_for()
    save("10-github-sign-in")
    page.get_by_role("link", name="API", exact=True).click()
    page.locator(".opblock").first.wait_for()
    save("11-api")
    page.goto(f"{url}/admin/")
    save("12-admin")
    page.goto(f"{url}/admin/core/job/")
    save("13-admin-jobs")
    page.goto(f"{url}/upgrade/")
    save("15-upgrade")
    page.set_viewport_size({"width": 390, "height": 800})
    page.goto(f"{url}/jobs/{running}/")
    save("14-running-job-phone")


def wait_for_server(port: int) -> None:
    for _ in range(100):
        with socket.socket() as client:
            if client.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.1)
    raise TimeoutError("The server didn't start.")


def main() -> int:
    DIRECTORY.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as directory:
        os.environ.update(
            DJANGO_SETTINGS_MODULE="swactory.settings",
            SWACTORY_DATA_DIR=directory,
            SWACTORY_UPGRADE_DIR=directory,
            SWACTORY_GITHUB_CLIENT_ID="only-for-the-screenshots",
        )
        django.setup()
        call_command("migrate", verbosity=0)
        running, finished = add_jobs()
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]
        args = [sys.executable, "-c", SERVER, "runserver", "--noreload", f"127.0.0.1:{port}"]
        with subprocess.Popen(args, stderr=subprocess.DEVNULL) as server:
            try:
                wait_for_server(port)
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch()
                    page = browser.new_page(
                        viewport={"width": 1200, "height": 800}, device_scale_factor=2, timezone_id="UTC"
                    )
                    take(page, f"http://127.0.0.1:{port}", running, finished)
                    browser.close()
            finally:
                server.terminate()
    print(f"Saved the screenshots in {DIRECTORY}.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
