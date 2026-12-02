SIDEBAR_ITEMS = (
    ("home", "업무 홈"), ("tickets", "티켓 목록"), ("inbox", "보관함"),
    ("analytics", "분석 대시보드"),
)


def available_sidebar_items(actor):
    if not actor.get("can_view_voc", True):
        return []
    restricted = actor.get("restricted_menu_codes", ())
    items = dict(SIDEBAR_ITEMS)
    if "tickets" in restricted:
        items.pop("tickets")
    if "inbox" in restricted and "followup" in restricted:
        items.pop("inbox")
    if "dashboard" in restricted or not actor["can_read_dashboard"]:
        items.pop("analytics")
    return list(items.items())


def normalize_sidebar(saved):
    if saved is None:
        return None
    return list(dict.fromkeys("inbox" if key == "followup" else key for key in saved))


def visible_sidebar(actor):
    saved = normalize_sidebar(actor["display_preferences_json"].get("sidebar"))
    return [key for key, _ in available_sidebar_items(actor) if saved is None or key in saved]
