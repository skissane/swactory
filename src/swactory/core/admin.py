"""The admin pages for workers and jobs."""

from typing import override

from django.contrib import admin
from django.http import HttpRequest

from swactory.core.models import Job, Worker


@admin.register(Worker)
class WorkerAdmin(admin.ModelAdmin[Worker]):
    list_display = ("name", "enabled", "last_seen_at")
    readonly_fields = ("created_at", "last_seen_at")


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
