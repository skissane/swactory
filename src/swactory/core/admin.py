"""The admin pages for portfolios, workers and jobs."""

import re
from contextlib import suppress
from typing import Any, override

from django.conf import settings
from django.contrib import admin, messages
from django.core.exceptions import ValidationError
from django.db.models import QuerySet
from django.forms.models import BaseInlineFormSet
from django.http import HttpRequest, HttpResponse
from django.template.loader import render_to_string
from django.template.response import TemplateResponse
from django.utils import timezone
from django.utils.cache import add_never_cache_headers

from swactory.core import github, version, worker_tokens
from swactory.core.forms import PortfolioRepositoryForm, clean_repository
from swactory.core.models import (
    DashboardSettings,
    Job,
    Portfolio,
    PortfolioRepository,
    RepositorySnapshot,
    UpgradeRecord,
    Worker,
)


class PortfolioRepositoryInline(admin.TabularInline[PortfolioRepository, Portfolio]):
    """Adds and deletes repositories. It can't change one into another, which is too easy to do by accident."""

    model = PortfolioRepository
    form = PortfolioRepositoryForm
    extra = 0
    verbose_name = "repository"
    verbose_name_plural = "repositories"

    class Media:
        css = {"all": ["core/admin.css"]}

    @override
    def has_change_permission(self, request: HttpRequest, obj: Portfolio | None = None) -> bool:
        return False

    @override
    def get_formset(
        self, request: HttpRequest, obj: Portfolio | None = None, **kwargs: Any
    ) -> type[BaseInlineFormSet[PortfolioRepository, Portfolio, Any]]:
        problems = getattr(request, "repository_problems", {})
        form = type("CheckedRepositoryForm", (PortfolioRepositoryForm,), {"problems": problems})
        return super().get_formset(request, obj, **{"form": form, **kwargs})


def _posted_repositories(request: HttpRequest) -> list[str]:
    """The valid names in the inline's new rows, which are the only ones with a name field."""
    names = []
    for key, text in request.POST.items():
        if re.fullmatch(r"repositories-[0-9]+-name", key):
            with suppress(ValidationError):
                names.append(clean_repository(str(text).strip()))
    return names


@admin.register(Portfolio)
class PortfolioAdmin(admin.ModelAdmin[Portfolio]):
    list_display = ("name", "repository_names")
    search_fields = ("name", "repositories__name")
    inlines = (PortfolioRepositoryInline,)

    @override
    def get_queryset(self, request: HttpRequest) -> QuerySet[Portfolio]:
        return super().get_queryset(request).prefetch_related("repositories")

    @override
    def changeform_view(
        self,
        request: HttpRequest,
        object_id: str | None = None,
        form_url: str = "",
        extra_context: dict[str, Any] | None = None,
    ) -> HttpResponse:
        # Django validates the forms in a transaction, which must not wait for GitHub.
        if request.method == "POST":
            request.repository_problems = github.find_problems(_posted_repositories(request))  # type: ignore[attr-defined]
        return super().changeform_view(request, object_id, form_url, extra_context)

    @admin.display(description="Repositories")
    def repository_names(self, portfolio: Portfolio) -> str:
        return ", ".join(str(repository) for repository in portfolio.repositories.all())


