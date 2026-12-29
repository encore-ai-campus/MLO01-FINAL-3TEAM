import json
import logging
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from http.client import HTTPException
from io import BytesIO
from pathlib import Path
from threading import BoundedSemaphore

from asgiref.sync import sync_to_async

from django import forms
from config.timing import policy_stage
from django.conf import settings
from django.core.handlers.asgi import ASGIRequest
from django.core.serializers.json import DjangoJSONEncoder
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.http import FileResponse, JsonResponse, StreamingHttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_POST, require_http_methods
from django.views.decorators.clickjacking import xframe_options_sameorigin

from apps.accounts.presentation.forms import CurrentPasswordForm
from apps.accounts.presentation.views import session_token
from apps.accounts.services import current_actor
from apps.semantic import client as semantic
from apps.skills import aws_gpu
from apps.skills.ollama import SkillRoute, skill_request
from apps.skills.policy.catalog import catalog_answer
from apps.skills.policy.planning import MAX_PARTS, TOO_MANY, comparison_peers, plan_question
from apps.skills.policy.scripts.answer import answer
from apps.skills.policy.agent import REVIEW_MESSAGE, combine_answers, needs_review, safe_answer
from apps.skills.policy.scripts.document import FILE_SIZE_ERROR, MAX_FILE, MAX_FILE_MIB, DocumentError
from apps.skills.policy.scripts.parse_pdf import MAX_PAGES, validate_pdf
from apps.skills.policy.scripts.parse_policy import FORMATS, IMAGE_FORMATS, UNSUPPORTED_FORMAT, parse_policy, validate_image_header
from config.database import read_snapshot
from config.http import DeskError, validate_form
from . import access, direct_upload, followup, navigation, pdf_imports, repository, trace


