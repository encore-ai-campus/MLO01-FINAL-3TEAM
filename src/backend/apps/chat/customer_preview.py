"""Staff-only preview of the evidence available to customer responses."""
from django.db import connection
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods

from apps.semantic import Unavailable
from config.http import DeskError
from . import access, customer_policy
from .views import QuestionForm


@never_cache
@require_http_methods(["GET", "POST"])
@sensitive_post_parameters("question")
@access.management
def preview(request, actor):
    company = actor["company_id"]
    with connection.cursor() as cursor:
        enabled = customer_policy.available(cursor)
    form = QuestionForm(request.POST if request.method == "POST" else None)
    results, changed = None, False
    if enabled and form.is_valid():
        # Do not accept a company, a list of version IDs or an audience from the client.
        try:
            matches = customer_policy.search(company, form.cleaned_data["question"])
        except Unavailable as exc:
            raise DeskError(503, "POLICY_SEARCH_UNAVAILABLE", "고객용 근거를 검색할 수 없습니다. 잠시 후 다시 시도해 주세요.") from exc
        with connection.cursor() as cursor:
            current, _, visit = access.verified_identity(request, cursor)
            if current["company_id"] != company or request.policy_visit != visit:
                raise DeskError(403, "POLICY_SCOPE_CHANGED", "문서 관리 권한을 다시 확인해 주세요.")
        if matches and not customer_policy.still_allowed(company, matches):
            changed = True
        else:
            results = [{"title": item["title"], "heading": item["heading_path"],
                        "snippet": item["body_text"][:240]} for item in matches]
    return render(request, "chat/customer_preview.html", {
        "actor": actor, "active": "settings", "management_section": "policy",
        "enabled": enabled, "form": form, "results": results, "changed": changed,
    })
