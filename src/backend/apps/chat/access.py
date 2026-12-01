"""Short-lived, session-bound password confirmation for policy administration."""
from functools import wraps
from secrets import token_urlsafe
from urllib.parse import urlencode

from django.conf import settings
from django.core import signing
from django.db import connection
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.crypto import constant_time_compare, salted_hmac

from apps.accounts.presentation.views import session_token
from apps.accounts.services import current_actor, require_settings_admin
from .navigation import local_page

COOKIE = "voc_policy_access"
ACCESS_AGE = 15 * 60
DELETE_AGE = 5 * 60
ACCESS_SALT = "chat.policy.management"
DELETE_SALT = "chat.policy.delete"
RETURN_VIEWS = {"policy:documents", "policy:revise", "policy:preview", "policy:categories", "policy:delete", "policy:history"}


class ConfirmationRequired(Exception):
    pass


def identity(request, cursor, *, lock=False):
    token = session_token(request)
    actor = current_actor(token, cursor, include_password=True, lock=lock)
    password_hash = actor.pop("password_hash")
    require_settings_admin(actor, write=False)
    # Bind to the live login and current credential without serializing either.
    material = f"{token}|{actor['staff_user_id']}|{actor['company_id']}|{password_hash}"
    binding = salted_hmac(ACCESS_SALT, material, algorithm="sha256").hexdigest()
    return actor, password_hash, binding


def verified_identity(request, cursor, *, lock=False):
    actor, password_hash, binding = identity(request, cursor, lock=lock)
    if lock:
        require_settings_admin(actor)
    grant = request.get_signed_cookie(COOKIE, default="", salt=ACCESS_SALT, max_age=ACCESS_AGE)
    fields = grant.split(".", 2)
    if len(fields) != 3 or not constant_time_compare(fields[0], binding):
        raise ConfirmationRequired
    request.policy_origin = fields[2]
    return actor, password_hash, fields[1]


def set_grant(request, response, binding, origin):
    response.set_signed_cookie(COOKIE, f"{binding}.{token_urlsafe(24)}.{origin}", salt=ACCESS_SALT, max_age=ACCESS_AGE,
                               httponly=True, secure=request.is_secure() or settings.SESSION_COOKIE_SECURE,
                               samesite="Strict")
    return response


def destination(path):
    return local_page(path, RETURN_VIEWS) or reverse("policy:documents")


def management(view):
    @wraps(view)
    def guarded(request, *args, **kwargs):
        try:
            with connection.cursor() as cursor:
                actor, _, request.policy_visit = verified_identity(request, cursor)
                if request.method == "POST":
                    require_settings_admin(actor)
            return view(request, actor, *args, **kwargs)
        except ConfirmationRequired:
            target = request.get_full_path()
            if request.resolver_match.view_name == "policy:publish":
                target = reverse("policy:preview", kwargs=kwargs)
            return redirect(reverse("policy:entry") + "?" + urlencode({"next": destination(target)}))
    return guarded


def delete_intent(visit, document, latest):
    return signing.dumps([visit, str(document), latest], salt=DELETE_SALT)


def confirmed_deletion(ticket, visit, document, latest):
    try:
        return signing.loads(ticket, salt=DELETE_SALT, max_age=DELETE_AGE) == [visit, str(document), latest]
    except signing.BadSignature:
        return False


def end_policy_visit(get_response):
    def middleware(request):
        response = get_response(request)
        match = request.resolver_match
        if (COOKIE in request.COOKIES and request.method == "GET" and match and match.namespace != "policy"
                and request.headers.get("Sec-Fetch-Dest", "document") == "document"
                and response.get("Content-Type", "").startswith("text/html")):
            response.delete_cookie(COOKIE, samesite="Strict")
        return response
    return middleware