class FileForm(forms.Form):
    effective_from = forms.DateField(label="시행일", initial=timezone.localdate,
                                     widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"))
    document = forms.FileField(
        label="문서 파일",
        widget=forms.FileInput(attrs={
            "accept": ",".join("." + fmt for fmt in FORMATS), "data-max-size": MAX_FILE, "aria-label": "문서 파일",
            "data-size-error": FILE_SIZE_ERROR, "data-unsupported": UNSUPPORTED_FORMAT, "aria-describedby": "policy-file-help policy-file-limit policy-file-status",
        }),
    )


class UploadForm(FileForm):
    title = forms.CharField(max_length=160, label="문서명")
    category = forms.ChoiceField(label="카테고리", error_messages={
        "invalid_choice": "사용할 수 없는 카테고리입니다. 다시 선택해 주세요.",
    })


class RevisionForm(FileForm):
    expected = forms.IntegerField(min_value=2, widget=forms.HiddenInput)


class CategoryForm(forms.Form):
    name = forms.CharField(max_length=80, label="카테고리명", widget=forms.TextInput(
        attrs={"placeholder": "카테고리 이름 입력", "autocomplete": "off"}))


class DocumentCategoryForm(forms.Form):
    category = forms.ChoiceField(label="새 카테고리", error_messages={
        "required": "새 카테고리를 선택해 주세요.",
        "invalid_choice": "현재 선택할 수 없는 카테고리입니다. 다시 선택해 주세요.",
    })


class QuestionForm(forms.Form):
    question = forms.CharField(max_length=followup.MAX_LENGTH)


class CounselorQuestionForm(QuestionForm):
    continuation = forms.CharField(required=False, max_length=8192)


@require_GET
@access.management
def entry(request, actor):
    # Preserve bookmarked admin links without accepting external redirects.
    return redirect(access.destination(request.GET.get("next")))


def counselor(request, cursor):
    actor = current_actor(session_token(request), cursor)
    if not actor["can_lookup_policy"]:
        raise DeskError(403, "POLICY_FORBIDDEN", "상담 권한이 필요합니다.")
    return actor


def missing():
    return DeskError(404, "POLICY_NOT_FOUND", "조회할 수 있는 규정이 없습니다.")


PAGE_SIZE = 30
DOCUMENT_KINDS = {"internal": "상담사 전용 문서", "customer": "공통 문서"}


def registration_kind(request, target):
    # This selects a library, never permission to answer customers.
    kinds = request.GET.getlist("document_kind") + request.POST.getlist("document_kind")
    kind = target["document_kind"] if target else (kinds[0] if kinds else "internal")
    if kind not in DOCUMENT_KINDS or any(value != kind for value in kinds):
        raise DeskError(400, "INVALID_DOCUMENT_KIND", "문서 등록 대상을 다시 확인해 주세요.")
    return kind


def page_number(request):
    raw = request.GET.get("page", "1")
    return max(1, int(raw)) if raw.isascii() and raw.isdecimal() and len(raw) <= 8 else 1


def page_context(rows, page):
    return {"items": rows[:PAGE_SIZE], "page": page, "has_next": len(rows) > PAGE_SIZE}


def registration_redirect(request, destination, key):
    response = redirect(destination)
    response.set_signed_cookie("policy_registration", str(key), max_age=3600, path=reverse("policy:entry"),
                               secure=request.is_secure(), httponly=True, samesite="Lax")
    return response


def just_registered(request, key):
    return request.get_signed_cookie("policy_registration", default="", max_age=3600) == str(key)


@require_http_methods(["GET", "POST"])
@access.management
def documents(request, actor, document=None):
    data = (request.POST, request.FILES) if request.method == "POST" else ()
    with connection.cursor() as cursor:
        company = actor["company_id"]
        target = repository.document_info(cursor, company, document) if document else None
        if document and not target:
            raise missing()
        kind = registration_kind(request, target)
        if target:
            form = RevisionForm(*data, initial={"expected": target["latest"] + 1})
        else:
            form = UploadForm(*data)
            form.fields["category"].choices = [("", "카테고리 선택"), *((name, name) for name in repository.categories(cursor, company))]
        cursor.execute("""
            SELECT pg_get_constraintdef(oid) FROM pg_constraint
            WHERE conrelid = 'knowledge.document_version'::regclass
              AND conname = 'document_version_format_pdf_check' AND convalidated
        """)
        constraint = cursor.fetchone()
        images_ready = bool(constraint and all(f"'{ext}'" in constraint[0] for ext in IMAGE_FORMATS))
        document_formats = ["." + fmt for fmt in FORMATS if fmt not in IMAGE_FORMATS]
        image_formats = ["." + fmt for fmt in IMAGE_FORMATS] if images_ready else []
        form.fields["document"].widget.attrs["accept"] = ",".join(document_formats + image_formats)
    direct = bool(settings.VOC_POLICY_UPLOAD_BUCKET)
    step = request.POST.get("upload_step")
    if step:
        if not direct or step not in ("prepare", "complete") or request.FILES:
            return JsonResponse({"error": "올바르지 않은 업로드 요청입니다."}, status=400)
        form.fields["document"].required = False
        if step == "prepare":
            try:
                if not form.is_valid():
                    raise DocumentError(next(iter(form.errors.values()))[0])
                meta = {**form.cleaned_data, "document_kind": kind}
                post = direct_upload.prepare(request, actor, document, meta, images_ready)
                return JsonResponse(post, headers={"Cache-Control": "no-store"})
            except DocumentError as error:
                return JsonResponse({"error": str(error)}, status=422)
    if request.method == "POST" and form.is_valid():
        fields = {**form.cleaned_data, "document_kind": kind}
        upload = fields["document"]
        staged_job = None
        try:
            if step == "complete":
                staged_job, upload = direct_upload.receive(request, actor, document, fields)
            elif len(request.FILES.getlist("document")) != 1:
                raise DocumentError("문서 파일 한 개를 선택해 주세요.")
            if upload.size > MAX_FILE:
                raise DocumentError(FILE_SIZE_ERROR)
            content = upload.read()
            fmt = Path(upload.name).suffix.lower()[1:]
            if fmt not in FORMATS:
                raise DocumentError(UNSUPPORTED_FORMAT)
            if fmt in IMAGE_FORMATS:
                if not images_ready:
                    raise DocumentError("이미지 등록 준비 중입니다. 관리자에게 문의해 주세요.")
                validate_image_header(fmt, content)
            if fmt == "pdf":
                validate_pdf(content)
            if staged_job or fmt == "pdf" or fmt in IMAGE_FORMATS or settings.VOC_SPLIT_WEB_WORKERS:
                with transaction.atomic(), connection.cursor() as cursor:
                    actor, _, current_visit = access.verified_identity(request, cursor, lock=True)
                    if staged_job and current_visit != request.policy_visit:
                        raise DocumentError(direct_upload.INVALID)
                    if not target and not repository.lock_category(cursor, actor["company_id"], fields["category"]):
                        raise DocumentError("사용할 수 없는 카테고리입니다. 다시 선택해 주세요.")
                    job = pdf_imports.enqueue(cursor, actor, target, fields, upload.name, content, job_id=staged_job)
                    if staged_job:
                        transaction.on_commit(lambda: direct_upload.discard(staged_job), robust=True)
                return registration_redirect(request, reverse("policy:pdf_import", args=[job]), job)
            sections = parse_policy(upload.name, content)
        except DocumentError as error:
            form.add_error("document", str(error))
        else:
            with transaction.atomic(), connection.cursor() as cursor:
                actor, _, _ = access.verified_identity(request, cursor, lock=True)
                doc_id = document or repository.upload_target(
                    cursor, actor["company_id"], fields["title"], fields["category"], document_kind=kind)
                if not doc_id:
                    form.add_error("category", "사용할 수 없는 카테고리입니다. 다시 선택해 주세요.")
                else:
                    try:
                        version = repository.save_draft(cursor, actor, doc_id, fields["effective_from"],
                                                        upload.name, content, sections, fields.get("expected"),
                                                        document_kind=kind)
                    except repository.RevisionConflict:
                        raise DeskError(409, "POLICY_REVISION_CHANGED", "다른 개정판이 등록됐습니다. 개정판 등록 화면을 다시 열어 주세요.") from None
                    if not version:
                        raise missing()
                    previous = (request.path if document and request.POST.get("return_to_form")
                                else navigation.library(kind))
                    destination = navigation.with_parent(reverse("policy:preview", args=[version]), previous)
                    return registration_redirect(request, destination, version)
    form.fields["document"].required = True
    query = request.GET.get("q", "").strip()[:200]
    page = page_number(request)
    with connection.cursor() as cursor:
        rows = repository.document_list(cursor, actor["company_id"], query, PAGE_SIZE + 1, (page - 1) * PAGE_SIZE,
                                        document_kind=kind)
        imports = pdf_imports.jobs(cursor, actor, document_kind=kind)
    back = navigation.previous(request, document_kind=kind) if target else None
    list_url = navigation.local_page(request.get_full_path(), navigation.DOCUMENT_FORMS)
    return render(request, "chat/documents.html", {"back_url": back, "form": form, "max_file_mib": MAX_FILE_MIB, "max_pdf_pages": MAX_PAGES, **page_context(rows, page),
                  "document_kind": kind, "kind_label": DOCUMENT_KINDS[kind],
                  "document_formats": document_formats, "image_formats": image_formats, "direct_upload": direct,
                  "query": query, "list_url": list_url, "target": target, "imports": imports,
                  "actor": actor, "active": "settings", "management_section": "policy"},
                  status=422 if request.method == "POST" else 200)


@require_GET
@never_cache
@access.management
def pdf_import(request, actor, job_id):
    with connection.cursor() as cursor:
        rows = pdf_imports.jobs(cursor, actor, job_id)
    if not rows:
        raise missing()
    job = rows[0]
    if request.headers.get("Accept") == "application/json":
        return JsonResponse({key: job[key] for key in ("state", "label", "processed_pages", "total_pages", "percent")})
    revision = reverse("policy:revise", args=[job["document_id"]]) if job["document_id"] else None
    library = navigation.library(job["document_kind"])
    if job["state"] == "completed":
        destination = navigation.with_parent(reverse("policy:preview", args=[job["version_id"]]), revision or library)
        if just_registered(request, job_id):
            return registration_redirect(request, destination, job["version_id"])
        return redirect(destination)
    return render(request, "chat/pdf_import.html", {
        "job": job, "retry_url": revision or library, "library_url": library,
        "actor": actor, "active": "settings", "management_section": "policy",
    })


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
        "back_url": navigation.previous(request, document_kind=rows[0]["document_kind"]),
        "actor": actor, "active": "settings", "management_section": "policy",
    })


