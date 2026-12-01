from django.urls import include, path
from apps.accounts.presentation.views import entry

urlpatterns = [
    path("", entry, name="index"),
    path("", include("apps.accounts.presentation.urls")),
    path("operator-console/", include("apps.platform_operators.urls")),
    path("", include("apps.tickets.presentation.urls")),
    path("src/pages/", include("config.legacy_urls")),
    path("", include("apps.workspace.urls")),
    path("", include("apps.assignment.presentation.urls")),
    path("", include("apps.preferences.presentation.urls")),
    path("", include("apps.followup.presentation.urls")),
    path("", include("apps.chat.urls")),
]
