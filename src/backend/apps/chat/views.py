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
from apps.skills.policy.scripts.parse_policy import FORMATS, MAX_FILE, UNSUPPORTED_FORMAT, DocumentError, parse_policy
from config.database import read_snapshot
from config.http import DeskError, validate_form
from . import repository


class FileForm(forms.Form):
    effective_from = forms.DateField(label="시행일", initial=timezone.localdate,
                                     widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"))
    document = forms.FileField(
        label="규정 파일", help_text="지원하는 파일 형식 : " + ", ".join("." + fmt for fmt in FORMATS),
        widget=forms.FileInput(attrs={
            "accept": ",".join("." + fmt for fmt in FORMATS), "data-max-size": MAX_FILE,
            "data-unsupported": UNSUPPORTED_FORMAT, "aria-describedby": "policy-file-help policy-file-limit policy-file-status",
        }),
    )


class UploadForm(FileForm):
    title = forms.CharField(max_length=160, label="문서명")
    category = forms.ChoiceField(label="카테고리")


class RevisionForm(FileForm):
    expected = forms.IntegerField(min_value=2, widget=forms.HiddenInput)


class CategoryForm(forms.Form):
    name = forms.CharField(max_length=80, label="카테고리명")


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
def documents(request, document=None):
    actor = admin(request)
    data = (request.POST, request.FILES) if request.method == "POST" else ()
    with connection.cursor() as cursor:
        company = actor["company_id"]
        target = repository.document_info(cursor, company, document) if document else None
        if document and not target:
            raise missing()
        if target:
            form = RevisionForm(*data, initial={"expected": target["latest"] + 1})
        else:
            form = UploadForm(*data)
            form.fields["category"].choices = [("", "카테고리 선택"), *((name, name) for name in repository.categories(cursor, company))]
    if request.method == "POST" and form.is_valid():
        fields = form.cleaned_data
        upload = fields["document"]
        try:
            if len(request.FILES.getlist("document")) != 1:
                raise DocumentError("규정 파일 한 개를 선택해 주세요.")
            if upload.size > MAX_FILE:
                raise DocumentError("8 MiB 이하의 규정 파일을 선택해 주세요.")
            content = upload.read()
            sections = parse_policy(upload.name, content)
        except DocumentError as error:
            form.add_error("document", str(error))
        else:
            with transaction.atomic(), connection.cursor() as cursor:
                actor = admin(request, cursor)
                doc_id = document or repository.upload_target(cursor, actor["company_id"], fields["title"], fields["category"])
                if not doc_id:
                    form.add_error("category", "사용할 수 없는 카테고리입니다. 다시 선택해 주세요.")
                else:
                    try:
                        version = repository.save_draft(cursor, actor, doc_id, fields["effective_from"],
                                                        upload.name, content, sections, fields.get("expected"))
                    except repository.RevisionConflict:
                        raise DeskError(409, "POLICY_REVISION_CHANGED", "다른 개정판이 등록됐습니다. 개정판 등록 화면을 다시 열어 주세요.") from None
                    if not version:
                        raise missing()
                    return redirect("policy:preview", version=version)
    with connection.cursor() as cursor:
        items = repository.versions(cursor, actor["company_id"])
    return render(request, "chat/documents.html", {"form": form, "items": items, "target": target, "actor": actor, "active": "settings", "management_section": "work"},
                  status=422 if request.method == "POST" else 200)


@require_http_methods(["GET", "POST"])
def categories(request):
    form = CategoryForm(request.POST if request.method == "POST" else None)
    with transaction.atomic(), connection.cursor() as cursor:
        actor = admin(request, cursor)
        company = actor["company_id"]
        if request.method == "POST" and form.is_valid():
            name = form.cleaned_data["name"]
            if request.POST.get("action") == "add":
                repository.add_category(cursor, company, name)
            elif request.POST.get("action") == "delete":
                if not repository.remove_category(cursor, company, name):
                    raise missing()
            else:
                raise DeskError(400, "INVALID_ACTION", "카테고리 작업을 선택해 주세요.")
            return redirect("policy:categories")
        names = repository.categories(cursor, company)
    return render(request, "chat/categories.html", {"form": form, "names": names, "actor": actor, "active": "settings", "management_section": "work"},
                  status=422 if request.method == "POST" else 200)


@require_http_methods(["GET", "POST"])
def delete_document(request, document):
    with transaction.atomic(), connection.cursor() as cursor:
        actor = admin(request, cursor)
        if request.method == "POST":
            if not repository.delete_document(cursor, actor["company_id"], document):
                raise missing()
            return redirect("policy:documents")
        item = repository.document_info(cursor, actor["company_id"], document)
        if not item:
            raise missing()
    return render(request, "chat/delete.html", {"item": item, "actor": actor, "active": "settings", "management_section": "work"})


@require_GET
def preview(request, version):
    with read_snapshot() as cursor:
        actor = admin(request, cursor)
        item = repository.preview(cursor, actor["company_id"], version)
    if not item:
        raise missing()
    return render(request, "chat/preview.html", {
        "item": item, "actor": actor, "active": "settings", "management_section": "work",
    })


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
