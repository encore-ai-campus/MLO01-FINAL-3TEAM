from django.db import connection, transaction
from django.http import JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from apps.accounts.presentation.views import session_token
from apps.accounts.services import current_actor
from config.http import DeskError


# Local SVGs from https://github.com/gilbarbara/logos/tree/main/logos
PROVIDERS = {
    "gmail": ("Gmail", "이메일", "google-icon"),
    "discord": ("Discord", "메신저", "discord-icon"),
    "slack": ("Slack", "메신저", "slack-icon"),
    "zendesk": ("Zendesk", "고객지원", "zendesk-icon"),
    "drive": ("Google Drive", "문서", "google-drive"),
    "salesforce": ("Salesforce", "CRM", "salesforce"),
    "shopify": ("Shopify", "커머스", "shopify"),
    "custom_mcp": ("Custom MCP", "사내 시스템", None),
    "custom_api": ("Custom API", "레거시", None),
    "notion": ("Notion", "문서", "notion-icon"),
}

CHANNEL_TABS = {"all": "전체", "mcp": "MCP", "api": "API", "custom": "맞춤 연결"}

CATALOG = {
    "gmail": "MCP", "discord": "MCP", "notion": "MCP",
    "slack": "MCP", "zendesk": "API", "drive": "API", "salesforce": "API",
    "shopify": "API", "custom_mcp": "Custom", "custom_api": "Custom",
}


def channel_cards(channels):
    # Only actual collector rows have an id and can render a control form.
    grouped = {provider: [] for provider in CATALOG}
    for channel in channels:
        grouped.setdefault(channel["provider"], []).append(channel)
    for provider, rows in grouped.items():
        for row in rows or [{}]:
            name, category, icon = PROVIDERS.get(provider, (row.get("stream"), "사용자 지정", None))
            yield dict(row, provider=provider, name=name, category=category, icon=icon, badge="MCP" if row else CATALOG[provider])


# An MCP source company is an external identifier, not the signed-in company UUID.
VISIBLE = """
    m.provider IN ('gmail','discord','notion') AND EXISTS (
        SELECT FROM voc.ticket_source_connection r
        WHERE r.company_id=%s AND r.source_company_id=m.source_company_id
          AND r.source_channel_type=m.route_type AND r.source_connection_id=m.route_connection
          AND r.source_channel_id=m.route_channel
    )
"""
PIPELINE_STATES = {
    "pending": ("연결 대기", "시작 대기"),
    "connecting": ("연결 중", "시작 대기"),
    "collecting": ("연결됨", "수집 중"),
    "reconnecting": ("재연결 중", "일시 중단"),
    "auth_error": ("인증 오류", "인증 설정 확인 필요"),
    "quota": ("할당량 초과", "재시도 대기"),
    "rate_limit": ("호출 제한", "재시도 대기"),
    "failed": ("실패", "수집 설정 또는 저장소 확인 필요"),
    "offline": ("응답 없음", "수집기 상태 확인 필요"),
    "stopping": ("연결 정리 중", "중지 중"),
    "off": ("연결 꺼짐", "비활성"),
}


def manager(request):
    actor = current_actor(session_token(request))
    if not actor["can_manage_channels"]:
        raise DeskError(403, "FORBIDDEN", "채널 관리 권한이 없습니다.")
    return actor


def streams(actor):
    with connection.cursor() as cursor:
        cursor.execute(f"""
            SELECT m.id, m.provider, m.source_connection_id, m.stream, m.enabled,
                   m.revision, CASE WHEN heartbeat IS NULL OR heartbeat < now()-interval '45 seconds' THEN 'offline'
                        ELSE state END, last_collected_at
            FROM voc.mcp_stream m WHERE {VISIBLE}
            ORDER BY m.source_connection_id, m.stream, m.id
        """, [actor["company_id"]])
        return [
            dict(id=ident, provider=provider or "MCP", connection=key, stream=stream,
                 enabled=enabled, state=state, revision=str(revision), label=" · ".join(PIPELINE_STATES[state]),
                 connection_label=PIPELINE_STATES[state][0], collection_label=PIPELINE_STATES[state][1],
                 success=timezone.localtime(success).strftime("%Y-%m-%d %H:%M:%S") if success else "기록 없음")
            for ident, provider, key, stream, enabled, revision, state, success in cursor
        ]


@never_cache
@require_GET
def page(request):
    actor = manager(request)
    rows = streams(actor)
    channels = list(channel_cards(rows))
    tab = request.GET.get("tab", "all")
    if tab not in CHANNEL_TABS:
        tab = "all"
    return render(request, "preferences/channels.html", {
        "has_streams": bool(rows),
        "active_count": sum(row["enabled"] for row in rows),
        "channel_tabs": CHANNEL_TABS.items(), "selected_tab": tab,
        "actor": actor, "active": "settings", "management_section": "channels", "channels": channels,
    })


@never_cache
@require_GET
def status(request):
    return JsonResponse({"channels": streams(manager(request))})


@require_POST
def control(request, stream_id):
    actor = manager(request)
    value = request.POST.get("enabled")
    if value not in ("true", "false") or stream_id > 2**63 - 1:
        raise DeskError(400, "INVALID_REQUEST", "채널 설정을 확인하세요.")
    enabled = value == "true"
    revision = request.POST.get("revision", "")
    if not (revision.isascii() and revision.isdecimal() and len(revision) <= 19 and int(revision) < 2**63):
        raise DeskError(400, "INVALID_REQUEST", "채널 상태를 새로고침하세요.")
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(f"""
            SELECT enabled, revision, heartbeat >= now()-interval '45 seconds'
            FROM voc.mcp_stream m WHERE id=%s AND {VISIBLE} FOR UPDATE
        """, [stream_id, actor["company_id"]])
        row = cursor.fetchone()
        if not row:
            raise DeskError(404, "NOT_FOUND", "채널을 찾을 수 없습니다.")
        current, version, online = row
        if current != enabled:
            if version != int(revision) or (enabled and not online):
                raise DeskError(409, "STALE_STREAM", "수집기 상태를 다시 확인하세요.")
            cursor.execute("""
                UPDATE voc.mcp_stream SET enabled=%s, revision=revision+1, state=%s WHERE id=%s
            """, [enabled, "pending" if enabled else "stopping", stream_id])
    return JsonResponse({"enabled": enabled})
