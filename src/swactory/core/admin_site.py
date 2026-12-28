"""The admin site, whose header shows the running commit, as the other pages' header does."""

from typing import Any, override

from django.contrib import admin
from django.http import HttpRequest
from django.utils.html import format_html
from django.utils.safestring import SafeString

from swactory.core import version

SITE_NAME = "swactory"

# The admin's own header colour, so the commit matches the site name in both
# the light and dark themes.
_TEXT_STYLE = "color: var(--header-branding-color);"


def build_site_header(*, sha: str, link: bool) -> SafeString:
    """The site name, followed by the commit ``sha``, if known (as a link to it on GitHub when ``link``)."""
    if not sha:
        return format_html("{}", SITE_NAME)
    if link:
        return format_html(
            '{} <code style="{}"><a href="{}" target="_blank" rel="noopener noreferrer" title="{}" style="{}">'
            "{}</a></code>",
            SITE_NAME,
            _TEXT_STYLE,
            version.commit_url(sha),
            sha,
            _TEXT_STYLE,
            version.short_sha(sha),
        )
    return format_html('{} <code style="{}" title="{}">{}</code>', SITE_NAME, _TEXT_STYLE, sha, version.short_sha(sha))


class SwactoryAdminSite(admin.AdminSite):
    """The admin site, installed as admin.site by SwactoryAdminConfig. Its header
    depends on whether the visitor is logged in, so it's built per request rather
    than set once on the shared site object."""

    site_title = SITE_NAME
    index_title = "Administration"

    @override
    def each_context(self, request: HttpRequest) -> dict[str, Any]:
        context = super().each_context(request)
        context["site_header"] = build_site_header(sha=version.running_sha(), link=request.user.is_authenticated)
        return context