@admin.register(Worker)
class WorkerAdmin(admin.ModelAdmin[Worker]):
    list_display = (
        "name",
        "enabled",
        "max_jobs",
        "isolate",
        "settings_error",
        "has_token",
        "has_service_token",
        "commit",
        "bundled_repoutils",
        "last_seen_at",
    )
    readonly_fields = (
        "created_at",
        "last_seen_at",
        "has_token",
        "commit",
        "bundled_repoutils",
        "version_reported_at",
        "settings_error",
        "settings_updated_at",
        "upgrade_target_sha",
        "upgrade_requested_at",
        "upgrade_error",
        "self_upgrades",
        "linger_off",
    )
    actions = ("issue_token", "revoke_tokens")

    @override
    def save_model(self, request: HttpRequest, obj: Worker, form: Any, change: bool) -> None:
        if any(field in form.changed_data for field in ("max_jobs", "isolate")):
            obj.settings_updated_at = timezone.now()
            obj.settings_error = ""
        super().save_model(request, obj, form, change)

    @admin.display(ordering="sha")
    def commit(self, worker: Worker) -> str:
        return render_to_string(
            "core/_worker_commit.html",
            {"worker": worker, "commit_base": settings.SWACTORY_COMMIT_URL_BASE, "running_sha": version.running_sha()},
        )

    @admin.display(ordering="repoutils_version")
    def bundled_repoutils(self, worker: Worker) -> str:
        return worker.repoutils_version or "unknown"

    @admin.display(boolean=True, description="Has a token")
    def has_token(self, worker: Worker) -> bool:
        return worker.token_hash is not None

    @admin.display(boolean=True, description="Has a service token")
    def has_service_token(self, worker: Worker) -> bool:
        return bool(worker.cf_access_client_id)

    @admin.action(description="Issue a new token for the selected worker", permissions=["change"])
    def issue_token(self, request: HttpRequest, queryset: QuerySet[Worker]) -> HttpResponse | None:
        if len(queryset) != 1:
            self.message_user(request, "Select one worker to issue a token for.", messages.ERROR)
            return None
        worker = queryset[0]
        context = {
            **self.admin_site.each_context(request),
            "title": "New worker token",
            "worker": worker,
            "token": worker_tokens.issue(worker),
        }
        response = TemplateResponse(request, "admin/core/worker/token.html", context)
        add_never_cache_headers(response)
        return response

    @admin.action(description="Revoke the selected workers' tokens", permissions=["change"])
    def revoke_tokens(self, request: HttpRequest, queryset: QuerySet[Worker]) -> None:
        revoked = sum(worker_tokens.revoke(worker) for worker in queryset)
        self.message_user(request, f"Tokens revoked: {revoked}.")


@admin.register(Job)
class JobAdmin(admin.ModelAdmin[Job]):
    """Read-only, as only `swactory.core.jobs` may make or change a job."""

    list_display = ("id", "command", "url", "status", "worker", "created_at")
    list_filter = ("status", "command", "repoutils_source", "worker")
    list_select_related = ("worker",)
    # The lease is a secret.
    exclude = ("lease",)

    @override
    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    @override
    def has_change_permission(self, request: HttpRequest, obj: Job | None = None) -> bool:
        return False

    @override
    def has_delete_permission(self, request: HttpRequest, obj: Job | None = None) -> bool:
        return False


@admin.register(UpgradeRecord)
class UpgradeRecordAdmin(admin.ModelAdmin[UpgradeRecord]):
    list_display = ("started_at", "outcome", "duration_seconds", "requested_by")

    @override
    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    @override
    def has_change_permission(self, request: HttpRequest, obj: UpgradeRecord | None = None) -> bool:
        return False

    @override
    def has_delete_permission(self, request: HttpRequest, obj: UpgradeRecord | None = None) -> bool:
        return False


@admin.register(RepositorySnapshot)
class RepositorySnapshotAdmin(admin.ModelAdmin[RepositorySnapshot]):
    list_display = (
        "repository",
        "default_branch",
        "checks_state",
        "open_prs",
        "open_issues",
        "has_repoutils",
        "repoutils_version",
        "is_archived",
        "fetched_at",
        "error",
    )

    @override
    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    @override
    def has_change_permission(self, request: HttpRequest, obj: RepositorySnapshot | None = None) -> bool:
        return False

    @override
    def has_delete_permission(self, request: HttpRequest, obj: RepositorySnapshot | None = None) -> bool:
        return False


@admin.register(DashboardSettings)
class DashboardSettingsAdmin(admin.ModelAdmin[DashboardSettings]):
    list_display = ("__str__", "cache_ttl_minutes", "job_history_days")

    @override
    def has_add_permission(self, request: HttpRequest) -> bool:
        return not DashboardSettings.objects.exists() and super().has_add_permission(request)

    @override
    def has_delete_permission(self, request: HttpRequest, obj: DashboardSettings | None = None) -> bool:
        return False
