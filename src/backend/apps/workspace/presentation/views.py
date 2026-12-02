from datetime import datetime, time

from django.http import JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_GET

from apps.accounts.presentation.views import session_token
from apps.accounts.services import current_actor, require_voc
from apps.analytics.repository import staff_completed_days
from config.database import read_snapshot


def render_page(request, template_name, active, context=None):
    actor = current_actor(session_token(request))
    require_voc(actor)
    return render(request, template_name, {"actor": actor, "active": active, **(context or {})})


@require_GET
def home(request):
    return render_page(request, "workspace/home.html", "home", {
        "performance_today": timezone.localdate().isoformat(),
    })


@require_GET
def performance(request):
    with read_snapshot() as cursor:
        actor = current_actor(session_token(request), cursor)
        require_voc(actor)
        now = timezone.now()
        start = timezone.localdate(now).replace(day=1)
        zone = timezone.get_default_timezone()
        counts = staff_completed_days(
            cursor, actor["company_id"], actor["staff_user_id"],
            datetime.combine(start, time.min, zone), now,
        )
    return JsonResponse({"counts": {day.isoformat(): count for day, count in counts}})
