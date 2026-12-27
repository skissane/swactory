"""The app's middleware."""

from collections.abc import Callable
from typing import Any, override

from django.contrib.auth import middleware
from django.http import HttpRequest, HttpResponse, HttpResponseBase


class LoginRequiredMiddleware(middleware.LoginRequiredMiddleware):
    """Sends anonymous requests to the login page, except those to the API.

    The API does its own authentication (see `swactory.api`), and answers 401.
    htmx is told to reload its page, which then goes to the login page, as it
    would otherwise put the login page inside its own.
    """

    @override
    def process_view(
        self,
        request: HttpRequest,
        view_func: Callable[..., HttpResponseBase],
        view_args: tuple[Any, ...],
        view_kwargs: dict[str, Any],
    ) -> HttpResponseBase | None:
        if request.resolver_match is not None and request.resolver_match.app_name == "ninja":
            return None
        response = super().process_view(request, view_func, view_args, view_kwargs)
        if response is not None and request.headers.get("HX-Request") == "true":
            return HttpResponse(status=204, headers={"HX-Refresh": "true"})
        return response