@require_http_methods(["GET", "POST"])
@access.management
def categories(request, actor):
    back = navigation.previous(request)
    action = request.POST.get("action")
    editing = request.GET.get("edit") if request.method == "GET" else (
        request.POST.get("previous") if action == "rename" else None)
    form = CategoryForm(request.POST if request.method == "POST" else None, initial={"name": editing})
    with transaction.atomic(), connection.cursor() as cursor:
        if request.method == "POST":
            actor, _, _ = access.verified_identity(request, cursor, lock=True)
        company = actor["company_id"]
        if request.method == "POST" and form.is_valid():
            name = form.cleaned_data["name"]
            if action == "add":
                if not repository.add_category(cursor, company, name):
                    form.add_error("name", "이미 등록된 카테고리입니다.")
            elif action == "rename" and editing:
                error = repository.rename_category(cursor, company, editing, name)
                if error:
                    form.add_error("name", error)
            elif action == "delete":
                if not repository.remove_category(cursor, company, name):
                    raise missing()
            else:
                raise DeskError(400, "INVALID_ACTION", "카테고리 작업을 선택해 주세요.")
            if not form.errors:
                result = {"delete": "deleted", "rename": "updated", "add": "saved"}[action]
                url = back if request.headers.get("X-Settings-Dialog") == "1" else navigation.with_parent(reverse("policy:categories"), back)
                return redirect(url + ("&" if "?" in url else "?") + f"{result}=1&category_action={action}")
        names = repository.categories(cursor, company)
        if request.method == "GET" and editing and editing not in names:
            raise missing()
    return render(request, "chat/categories.html", {"back_url": back, "form": form, "names": names, "editing": editing,
                  "actor": actor, "active": "settings", "management_section": "policy"},
                  status=422 if request.method == "POST" else 200)


