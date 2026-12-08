import json

from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_GET, require_POST

from apps.accounts.presentation.views import session_token
from apps.accounts.roles import can_engineer
from apps.accounts.services import current_actor
from config.http import DeskError

from .. import canary


def deployment_actor(request):
    actor = current_actor(session_token(request))
    if not can_engineer(actor.get("role")):
        raise DeskError(403, "CANARY_FORBIDDEN", "Canary 배포 설정에 접근할 수 없습니다.")
    return actor


def request_data(request):
    try:
        data = json.loads(request.body) if request.content_type == "application/json" else None
    except (ValueError, UnicodeDecodeError):
        data = None
    if not isinstance(data, dict):
        raise DeskError(422, "INVALID_REQUEST", "입력한 설정을 확인해 주세요.")
    return data


@require_GET
def page(request):
    actor = deployment_actor(request)
    company = actor["company_id"]
    models, registry_notice = [], ""
    try:
        snapshot = canary.Deployment(company).status()
    except DeskError as error:
        if error.status == 403:
            raise
        snapshot = {
            "policy": canary.DEFAULT_POLICY, "policy_progress": canary.phase(0), "model_progress": canary.phase(0),
            "can_save_policy": False, "can_save_model": False, "lock_message": error.message,
        }
    try:
        models = canary.registry_versions(company)
    except DeskError as error:
        registry_notice = error.message
    return render(request, "preferences/canary_deployment.html", {
        "actor": actor, "active": "canary_deployment", "snapshot": snapshot, "models": models,
        "registry_notice": registry_notice, "model_tab": request.GET.get("tab") == "model",
    })


@require_GET
def status(request):
    actor = deployment_actor(request)
    return JsonResponse(canary.Deployment(actor["company_id"]).status())


@require_POST
def save_policy(request):
    actor = deployment_actor(request)
    policy = canary.validate_policy(request_data(request))
    result = canary.Deployment(actor["company_id"]).save_policy(policy)
    return JsonResponse(result, status=202 if result["step"] < 3 else 200)


@require_POST
def save_model(request):
    actor = deployment_actor(request)
    data = request_data(request)
    if data.keys() != {"uri"} or not isinstance(data["uri"], str):
        raise DeskError(422, "CANARY_MODEL_UNAVAILABLE", "등록한 모델과 버전 하나를 선택해 주세요.")
    company = actor["company_id"]
    return JsonResponse(canary.Deployment(company).save_model(data["uri"], company), status=202)


@require_POST
def abort(request):
    actor = deployment_actor(request)
    target = request_data(request)
    if (target.keys() != {"uid", "generation", "revision"} or type(target["generation"]) is not int
            or not all(isinstance(target[key], str) and target[key] for key in ("uid", "revision"))):
        raise DeskError(422, "INVALID_REQUEST", "중단할 배포의 상태를 다시 확인해 주세요.")
    return JsonResponse(canary.Deployment(actor["company_id"]).abort(target), status=202)
