from django.contrib.admin.apps import AdminConfig


class SwactoryAdminConfig(AdminConfig):
    """Replaces django.contrib.admin in INSTALLED_APPS, to make admin.site a SwactoryAdminSite."""

    default_site = "swactory.core.admin_site.SwactoryAdminSite"
