"""Live administrator access and short-lived deletion confirmation."""
from functools import wraps

from django.core import signing
from django.db import connection
from django.urls import reverse
from django.utils.crypto import salted_hmac

from apps.accounts.presentation.views import session_token
from apps.accounts.services import current_actor, require_settings_admin
from .navigation import local_page

DELETE_AGE = 5 * 60
ACCESS_SALT = "chat.policy.management"
DELETE_SALT = "chat.policy.delete"
RETURN_VIEWS = {"policy:customer_preview", "policy:documents", "policy:revise", "policy:preview", "policy:categories", "policy:delete",
                "policy:history", "policy:pdf_import", "policy:document_category"}


def verified_identity(request, cursor, *, lock=False):
    token = session_token(request)
    actor = current_actor(token, cursor, include_password=True, lock=lock)
    password_hash = actor.pop("password_hash")
    require_settings_admin(actor)
    # Bind to the live login and current credential without serializing either.
    material = f"{token}|{actor['staff_user_id']}|{actor['company_id']}|{password_hash}"
    binding = salted_hmac(ACCESS_SALT, material, algorithm="sha256").hexdigest()
    return actor, password_hash, binding


def destination(path):
    return local_page(path, RETURN_VIEWS) or reverse("policy:documents")


def management(view):
    @wraps(view)
    def guarded(request, *args, **kwargs):
        with connection.cursor() as cursor:
            actor, _, request.policy_visit = verified_identity(request, cursor)
        return view(request, actor, *args, **kwargs)
    return guarded


def delete_intent(visit, document, latest):
    return signing.dumps([visit, str(document), latest], salt=DELETE_SALT)


def confirmed_deletion(ticket, visit, document, latest):
    try:
        return signing.loads(ticket, salt=DELETE_SALT, max_age=DELETE_AGE) == [visit, str(document), latest]
    except signing.BadSignature:
        return False
