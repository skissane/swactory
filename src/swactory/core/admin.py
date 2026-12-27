"""The admin pages for portfolios, workers and jobs."""

from typing import override

from django.contrib import admin, messages
from django.db.models import QuerySet
from django.http import HttpRequest, HttpResponse
from django.template.response import TemplateResponse
from django.utils.cache import add_never_cache_headers

from swactory.core import worker_tokens
from swactory.core.forms import PortfolioRepositoryForm
from swactory.core.models import Job, Portfolio, PortfolioRepository, Worker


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


@admin.register(Portfolio)
class PortfolioAdmin(admin.ModelAdmin[Portfolio]):
    list_display = ("name", "repository_names")
    search_fields = ("name", "repositories__name")
    inlines = (PortfolioRepositoryInline,)

    @override
    def get_queryset(self, request: HttpRequest) -> QuerySet[Portfolio]:
        return super().get_queryset(request).prefetch_related("repositories")

    @admin.display(description="Repositories")
    def repository_names(self, portfolio: Portfolio) -> str:
        return ", ".join(str(repository) for repository in portfolio.repositories.all())


@admin.register(Worker)
class WorkerAdmin(admin.ModelAdmin[Worker]):
    list_display = ("name", "enabled", "has_token", "last_seen_at")
    readonly_fields = ("created_at", "last_seen_at", "has_token")
    actions = ("issue_token", "revoke_tokens")

    @admin.display(boolean=True, description="Has a token")
    def has_token(self, worker: Worker) -> bool:
        return worker.token_hash is not None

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
    list_filter = ("status", "command", "worker")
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