@require_http_methods(["GET", "POST"])
@access.management
def document_category(request, actor, document):
    posting = request.method == "POST"
    form = DocumentCategoryForm(request.POST if posting else None, auto_id="id_move_%s")
    with transaction.atomic(), connection.cursor() as cursor:
        if posting:
            actor, _, _ = access.verified_identity(request, cursor, lock=True)
        company = actor["company_id"]
        item = repository.document_info(cursor, company, document)
        if not item:
            raise missing()
        back = navigation.previous(request, document_kind=item["document_kind"])
        previous = item["assigned_category"]
        names = [name for name in repository.categories(cursor, company) if name != previous]
        form.fields["category"].choices = [("", "카테고리 선택"), *((name, name) for name in names)]
        if posting and form.is_valid():
            try:
                with transaction.atomic():
                    moved = request.POST.get("previous") == (previous or "") and repository.change_document_category(
                        cursor, company, document, previous, form.cleaned_data["category"])
            except IntegrityError as error:
                cause = error.__cause__
                if (getattr(cause, "sqlstate", None) or getattr(cause, "pgcode", None)) != "23505":
                    raise
                form.add_error("category", "선택한 카테고리에 같은 제목의 문서가 있습니다. 다른 카테고리를 선택해 주세요.")
            else:
                if moved:
                    return redirect(back + ("&" if "?" in back else "?") + "updated=1#policy-library")
                form.add_error(None, "문서나 카테고리 정보가 변경되었습니다. 현재 분류를 다시 확인해 주세요.")
    return render(request, "chat/document_category.html", {
        "item": item, "form": form, "has_choices": bool(names), "back_url": back,
        "actor": actor, "active": "settings", "management_section": "policy",
    }, status=422 if posting else 200)


@require_http_methods(["GET", "POST"])
@sensitive_post_parameters("current_password")
@access.management
def delete_document(request, actor, document):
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
        parent = navigation.previous(request, document_kind=item["document_kind"])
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
                    return redirect(navigation.library(item["document_kind"], deleted=1))
            status = 422
        if request.method == "POST" and not intent:
            error, status = "삭제할 문서와 최신 버전을 다시 확인해 주세요.", 409
    return render(request, "chat/delete.html", {"cancel_url": parent, "item": item, "actor": actor, "form": form, "intent": intent,
                  "error": error, "active": "settings", "management_section": "policy"}, status=status)


