import json
import os
from urllib.parse import urlencode
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.http import require_GET, require_http_methods

from apps.accounts.presentation.views import session_token
from apps.accounts.services import current_actor
from config.http import DeskError

TABS = (("channel", "채널 이벤트 검증"), ("load", "600건/초 산정·부하 검증"), ("compare", "Kafka 사용·미사용 성능 비교"), ("processing", "처리·저장 검증"))
SIZES = (100, 1000, 5000, 40000, 100000, 300000)


def monitoring_actor(request):
    actor = current_actor(session_token(request))
    if not actor["can_view_engineering"]:
        raise DeskError(403, "MONITORING_FORBIDDEN", "모니터링 권한이 필요합니다.")
    return actor


def monitoring_context(request):
    tab = request.GET.get("tab", "compare")
    return {
        "tab": tab if tab in dict(TABS) else "compare", "tabs": TABS,
        "enabled": bool(os.getenv("VOC_QUEUE_EXPERIMENT_URL")),
        "sizes": [(str(count), f"{count:,}건") for count in SIZES],
    }


@require_GET
def page(request):
    monitoring_actor(request)
    params = {"view": "validation", "tab": monitoring_context(request)["tab"]}
    if request.GET.get("id"):
        params["id"] = request.GET["id"]
    return redirect(reverse("preferences:lineage") + "?" + urlencode(params))


@require_http_methods(["GET", "POST"])
def runs(request):
    monitoring_actor(request)
    root = os.getenv("VOC_QUEUE_EXPERIMENT_URL", "").rstrip("/")
    unavailable = {"error": "실험 서비스에 연결할 수 없습니다."}
    if not root:
        return JsonResponse(unavailable, status=503)
    data = None
    if request.method == "POST":
        mode, count = request.POST.get("mode"), request.POST.get("count")
        if mode not in ("kafka", "postgres") or count not in {str(size) for size in SIZES}:
            return JsonResponse({"error": "처리 경로와 문의 건수를 확인해 주세요."}, status=422)
        data = json.dumps({"mode": mode, "count": int(count)}).encode()
    return proxy(root + "/runs", request.method, data)


@require_http_methods(["GET", "POST"])
def validation(request, tab):
    monitoring_actor(request)
    root = os.getenv("VOC_QUEUE_EXPERIMENT_URL", "").rstrip("/")
    if not root or tab not in {"channel", "load", "processing", "quality"}:
        return JsonResponse({"error": "사용할 수 없는 실험 경로입니다."}, status=404)
    url = root + "/validation/" + tab
    data = None
    if request.method == "GET":
        url += "?" + urlencode({"id": request.GET.get("id", "")})
    elif tab == "channel":
        data = json.dumps({key: request.POST.get(key, "") for key in ("channel", "action", "id")}).encode()
    elif tab == "processing":
        data = json.dumps({key: request.POST.get(key, "") for key in ("id", "kind")}).encode()
    elif tab == "quality":
        return JsonResponse({"error": "품질 기록은 조회만 지원합니다."}, status=405)
    else:
        try:
            data = json.dumps({key: int(request.POST.get(key, "")) for key in ("rate", "duration")}).encode()
        except ValueError:
            return JsonResponse({"error": "입력률과 시간을 확인해 주세요."}, status=422)
    return proxy(url, request.method, data)


@require_GET
def stages(request):
    monitoring_actor(request)
    root = os.getenv("VOC_QUEUE_EXPERIMENT_URL", "").rstrip("/")
    if not root:
        return JsonResponse({"error": "실험 서비스에 연결할 수 없습니다."}, status=503)
    url = root + "/stages?" + urlencode({"id":request.GET.get("id", "")})
    return proxy(url, request.method, None, timeout=45)


def proxy(url, method, data, *, timeout=5):
    unavailable = {"error": "실험 서비스에 연결할 수 없습니다."}
    req = Request(url, data=data, headers={"Content-Type": "application/json"}, method=method)
    try:
        with urlopen(req, timeout=timeout) as response:
            return JsonResponse(json.load(response), status=response.status)
    except HTTPError as error:
        with error:
            try:
                return JsonResponse(json.load(error), status=error.code)
            except ValueError:
                return JsonResponse(unavailable, status=503)
    except (URLError, TimeoutError, ValueError):
        return JsonResponse(unavailable, status=503)
