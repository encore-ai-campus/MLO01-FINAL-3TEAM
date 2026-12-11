from datetime import timedelta
from functools import lru_cache
from hashlib import sha256
from secrets import token_urlsafe

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from django.utils import timezone

from .models import OperatorAccount, OperatorSession


COOKIE_NAME = "ticats_operator_session"
COOKIE_PATH = "/operator-console/"
SESSION_SECONDS = 8 * 60 * 60
password_hasher = PasswordHasher()


def digest(token):
    return sha256(token.encode()).hexdigest()


@lru_cache(maxsize=1)
def dummy_hash():
    return password_hasher.hash(token_urlsafe(32))


def authenticate(email, password):
    operator = OperatorAccount.objects.filter(email__iexact=email, is_active=True).first()
    try:
        matches = password_hasher.verify(operator.password_hash if operator else dummy_hash(), password)
    except (InvalidHashError, VerificationError):
        matches = False
    return operator if matches else None


def issue_session(operator):
    now = timezone.now()
    raw_token = token_urlsafe(32)
    OperatorSession.objects.filter(expires_at__lte=now).delete()
    OperatorSession.objects.create(
        token_hash=digest(raw_token), operator=operator, expires_at=now + timedelta(seconds=SESSION_SECONDS),
    )
    return raw_token


def active_session(token):
    if not token or len(token) > 128:
        return None
    return OperatorSession.objects.filter(
        token_hash=digest(token), expires_at__gt=timezone.now(), operator__is_active=True,
    ).first()


def revoke_session(token):
    if token and len(token) <= 128:
        OperatorSession.objects.filter(token_hash=digest(token)).delete()