@require_GET
@access.management
def preview(request, actor, version):
    with read_snapshot() as cursor:
        item = repository.preview(cursor, actor["company_id"], version)
    if not item:
        raise missing()
    registered = just_registered(request, version)
    response = render(request, "chat/preview.html", {
        "registered": registered,
        "back_url": navigation.previous(request, navigation.PREVIEW_PARENTS, document_kind=item["document_kind"]),
        "item": item, "actor": actor, "active": "settings", "management_section": "policy",
        "is_image": item["source_format"] in IMAGE_FORMATS,
    })
    if registered:
        response.delete_cookie("policy_registration", path=reverse("policy:entry"))
    return response


@require_POST
@access.management
def publish(request, actor, version):
    with transaction.atomic(), connection.cursor() as cursor:
        actor, _, _ = access.verified_identity(request, cursor, lock=True)
        kind = repository.publish(cursor, actor["company_id"], version)
        if not kind:
            raise missing()
    return redirect(navigation.library(kind, published=1))


@require_GET
def search(request):
    with read_snapshot() as cursor:
        actor = counselor(request, cursor)
        question = validate_form(QuestionForm, request)["question"]
        items = repository.search(cursor, actor["company_id"], question, timezone.localdate())
    return JsonResponse({"items": items})


@require_GET
@xframe_options_sameorigin
def trace_original(request, execution, version):
    with read_snapshot() as cursor:
        actor = counselor(request, cursor)
        if "lineage" in actor["restricted_menu_codes"]:
            raise DeskError(403, "LINEAGE_FORBIDDEN", "데이터 리니지에 접근할 권한이 없습니다.")
        item = trace.original(cursor, actor["company_id"], execution, version)
    if not item:
        raise missing()
    filename, source_format, content = item
    pdf = source_format == "pdf"
    return FileResponse(BytesIO(bytes(content)), filename=filename, as_attachment=not pdf,
                        content_type="application/pdf" if pdf else "application/octet-stream")


@require_POST
def ask(request, section):
    with read_snapshot() as cursor:
        actor = counselor(request, cursor)
        question = validate_form(QuestionForm, request)["question"]
        item = repository.active_section(cursor, actor["company_id"], section, timezone.localdate())
    if not item:
        raise missing()
    review = needs_review(item)
    audit = {"method": "selected", "parsed": [item.copy()]}
    positions = item.pop("source_positions")
    try:
        if review:
            result = {"answer": REVIEW_MESSAGE, "quotes": [], "partial": True}
        else:
            with skill_request():
                result = answer(question, item["body_text"], positions, audit=audit)
    except aws_gpu.Unavailable as error:
        result = {"answer": f"{error.notice} 아래 규정 원문을 확인해 주세요.", "quotes": [], "unavailable": True}
    except (OSError, HTTPException, ValueError):
        # The selected, authorized source is useful even when local inference is unavailable.
        result = {"answer": "요약을 생성하지 못했습니다. 아래 규정 원문을 확인해 주세요.", "quotes": []}
    citation_source = {key: item[key] for key in ("section_id", "title", "heading_path", "version_no")}
    for quote in result["quotes"]:
        quote.update(citation_source)
    result["candidate_method"] = "selected"
    return JsonResponse({**trace_result(actor, question, result, {question: audit}), "source": item})


def policy_hits(question, company, versions):
    if not versions:
        return []
    try:
        return semantic.search(question, company, "policy", versions=versions)
    except semantic.Unavailable:
        return []


# Bound background HTTP work per process. Saturated requests retain the
# sequential path instead of queuing extra futures or opening DB connections.
_SEARCH_THREADS = 4
_search_pool = ThreadPoolExecutor(max_workers=_SEARCH_THREADS, thread_name_prefix="policy-vector")
_search_slots = BoundedSemaphore(_SEARCH_THREADS)


def _dense_hits(clauses, company, versions):
    return {part: policy_hits(part, company, versions) for part in clauses}


def _release_search_slot(_future):
    _search_slots.release()


def _start_dense(clauses, company, versions):
    # A compound query would hold a snapshot for several full BM25 scans.
    if len(clauses) != 1 or not versions or not _search_slots.acquire(blocking=False):
        return None
    try:
        future = _search_pool.submit(copy_context().run, _dense_hits, clauses, company, versions)
    except BaseException:
        _search_slots.release()
        raise
    future.add_done_callback(_release_search_slot)
    return future


