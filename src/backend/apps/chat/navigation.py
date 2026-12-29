"""Return links always target named, read-only screens in this application."""
from urllib.parse import parse_qs, urlencode, urlsplit

from django.urls import Resolver404, resolve, reverse
from django.utils.http import url_has_allowed_host_and_scheme


DOCUMENT_FORMS = {"policy:documents", "policy:revise"}
PREVIEW_PARENTS = DOCUMENT_FORMS | {"policy:history"}


def library(document_kind, **params):
    if document_kind == "customer":
        params["document_kind"] = document_kind
    return reverse("policy:documents") + ("?" + urlencode(params) if params else "")


def local_page(path, views):
    pathname, _, query = (path or "").partition("?")
    try:
        match = resolve(pathname)
    except Resolver404:
        return None
    if match.view_name not in views:
        return None
    url = reverse(match.view_name, kwargs=match.kwargs)
    parent_views = {"policy:preview", "policy:history", "policy:categories", "policy:document_category", "policy:delete"}
    if not query or match.view_name not in DOCUMENT_FORMS | parent_views:
        return url
    values = parse_qs(query)
    params = {}
    page = values.get("page", [""])[-1]
    if page.isascii() and page.isdecimal() and len(page) <= 8:
        params["page"] = page
    if match.view_name in DOCUMENT_FORMS | {"policy:categories"} and values.get("document_kind") == ["customer"]:
        params["document_kind"] = "customer"
    if match.view_name in DOCUMENT_FORMS and "q" in values:
        params["q"] = values["q"][-1][:200]
    if match.view_name in parent_views and "back" in values:
        parents = PREVIEW_PARENTS if match.view_name == "policy:preview" else DOCUMENT_FORMS
        parent = local_page(values["back"][-1], parents)
        if parent:
            params["back"] = parent
    return url + "?" + urlencode(params) if params else url


def previous(request, views=DOCUMENT_FORMS, *, document_kind="internal"):
    explicit = local_page(request.GET.get("back") or request.POST.get("back"), views)
    if explicit:
        return explicit
    referer = request.headers.get("Referer", "")
    if url_has_allowed_host_and_scheme(referer, {request.get_host()}, require_https=request.is_secure()):
        parts = urlsplit(referer)
        origin = local_page(parts.path + "?" + parts.query, views)
        if origin and parts.path != request.path:
            return origin
    return library(document_kind)


def category_editor(document_kind, back):
    params = {"document_kind": document_kind, "back": back}
    return reverse("policy:categories") + "?" + urlencode(params)


def library_kind(url):
    query = parse_qs(urlsplit(url).query)
    return "customer" if query.get("document_kind") == ["customer"] else "internal"


def with_parent(url, parent):
    if parent and parent != reverse("policy:documents"):
        return url + "?" + urlencode({"back": parent})
    return url
