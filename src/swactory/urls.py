"""The project's URLs."""

from django.urls import URLPattern, URLResolver, path

from swactory.api import api
from swactory.core import views

urlpatterns: list[URLPattern | URLResolver] = [
    path("", views.index, name="index"),
    path("api/", api.urls),
]
