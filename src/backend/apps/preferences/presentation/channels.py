from django.shortcuts import render
from django.views.decorators.http import require_GET

from apps.accounts.presentation.views import session_token
from apps.accounts.services import current_actor
from config.http import DeskError


TABS = {"all": "전체", "mcp": "MCP", "api": "API", "custom": "맞춤 연결"}

# Display catalog only. Local SVGs from https://github.com/gilbarbara/logos/tree/main/logos
CHANNELS = (
    ("Gmail", "이메일", "MCP", "google-icon"),
    ("Discord", "메신저", "MCP", "discord-icon"),
    ("Notion", "문서", "MCP", "notion-icon"),
    ("Slack", "메신저", "MCP", "slack-icon"),
    ("Zendesk", "고객지원", "API", "zendesk-icon"),
    ("Google Drive", "문서", "API", "google-drive"),
    ("Salesforce", "CRM", "API", "salesforce"),
    ("Shopify", "커머스", "API", "shopify"),
    ("Custom MCP", "사내 시스템", "Custom", None),
    ("Custom API", "레거시", "Custom", None),
)


@require_GET
def page(request):
    actor = current_actor(session_token(request))
    if not actor["can_manage_channels"]:
        raise DeskError(403, "FORBIDDEN", "채널 관리 권한이 없습니다.")
    tab = request.GET.get("tab", "all")
    if tab not in TABS:
        tab = "all"
    return render(request, "preferences/channels.html", {
        "actor": actor, "active": "settings", "management_section": "channels",
        "channel_tabs": TABS.items(), "selected_tab": tab,
        "channels": [row for row in CHANNELS if tab == "all" or row[2].lower() == tab],
    })
