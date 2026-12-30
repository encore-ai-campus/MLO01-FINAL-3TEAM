"""Scoped document selection for the knowledge category editor."""
from uuid import UUID

from django import forms
from django.core import signing
from django.db import IntegrityError, transaction
from django.utils.crypto import salted_hmac

from apps.accounts.presentation.forms import CurrentPasswordForm
from config.database import fetch_rows
from . import access, repository

ACTIONS = {"move", "edit", "save_titles", "confirm_delete", "delete_documents"}
SELECTION_LIMIT = 100
SELECTION_SALT = "chat.library.selection"
DELETE_SALT = "chat.library.confirm_delete"


class SelectionError(Exception):
    pass


def _token(row, visit, kind):
    state = [visit, kind, str(row["document_id"]), row["title"], row["assigned_category"],
             str(row["version_id"]), str(row["published_at"])]
    # Keep the session binding and file metadata out of the checkbox value.
    return str(row["document_id"]) + ":" + salted_hmac(SELECTION_SALT, repr(state)).hexdigest()


def _rows(cursor, company, kind, visit, ids=None):
    scope = " AND d.document_id = ANY(%s::uuid[])" if ids is not None else ""
    cursor.execute("""
        SELECT d.document_id, d.title, d.category AS assigned_category,
               coalesce(d.category, '미분류') AS category, v.*
        FROM knowledge.document d CROSS JOIN LATERAL (
            SELECT version_id, version_no AS latest, source_format, published_at
            FROM knowledge.document_version
            WHERE document_id=d.document_id AND company_id=d.company_id
            ORDER BY version_no DESC LIMIT 1
        ) v
        WHERE d.company_id=%s AND d.document_kind=%s
    """ + scope + " ORDER BY d.category, d.title, d.document_id",
                   (company, kind, ids) if ids is not None else (company, kind))
    rows = fetch_rows(cursor)
    for row in rows:
        row.update(token=_token(row, visit, kind), edit_title=row["title"])
    return rows


def folders(cursor, company, kind, visit, names, selected=()):
    grouped = {name: [] for name in names}
    for row in _rows(cursor, company, kind, visit):
        row["selected"] = row["token"] in selected
        grouped.setdefault(row["assigned_category"], []).append(row)
    other = grouped.pop(None, [])
    return [{"name": name, "unassigned": False, "items": rows} for name, rows in grouped.items()] + [
        {"name": "미분류", "unassigned": True, "items": other},
    ]


def _selection(cursor, company, kind, visit, tokens):
    if not 1 <= len(tokens) <= SELECTION_LIMIT:
        raise SelectionError("문서를 1개 이상 100개 이하로 선택해 주세요.")
    try:
        ids = sorted({str(UUID(token.partition(":")[0])) for token in tokens})
    except ValueError:
        raise SelectionError("문서 선택을 다시 확인해 주세요.") from None
    if len(ids) != len(tokens):
        raise SelectionError("중복 선택된 문서가 있습니다.")
    # A competing revision may finish as we wait. Read versions after locking.
    cursor.execute("""
        SELECT document_id FROM knowledge.document
        WHERE company_id=%s AND document_kind=%s AND document_id = ANY(%s::uuid[])
        ORDER BY document_id FOR UPDATE
    """, (company, kind, ids))
    cursor.fetchall()
    rows = _rows(cursor, company, kind, visit, ids)
    if {r["token"] for r in rows} != set(tokens):
        raise SelectionError("문서나 버전이 변경되었습니다. 새로고침한 뒤 다시 선택해 주세요.")
    return rows


def _edit(cursor, company, kind, rows, data):
    field = forms.CharField(max_length=160)
    for row in rows:
        row["edit_title"] = data.get("title_" + str(row["document_id"]), "")
    try:
        titles = [field.clean(row["edit_title"]) for row in rows]
    except forms.ValidationError:
        return "문서명은 1자 이상 160자 이하로 입력해 주세요."
    for row, title in zip(rows, titles):
        if title != row["title"]:
            cursor.execute("""
                UPDATE knowledge.document SET title=%s
                WHERE company_id=%s AND document_kind=%s AND document_id=%s
            """, (title, company, kind, row["document_id"]))
    return ""


def apply(cursor, company, kind, visit, password_hash, data):
    """Return confirmation context or None for a completed all-or-nothing mutation."""
    action = data["action"]
    tokens = data.getlist("selected")
    if action == "move":
        destination = data.get("destination")
        if destination is None or (destination and not repository.lock_category(
                cursor, company, destination, document_kind=kind)):
            raise SelectionError("이동할 카테고리를 다시 선택해 주세요.")
    rows = _selection(cursor, company, kind, visit, tokens)
    context = {"items": rows, "stage": "edit", "bulk_error": ""}
    try:
        with transaction.atomic():
            if action == "move":
                cursor.execute("""
                    UPDATE knowledge.document SET category=%s
                    WHERE company_id=%s AND document_kind=%s AND document_id=ANY(%s::uuid[])
                """, (destination or None, company, kind, [str(r["document_id"]) for r in rows]))
                return None
            if action == "edit":
                return context
            if action == "save_titles":
                context["bulk_error"] = _edit(cursor, company, kind, rows, data)
                return context if context["bulk_error"] else None
            if action == "confirm_delete":
                return dict(context, stage="delete", intent=signing.dumps(sorted(tokens), salt=DELETE_SALT))
            if action != "delete_documents":
                raise SelectionError("작업을 다시 선택해 주세요.")
            intent = data.get("intent", "")
            try:
                confirmed = signing.loads(intent, salt=DELETE_SALT, max_age=access.DELETE_AGE)
            except signing.BadSignature:
                confirmed = None
            if confirmed != sorted(tokens):
                raise SelectionError("삭제 확인이 만료되었거나 대상이 변경되었습니다. 다시 확인해 주세요.")
            if not CurrentPasswordForm(data).confirms(password_hash):
                return dict(context, stage="delete", intent=intent, bulk_error="현재 비밀번호를 확인해 주세요.")
            for row in rows:
                if not repository.delete_document(cursor, company, row["document_id"], expected=row["latest"]):
                    raise repository.RevisionConflict
    except repository.RevisionConflict:
        raise SelectionError("삭제할 문서의 최신 버전을 다시 확인해 주세요.") from None
    except IntegrityError as error:
        cause = error.__cause__
        if (getattr(cause, "sqlstate", None) or getattr(cause, "pgcode", None)) != "23505":
            raise
        message = "카테고리 안에 같은 제목의 문서가 있습니다. 문서명을 확인해 주세요."
        if action == "save_titles":
            return dict(context, bulk_error=message)
        raise SelectionError(message) from None
    return None
