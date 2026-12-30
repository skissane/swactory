"""Staff-only controller upgrades."""

from dataclasses import asdict

from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST, require_safe

from swactory.core import updates, upgrade, version
from swactory.core.models import UpgradeRecord
from swactory.core.views import check_staff


@never_cache
@require_safe
def page(request: HttpRequest) -> HttpResponse:
    check_staff(request)
    snapshot = upgrade.read_status()
    log, truncated = snapshot.log()
    return render(
        request,
        "core/upgrade.html",
        {
            "snapshot": snapshot,
            "log_text": log,
            "truncated": truncated,
            "history": UpgradeRecord.objects.all()[:20],
            "expected": upgrade.expected_seconds(),
        },
    )


@never_cache
@require_safe
def status(request: HttpRequest) -> JsonResponse:
    check_staff(request)
    snapshot = upgrade.read_status()
    log, truncated = snapshot.log()
    return JsonResponse(
        {
            **asdict(snapshot),
            "elapsed_seconds": snapshot.elapsed_seconds,
            "can_upgrade": snapshot.can_upgrade,
            "log": log,
            "log_truncated": truncated,
            "running_sha": version.running_sha(),
        }
    )


@require_POST
def start(request: HttpRequest) -> HttpResponse:
    check_staff(request)
    try:
        upgrade.request_upgrade(request.user.get_username())
    except OSError:
        return HttpResponse("Could not write the upgrade request. Check the request file mount.", status=503)
    return redirect("upgrade")


@require_POST
def check(request: HttpRequest) -> HttpResponse:
    check_staff(request)
    updates.check_for_update()
    if request.headers.get("HX-Request"):
        if "refresh" in request.POST:
            return HttpResponse(headers={"HX-Refresh": "true"})
        return render(request, "core/_update_badge.html")
    return redirect("upgrade")
