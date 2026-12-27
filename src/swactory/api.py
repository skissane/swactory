"""The project's API, made with django-ninja, under /api/.

An endpoint needs a logged-in user unless it says otherwise, as do the API's
own documentation pages. The workers' endpoints need a worker's token instead.
`LoginRequiredMiddleware` leaves the API to this.
"""

from django.contrib.auth.decorators import login_required
from django.http import HttpRequest
from ninja import NinjaAPI
from ninja.security import SessionAuth

from swactory.core.worker_api import router as worker_router

api = NinjaAPI(title="swactory", auth=SessionAuth(), docs_decorator=login_required)
api.add_router("/worker", worker_router)


@api.get("/health", auth=None)
def health(request: HttpRequest) -> dict[str, str]:
    """Whether the server is up."""
    return {"status": "ok"}