def policy_matches(request, company, clauses, audit):
    # Only HTTP work runs on the worker. Never share a cursor across threads
    # or wait on inference while a read-only transaction is open.
    lexical = {}
    with read_snapshot() as cursor:
        if counselor(request, cursor)["company_id"] != company:
            raise DeskError(409, "POLICY_SCOPE_CHANGED", "조회 권한이 변경되었습니다. 다시 질문해 주세요.")
        today = timezone.localdate()
        versions = repository.active_versions(cursor, company, today) if semantic.enabled("policy") else []
        future = _start_dense(clauses, company, versions)
        if future is not None:
            with policy_stage("bm25_prefetch"):
                lexical = {part: repository.lexical_chunks(cursor, company, part, today, semantic.MODEL,
                                                           semantic.query_revision(), semantic.SEARCH_GROUP_LIMIT)
                           for part in clauses}

    hits = future.result() if future is not None else _dense_hits(clauses, company, versions)
    with read_snapshot() as cursor:
        if counselor(request, cursor)["company_id"] != company:
            raise DeskError(409, "POLICY_SCOPE_CHANGED", "조회 권한이 변경되었습니다. 다시 질문해 주세요.")
        today = timezone.localdate()
        if versions and set(versions) != set(repository.active_versions(cursor, company, today)):
            raise DeskError(409, "POLICY_SCOPE_CHANGED", "규정이 변경되었습니다. 다시 질문해 주세요.")
        return {
            part: repository.answer_candidates(cursor, company, part, today, hits[part], semantic.MODEL,
                                               semantic.query_revision(), semantic.SEARCH_GROUP_LIMIT,
                                               staff_lexical_hits=lexical.get(part),
                                               audit=audit[part] if audit is not None else None)
            for part in clauses
        }


def progress_frames(events):
    try:
        for event in events:
            yield json.dumps(event, cls=DjangoJSONEncoder, ensure_ascii=False) + "\n"
    except DeskError as exc:
        yield json.dumps({"error": exc.message}) + "\n"
    except DatabaseError:
        logging.getLogger(__name__).exception("Policy search interrupted")
        yield json.dumps({"error": "규정을 조회할 수 없습니다. 잠시 후 다시 시도해 주세요."}) + "\n"


async def async_frames(frames):
    # ASGI needs an async iterator to flush each stage before the blocking search/inference.
    read_next = sync_to_async(next, thread_sensitive=True)
    while (frame := await read_next(frames, None)) is not None:
        yield frame


@require_POST
@sensitive_post_parameters("question", "continuation")
def answer_question(request):
    with read_snapshot() as cursor:
        actor = counselor(request, cursor)
        data = validate_form(CounselorQuestionForm, request)
    salt = followup.scope(actor, session_token(request))
    question, turn = followup.resolve(data["question"], data["continuation"], salt)
    events = traced_answer_events(request, actor, question, turn=turn, salt=salt)
    if "application/x-ndjson" in request.headers.get("Accept", ""):
        frames = progress_frames(events)
        return StreamingHttpResponse(async_frames(frames) if isinstance(request, ASGIRequest) else frames,
                                     content_type="application/x-ndjson", headers={
                                         "Cache-Control": "private, no-store", "X-Accel-Buffering": "no"})
    result = next(event["result"] for event in events if "result" in event)
    return JsonResponse(result, headers={"Cache-Control": "private, no-store"})


def trace_result(actor, question, result, audit):
    if "lineage" in actor["restricted_menu_codes"]:
        return result
    try:
        url = trace.save(actor["company_id"], question, result, audit)
    except DatabaseError:
        logging.getLogger(__name__).exception("Policy answer trace could not be saved")
        return result
    return {**result, "trace_url": url} if url else result


def traced_answer_events(request, actor, question, *, turn=0, salt=None):
    audit = {}
    company = actor["company_id"]
    for event in answer_events(request, company, question, audit=audit):
        if "result" in event:
            actor = current_actor(session_token(request))
            if actor["company_id"] != company or not actor["can_lookup_policy"]:
                raise DeskError(409, "POLICY_SCOPE_CHANGED", "조회 권한이 변경되었습니다. 다시 질문해 주세요.")
            with policy_stage("audit"):
                result = trace_result(actor, question, event["result"], audit)
            if salt:
                result = followup.offer(result, question, turn, salt)
            event = {"result": result}
        yield event


