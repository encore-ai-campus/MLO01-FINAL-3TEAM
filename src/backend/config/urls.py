from django.urls import include, path
from apps.accounts.presentation.views import entry
from apps.tickets.discord_form_intake import discord_form_intake
from apps.preferences.presentation import queue_monitoring

urlpatterns = [
    path("", entry, name="index"),
    path("settings/monitoring/", queue_monitoring.page, name="queue-monitoring"),
    path("api/monitoring/queue-runs/", queue_monitoring.runs, name="queue-monitoring-runs"),
    path("api/monitoring/queue-stages/", queue_monitoring.stages, name="queue-monitoring-stages"),
    path("api/monitoring/validation/<str:tab>/", queue_monitoring.validation, name="queue-monitoring-validation"),
    path("", include("apps.accounts.presentation.urls")),
    path("operator-console/", include("apps.platform_operators.urls")),
    path("api/intake/discord-form", discord_form_intake, name="discord-form-intake"),
    path("", include("apps.tickets.presentation.urls")),
    path("src/pages/", include("config.legacy_urls")),
    path("", include("apps.workspace.urls")),
    path("", include("apps.assignment.presentation.urls")),
    path("", include("apps.preferences.presentation.urls")),
    path("", include("apps.followup.presentation.urls")),
    path("", include("apps.chat.urls")),
]
