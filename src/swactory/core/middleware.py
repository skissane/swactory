"""The app's middleware."""

from collections.abc import Callable
from typing import Any, override

from django.contrib.auth import middleware
from django.http import HttpRequest, HttpResponseBase


class LoginRequiredMiddleware(middleware.LoginRequiredMiddleware):
    """Sends anonymous requests to the login page, except those to the API.

    The API does its own authentication (see `swactory.api`), and answers 401.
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
        return super().process_view(request, view_func, view_args, view_kwargs)