def gpu_notice(message):
    return {"result": {"answer": message, "quotes": [], "items": [], "unavailable": True,
                       "method": "unavailable", "candidate_method": "unavailable"}}


def answer_events(request, company, question, *, audit=None):
    yield {"stage": "plan"}
    # ASGI may advance each frame in a separate context. Keep the choice on
    # this generator and release the context variable before every yield.
    if aws_gpu.enabled() and not aws_gpu.in_service_hours():
        yield gpu_notice(aws_gpu.HOURS)
        return
    route = SkillRoute()
    with policy_stage("plan"), skill_request(route):
        plan = plan_question(question)
    if route.gpu_notice:
        yield gpu_notice(route.gpu_notice)
        return
    parts = list(plan)
    if len(parts) > MAX_PARTS:
        yield {"result": {"answer": TOO_MANY, "quotes": [], "items": [], "method": "clarify", "candidate_method": "clarify"}}
        return
    clauses = [part for part in parts if plan[part] == "policy"]
    if audit is not None:
        audit.update({part: {} for part in parts})
    yield {"stage": "search"}
    if not clauses:
        with read_snapshot() as cursor:
            if counselor(request, cursor)["company_id"] != company:
                raise DeskError(409, "POLICY_SCOPE_CHANGED", "조회 권한이 변경되었습니다. 다시 질문해 주세요.")
            titles = repository.active_titles(cursor, company, timezone.localdate())
        inventory = {"answer": catalog_answer(titles), "quotes": [], "items": [], "candidate_method": "catalog"}
        yield {"result": {**combine_answers(dict.fromkeys(parts, inventory)), "items": [],
                          "method": "catalog", "candidate_method": "catalog"}}
        return
    with policy_stage("search"):
        matches = policy_matches(request, company, clauses, audit)
    yield {"stage": "compose"}
    with policy_stage("compose"):
        peers = comparison_peers(question)
        with skill_request(route):
            answers = {part: safe_answer(part, sources, peer=peers.get(part), audit=audit[part] if audit is not None else None)
                       for part, (_, sources, _) in matches.items()}
    if route.gpu_notice:
        yield gpu_notice(route.gpu_notice)
        return
    methods = {part: method for part, (_, _, method) in matches.items()}
    items = {item["section_id"]: item for candidates, _, _ in matches.values() for item in candidates}
    yield {"stage": "verify"}
    with policy_stage("revalidate"):
        # Recheck every contributing clause after inference. Only the affected part needs a retry.
        with read_snapshot() as cursor:
            if counselor(request, cursor)["company_id"] != company:
                raise DeskError(409, "POLICY_SCOPE_CHANGED", "조회 권한이 변경되었습니다. 다시 질문해 주세요.")
            today = timezone.localdate()
            valid = repository.active_ids(cursor, company, list(items), today)
            for part, (_, sources, _) in matches.items():
                if any(str(source["section_id"]) not in valid for source in sources):
                    answers[part] = {"answer": "검색한 규정이 변경되었습니다. 이 질문을 다시 검색해 주세요.", "quotes": [], "unavailable": True}
            catalog_parts = set(parts).difference(clauses)
            if catalog_parts:
                inventory = catalog_answer(repository.active_titles(cursor, company, today))
                for part in catalog_parts:
                    answers[part] = {"answer": inventory, "quotes": []}
                    methods[part] = "catalog"
    for part in parts:
        block = answers[part]
        block["candidate_method"] = methods[part]
        if audit is not None:
            audit[part]["method"] = methods[part]
        if block.get("unavailable") and part in matches:
            block["items"] = [item for item in matches[part][0] if str(item["section_id"]) in valid]
    result = combine_answers({part: answers[part] for part in parts})
    candidate_method = methods[parts[0]] if len(set(methods.values())) == 1 else "mixed"
    method = "semantic" if candidate_method in {"semantic", "hybrid"} else candidate_method
    yield {"result": {**result, "items": [item for key, item in items.items() if str(key) in valid],
                      "method": method, "candidate_method": candidate_method}}
