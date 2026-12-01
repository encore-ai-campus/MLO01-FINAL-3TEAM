"""Return links always target named, read-only screens in this application."""
from urllib.parse import urlencode, urlsplit

from django.urls import Resolver404, resolve, reverse
from django.utils.http import url_has_allowed_host_and_scheme

SETTINGS_PAGES = {"preferences:index", "preferences:messenger", "assignment:index", "accounts:account"}
DOCUMENT_FORMS = {"policy:documents", "policy:revise"}


def local_page(path, views):
    try:
        match = resolve(path or "")
    except Resolver404:
        return None
    if match.view_name in views:
        return reverse(match.view_name, kwargs=match.kwargs)
    return None


def previous(request, views=DOCUMENT_FORMS, fallback="policy:documents"):
    explicit = local_page(request.GET.get("back") or request.POST.get("back"), views)
    if explicit:
        return explicit
    referer = request.headers.get("Referer", "")
    if url_has_allowed_host_and_scheme(referer, {request.get_host()}, require_https=request.is_secure()):
        origin = local_page(urlsplit(referer).path, views)
        if origin and origin != request.path:
            return origin
    return reverse(fallback)


def with_parent(url, parent):
    if parent and parent != reverse("policy:documents"):
        return url + "?" + urlencode({"back": parent})
    return url
