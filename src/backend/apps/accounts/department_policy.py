"""Department restrictions narrow the access granted by existing role checks."""

PERMISSION_GROUPS = (
    ("상담 업무", (
        ("tickets", "티켓 목록", "접근 권한이 있는 자사 티켓"),
        ("inbox", "보관함 · 이관 및 검토", "접근 권한이 있는 이관·검토 요청"),
        ("followup", "보관함 · 팔로업", "접근 권한이 있는 후속 업무"),
    )),
    ("운영 및 분석", (
        ("operations", "상담 운영 설정", "메신저 연동·자동 배정 등 자사 운영 설정"),
        ("dashboard", "분석 대시보드", "자사 상담 운영 현황"),
    )),
    ("데이터 및 모델", (
        ("grafana", "Grafana 조회", "TiCats에서 제공하는 Grafana 링크"),
        ("lineage", "데이터 리니지 조회", "자사 데이터 흐름"),
        ("training", "모델 학습", "자사 모델 학습"),
        ("canary", "Canary 배포 설정", "자사 Canary 배포 상태 조회, 승격 조건 및 모델 변경"),
    )),
    ("개인 설정", (
        ("profile", "마이페이지", "화면 접근"),
        ("personal", "개인 설정", "업무 화면과 개인 표시 설정"),
    )),
)
CODES = frozenset(key for _, permissions in PERMISSION_GROUPS for key, _, _ in permissions)
CANARY_ALLOWED = "canary_allowed"


def effective_restrictions(stored_codes):
    restricted = set(stored_codes)
    # Preserve legacy training restrictions unless Canary was explicitly kept enabled.
    if "training" in restricted and CANARY_ALLOWED not in restricted:
        restricted.add("canary")
    return sorted(restricted - {CANARY_ALLOWED})


def stored_restrictions(restricted):
    codes = set(restricted)
    if "training" in codes and "canary" not in codes:
        codes.add(CANARY_ALLOWED)
    return sorted(codes)

ROUTE_RULES = {
    "accounts": {"account": "profile"},
    "preferences": {
        "display": "personal", "home-cards": "personal",
        "replies": "operations", "reply-create": "operations", "reply-edit": "operations",
        "messenger": "operations", "lineage": "lineage", "legacy-lineage": "lineage",
        "model-training": "training", "legacy-model-training": "training",
        "retraining-schedule": "training", "model-review": "training", "training-recent": "training",
        "training-detail": "training", "training-status": "training", "training-stop": "training",
        "canary-deployment": "canary", "canary-status": "canary",
        "canary-model": "canary", "canary-policy": "canary",
    },
    "workspace": {
        "analytics": "dashboard", "inbox": "inbox", "request": "inbox",
        "inbox-read": "inbox", "inbox-reply": "inbox",
    },
    "assignment": {"common": "operations", "team": "operations", "index": "operations", "category-routes": "operations", "policy": "operations",
                   "ticket-category": "tickets"},
}


def route_permission(match):
    if match is None:
        return None
    if match.namespace == "followup":
        return "followup"
    if match.namespace == "tickets":
        if match.route.startswith("api/ticket-requests"):
            return "inbox"
        if match.url_name == "register-followup":
            return "followup"
        return "tickets"
    return ROUTE_RULES.get(match.namespace, {}).get(match.url_name)
