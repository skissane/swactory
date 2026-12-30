"""upgrade.js in a browser, with the controller's answers faked.

It needs the screenshots group, which `just test` doesn't install:
run it with `uv run --group screenshots pytest tests/test_upgrade_js.py`.
SWACTORY_TEST_CHROMIUM names a Chromium to use instead of Playwright's own.
"""

import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

# Untyped here, as mypy runs without the screenshots group.
sync_api: Any = pytest.importorskip("playwright.sync_api")
Page = Route = Any

ORIGIN = "http://swactory.test"
SCRIPT = Path(__file__).parents[1] / "src/swactory/core/static/core/upgrade.js"
NEW = "c" * 40
PAGE = """<!DOCTYPE html>
<section id="upgrade" data-status="/upgrade/status/" data-health="/healthz/" data-expected="120">
<strong id="state">Running</strong> <span id="elapsed">0</span>
<p hidden id="slow"></p><p hidden id="truncated"></p><pre id="upgrade-log"></pre>
</section>
<script src="/upgrade.js"></script>
"""


class Controller:
    """What the faked controller answers, which a test changes as the upgrade goes on."""

    def __init__(self) -> None:
        self.status: dict[str, object] | None = {
            "state": "running",
            "elapsed_seconds": 5,
            "log": "",
            "log_truncated": False,
        }
        self.health: tuple[int, dict[str, str]] = (503, {"status": "error", "reason": "unapplied migrations"})
        self.loads = 0

    def route(self, route: sync_api.Route) -> None:
        path = route.request.url.removeprefix(ORIGIN)
        if path == "/upgrade/":
            self.loads += 1
            route.fulfill(body=PAGE, content_type="text/html")
        elif path == "/upgrade.js":
            route.fulfill(path=SCRIPT, content_type="text/javascript")
        elif path == "/upgrade/status/":
            if self.status is None:
                route.fulfill(status=502, body="Bad gateway")
            else:
                route.fulfill(body=json.dumps(self.status), content_type="application/json")
        else:
            status, body = self.health
            route.fulfill(status=status, body=json.dumps(body), content_type="application/json")


@pytest.fixture
def browser_page() -> Iterator[sync_api.Page]:
    with sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.environ.get("SWACTORY_TEST_CHROMIUM") or None)
        try:
            yield browser.new_page()
        finally:
            browser.close()


@pytest.fixture
def controller(browser_page: sync_api.Page) -> Controller:
    fake = Controller()
    browser_page.route(f"{ORIGIN}/**", fake.route)
    browser_page.goto(f"{ORIGIN}/upgrade/")
    return fake


def test_failure_while_unhealthy(browser_page: sync_api.Page, controller: Controller) -> None:
    """The status endpoint reports a failure, which shows although /healthz/ never succeeds."""
    controller.status = None
    browser_page.wait_for_function("document.getElementById('state').textContent.includes('restart')")
    controller.status = {"state": "failed", "to_sha": NEW}
    browser_page.wait_for_timeout(2500)
    assert controller.loads == 2


def test_success_waits_for_new_commit(browser_page: sync_api.Page, controller: Controller) -> None:
    controller.status = {"state": "ok", "to_sha": NEW}
    controller.health = (200, {"status": "ok", "commit": "b" * 40})
    browser_page.wait_for_function("document.getElementById('state').textContent.includes('new controller')")
    assert controller.loads == 1
    controller.health = (200, {"status": "ok", "commit": NEW})
    browser_page.wait_for_timeout(2500)
    assert controller.loads == 2
