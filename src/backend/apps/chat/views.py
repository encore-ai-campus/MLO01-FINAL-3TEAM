from http.client import HTTPException

from django import forms
from django.db import connection, transaction
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_POST, require_http_methods

from apps.accounts.presentation.forms import CurrentPasswordForm
from apps.accounts.presentation.views import session_token
from apps.accounts.services import current_actor
from apps.semantic import client as semantic
from apps.skills.policy.scripts.answer import answer
from apps.skills.policy.scripts.grounded_answer import cited_answer
from apps.skills.policy.scripts.parse_policy import FORMATS, MAX_FILE, UNSUPPORTED_FORMAT, DocumentError, parse_policy
from config.database import read_snapshot
from config.http import DeskError, validate_form
from . import access, navigation, repository


class FileForm(forms.Form):
    effective_from = forms.DateField(label="시행일", initial=timezone.localdate,
                                     widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"))
    document = forms.FileField(
        label="규정 파일", help_text="지원하는 파일 형식 : " + ", ".join("." + fmt for fmt in FORMATS),
        widget=forms.FileInput(attrs={
            "accept": ",".join("." + fmt for fmt in FORMATS), "data-max-size": MAX_FILE, "aria-label": "규정 파일",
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


@require_http_methods(["GET", "POST"])
@sensitive_post_parameters("current_password")
def entry(request):
    target = access.destination(request.POST.get("next") or request.GET.get("next"))
    origin = navigation.previous(request, navigation.SETTINGS_PAGES, "accounts:account")
    form = CurrentPasswordForm(request.POST if request.method == "POST" else None)
    with transaction.atomic(), connection.cursor() as cursor:
        actor, password_hash, binding = access.identity(request, cursor, lock=request.method == "POST")
        if request.method == "POST" and form.confirms(password_hash):
            return access.set_grant(request, redirect(target), binding, origin)
    response = render(request, "chat/entry.html", {"form": form, "next": target, "back_url": origin, "actor": actor, "active": "settings", "management_section": "policy"},
                      status=422 if request.method == "POST" else 200)
    if access.COOKIE in request.COOKIES:
        response.delete_cookie(access.COOKIE, samesite="Strict")
    return response


def counselor(request, cursor):
    actor = current_actor(session_token(request), cursor)
    if not actor["can_lookup_policy"]:
        raise DeskError(403, "POLICY_FORBIDDEN", "상담 권한이 필요합니다.")
    return actor


def missing():
    return DeskError(404, "POLICY_NOT_FOUND", "조회할 수 있는 규정이 없습니다.")


PAGE_SIZE = 30


def page_number(request):
    raw = request.GET.get("page", "1")
    return max(1, int(raw)) if raw.isascii() and raw.isdecimal() and len(raw) <= 8 else 1


def page_context(rows, page):
    return {"items": rows[:PAGE_SIZE], "page": page, "has_next": len(rows) > PAGE_SIZE}


@require_http_methods(["GET", "POST"])
@access.management
def documents(request, actor, document=None):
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
                actor, _, _ = access.verified_identity(request, cursor, lock=True)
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
                    previous = request.path if document and request.POST.get("return_to_form") else None
                    return redirect(navigation.with_parent(reverse("policy:preview", args=[version]), previous))
    query = request.GET.get("q", "").strip()[:200]
    page = page_number(request)
    with connection.cursor() as cursor:
        rows = repository.document_list(cursor, actor["company_id"], query, PAGE_SIZE + 1, (page - 1) * PAGE_SIZE)
    back = navigation.previous(request) if target else request.policy_origin
    list_url = navigation.local_page(request.get_full_path(), navigation.DOCUMENT_FORMS)
    return render(request, "chat/documents.html", {"back_url": back, "form": form, **page_context(rows, page),
                  "query": query, "list_url": list_url, "target": target, "actor": actor, "active": "settings", "management_section": "policy"},
                  status=422 if request.method == "POST" else 200)


@require_GET
@access.management
def history(request, actor, document):
    page = page_number(request)
    with connection.cursor() as cursor:
        rows = repository.version_history(cursor, actor["company_id"], document, PAGE_SIZE + 1, (page - 1) * PAGE_SIZE)
    if not rows:
        raise missing()
    return render(request, "chat/history.html", {
        **page_context(rows, page), "document": rows[0],
        "back_url": f"{navigation.previous(request)}#policy-document-{document}",
        "actor": actor, "active": "settings", "management_section": "policy",
    })


@require_http_methods(["GET", "POST"])
@access.management
def categories(request, actor):
    back = navigation.previous(request)
    form = CategoryForm(request.POST if request.method == "POST" else None)
    with transaction.atomic(), connection.cursor() as cursor:
        if request.method == "POST":
            actor, _, _ = access.verified_identity(request, cursor, lock=True)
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
            return redirect(navigation.with_parent(reverse("policy:categories"), back))
        names = repository.categories(cursor, company)
    return render(request, "chat/categories.html", {"back_url": back, "form": form, "names": names, "actor": actor, "active": "settings", "management_section": "policy"},
                  status=422 if request.method == "POST" else 200)


@require_http_methods(["GET", "POST"])
@sensitive_post_parameters("current_password")
@access.management
def delete_document(request, actor, document):
    parent = navigation.previous(request)
    stage = request.POST.get("stage") if request.method == "POST" else None
    form = CurrentPasswordForm(request.POST if stage == "delete" else None)
    intent, error, status = "", "", 200
    with transaction.atomic(), connection.cursor() as cursor:
        if stage == "delete":
            actor, password_hash, visit = access.verified_identity(request, cursor, lock=True)
        company = actor["company_id"]
        item = repository.document_info(cursor, company, document)
        if not item:
            raise missing()
        if stage == "confirm" and request.POST.get("version") == str(item["latest"]):
            intent = access.delete_intent(request.policy_visit, document, item["latest"])
        elif stage == "delete" and access.confirmed_deletion(request.POST.get("intent", ""), visit, document, item["latest"]):
            intent = request.POST["intent"]
            if form.confirms(password_hash):
                try:
                    deleted = repository.delete_document(cursor, company, document, expected=item["latest"])
                except repository.RevisionConflict:
                    item = repository.document_info(cursor, company, document)
                    intent = ""
                else:
                    if not deleted:
                        raise missing()
                    return redirect("policy:documents")
            status = 422
        if request.method == "POST" and not intent:
            error, status = "삭제할 문서와 최신 버전을 다시 확인해 주세요.", 409
    back = navigation.with_parent(reverse("policy:delete", args=[document]), parent) if intent else parent
    return render(request, "chat/delete.html", {"back_url": back, "cancel_url": parent, "item": item, "actor": actor, "form": form, "intent": intent,
                  "error": error, "active": "settings", "management_section": "policy"}, status=status)


@require_GET
@access.management
def preview(request, actor, version):
    with read_snapshot() as cursor:
        item = repository.preview(cursor, actor["company_id"], version)
    if not item:
        raise missing()
    return render(request, "chat/preview.html", {
        "back_url": navigation.previous(request, navigation.PREVIEW_PARENTS), "item": item, "actor": actor, "active": "settings", "management_section": "policy",
    })


@require_POST
@access.management
def publish(request, actor, version):
    with transaction.atomic(), connection.cursor() as cursor:
        actor, _, _ = access.verified_identity(request, cursor, lock=True)
        if not repository.publish(cursor, actor["company_id"], version):
            raise missing()
    return redirect(navigation.with_parent(reverse("policy:preview", args=[version]), navigation.previous(request, navigation.PREVIEW_PARENTS)))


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


@require_POST
def answer_question(request):
    with read_snapshot() as cursor:
        company = counselor(request, cursor)["company_id"]
        question = validate_form(QuestionForm, request)["question"]
        versions = repository.active_versions(cursor, company, timezone.localdate()) if semantic.enabled() else []
    try:
        hits = semantic.search(question, company, "policy", versions=versions) if versions else []
    except semantic.Unavailable:
        hits = []
    with read_snapshot() as cursor:
        actor = counselor(request, cursor)
        company_now = actor["company_id"]
        today = timezone.localdate()
        sources = []
        if hits and company_now == company:
            sources = repository.matched_chunks(cursor, company, hits, today, semantic.query_revision())
        method = "semantic" if sources else "keyword"
        if sources:
            items = [{key: value for key, value in row.items() if key not in ("body_text", "source_positions")}
                     for row in sources]
            sources = sources[:3]
        else:
            items = repository.search(cursor, company_now, question, today)
            sources = [repository.active_section(cursor, company_now, item["section_id"], today) for item in items[:3]]
    try:
        result = cited_answer(question, sources)
    except (OSError, HTTPException, ValueError):
        result = {"answer": "답변을 생성하지 못했습니다. 아래 규정 조항을 확인해 주세요.", "quotes": []}
    # A document can be deleted or expire while Qwen is generating its answer.
    with read_snapshot() as cursor:
        company = counselor(request, cursor)["company_id"]
        valid = repository.active_ids(cursor, company, [item["section_id"] for item in items], timezone.localdate())
    if any(str(source["section_id"]) not in valid for source in sources):
        result = {"answer": "검색한 규정이 변경되었습니다. 다시 검색해 주세요.", "quotes": []}
    items = [item for item in items if str(item["section_id"]) in valid]
    response = JsonResponse({**result, "items": items, "method": method})
    response.headers["Cache-Control"] = "private, no-store"
    return response
