from http.client import HTTPException

from django import forms
from django.db import connection, transaction
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST, require_http_methods

from apps.accounts.presentation.views import session_token
from apps.accounts.services import current_actor, require_settings_admin
from apps.skills.policy.scripts.answer import answer
from apps.skills.policy.scripts.parse_docx import MAX_FILE, DocumentError, parse_docx
from config.database import read_snapshot
from config.http import DeskError, validate_form
from . import repository


class UploadForm(forms.Form):
    title = forms.CharField(max_length=160, label="문서명")
    category = forms.CharField(max_length=80, label="분류")
    effective_from = forms.DateField(label="시행일", initial=timezone.localdate,
                                     widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"))
    document = forms.FileField(label="DOCX 파일", widget=forms.FileInput(attrs={"accept": ".docx"}))


class QuestionForm(forms.Form):
    question = forms.CharField(max_length=400)


def admin(request, cursor=None):
    actor = current_actor(session_token(request), cursor)
    require_settings_admin(actor)
    return actor


def counselor(request, cursor):
    actor = current_actor(session_token(request), cursor)
    if not actor["can_lookup_policy"]:
        raise DeskError(403, "POLICY_FORBIDDEN", "상담 권한이 필요합니다.")
    return actor


def missing():
    return DeskError(404, "POLICY_NOT_FOUND", "조회할 수 있는 규정이 없습니다.")


@require_http_methods(["GET", "POST"])
def documents(request):
    actor = admin(request)
    form = UploadForm(request.POST, request.FILES) if request.method == "POST" else UploadForm()
    if request.method == "POST" and form.is_valid():
        fields = form.cleaned_data
        upload = fields["document"]
        try:
            if upload.size > MAX_FILE:
                raise DocumentError("8 MiB 이하의 DOCX 문서를 선택해 주세요.")
            content = upload.read()
            sections = parse_docx(upload.name, content)
        except DocumentError as error:
            form.add_error("document", str(error))
        else:
            with transaction.atomic(), connection.cursor() as cursor:
                actor = admin(request, cursor)
                version = repository.save_draft(cursor, actor, fields["title"], fields["category"],
                                                fields["effective_from"], upload.name, content, sections)
            return redirect("policy:preview", version=version)
    with connection.cursor() as cursor:
        items = repository.versions(cursor, actor["company_id"])
    return render(request, "chat/documents.html", {"form": form, "items": items, "actor": actor, "active": "settings"},
                  status=422 if request.method == "POST" else 200)


@require_GET
def preview(request, version):
    with read_snapshot() as cursor:
        actor = admin(request, cursor)
        item = repository.preview(cursor, actor["company_id"], version)
    if not item:
        raise missing()
    return render(request, "chat/preview.html", {"item": item, "actor": actor, "active": "settings"})


@require_POST
def publish(request, version):
    with transaction.atomic(), connection.cursor() as cursor:
        actor = admin(request, cursor)
        if not repository.publish(cursor, actor["company_id"], version):
            raise missing()
    return redirect("policy:preview", version=version)


@require_GET
def search(request):
    with read_snapshot() as cursor:
        actor = counselor(request, cursor)
        question = validate_form(QuestionForm, request)["question"]
        items = repository.search(cursor, actor["company_id"], question, timezone.localdate())
    return JsonResponse({"items": items})


@require_POST
def ask(request, section):
    with read_snapshot() as cursor:
        actor = counselor(request, cursor)
        question = validate_form(QuestionForm, request)["question"]
        item = repository.active_section(cursor, actor["company_id"], section, timezone.localdate())
    if not item:
        raise missing()
    try:
        result = answer(question, item["body_text"], item.pop("source_positions"))
    except (OSError, HTTPException, ValueError):
        # The selected, authorized source is useful even when local inference is unavailable.
        result = {"answer": "요약을 생성하지 못했습니다. 아래 규정 원문을 확인해 주세요.", "quotes": []}
    return JsonResponse({**result, "source": item})
