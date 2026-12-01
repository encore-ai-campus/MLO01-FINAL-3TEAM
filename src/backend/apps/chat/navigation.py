"""Return links always target named, read-only screens in this application."""
from urllib.parse import parse_qs, urlencode, urlsplit

from django.urls import Resolver404, resolve, reverse
from django.utils.http import url_has_allowed_host_and_scheme

SETTINGS_PAGES = {
    "preferences:index", "preferences:messenger", "assignment:index",
    "accounts:account", "accounts:departments", "accounts:staff-directory", "accounts:permissions",
}
DOCUMENT_FORMS = {"policy:documents", "policy:revise"}
PREVIEW_PARENTS = DOCUMENT_FORMS | {"policy:history"}


def local_page(path, views):
    pathname, _, query = (path or "").partition("?")
    try:
        match = resolve(pathname)
    except Resolver404:
        return None
    if match.view_name not in views:
        return None
    url = reverse(match.view_name, kwargs=match.kwargs)
    if not query or match.view_name not in PREVIEW_PARENTS:
        return url
    values = parse_qs(query)
    params = {}
    page = values.get("page", [""])[-1]
    if page.isascii() and page.isdecimal() and len(page) <= 8:
        params["page"] = page
    if match.view_name in DOCUMENT_FORMS and "q" in values:
        params["q"] = values["q"][-1][:200]
    if match.view_name == "policy:history" and "back" in values:
        parent = local_page(values["back"][-1], DOCUMENT_FORMS)
        if parent:
            params["back"] = parent
    return url + "?" + urlencode(params) if params else url


def previous(request, views=DOCUMENT_FORMS, fallback="policy:documents"):
    explicit = local_page(request.GET.get("back") or request.POST.get("back"), views)
    if explicit:
        return explicit
    referer = request.headers.get("Referer", "")
    if url_has_allowed_host_and_scheme(referer, {request.get_host()}, require_https=request.is_secure()):
        parts = urlsplit(referer)
        origin = local_page(parts.path + "?" + parts.query, views)
        if origin and parts.path != request.path:
            return origin
    return reverse(fallback)


def with_parent(url, parent):
    if parent and parent != reverse("policy:documents"):
        return url + "?" + urlencode({"back": parent})
    return url
