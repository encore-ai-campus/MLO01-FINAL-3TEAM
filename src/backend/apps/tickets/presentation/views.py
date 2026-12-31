from uuid import UUID, uuid4

from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST
from django.utils.http import content_disposition_header

from apps.accounts.presentation.views import session_token
from apps.skills import aws_gpu
from apps.followup.presentation.forms import TicketFollowUpForm
from apps.followup.presentation.page import page_url
from apps.followup.services import open_desk as open_followup
from config.http import DeskError, DeskJSONEncoder, record_input, record_output, validate_form
from .. import category_transfer
from .. import actions, original_attachments, recontact, services
from ..status import PROCESSING_STATUSES
from ..templatetags.ticket_ui import analysis_label
from . import action_forms
from .forms import DEFAULT_LIST_SORT, DEFAULT_LIST_STATUSES, SENTIMENTS, InquirySentimentForm, MemoForm, parse_query


@require_GET
def ticket_list(request, as_json=False):
    with services.open_desk(session_token(request)) as desk:
        params = request.GET.copy()
        removed_assignee = not as_json and "assignee" in params
        if not as_json:
            if removed_assignee:
                del params["assignee"]
            for key in ("days", "start", "end"):
                if key in params and not params[key]:
                    del params[key]
        query = parse_query(
            params, default_statuses=() if as_json else DEFAULT_LIST_STATUSES,
            default_sort="default" if as_json else DEFAULT_LIST_SORT,
        )
        if not as_json and ("view" in params or removed_assignee):
            if "view" in params:
                del params["view"]
                params.setlist("status", query.filters["status"] or PROCESSING_STATUSES)
            return redirect(reverse("tickets:list", query=params))
        result = desk.list_tickets(query, with_counts=not as_json)
        if as_json:
            return JsonResponse(record_output(result), encoder=DeskJSONEncoder)
        options = desk.filter_options(grouped=True)
        for item in options["categories"]:
            item["count"] = result["category_counts"].get(str(item["id"]), 0)
            item["selected"] = str(item["id"]) in query.filters["category"]
    notice = request.GET.get("routed")
    if notice:
        request.GET = request.GET.copy()
        del request.GET["routed"]
    return render(request, "tickets/list.html", {
        "route_notice": notice,
        **result, "actor": desk.actor, "options": options, "chosen": query.filters["category"], "scope": query.scope,
        "reset_url": reverse("tickets:list", query={"scope": query.scope}),
        "active": "mine" if query.scope == "mine" else "tickets",
    })


@require_GET
def options(request):
    with services.open_desk(session_token(request)) as desk:
        return JsonResponse(desk.filter_options())


@require_GET
def similar_tickets_api(request, ticket_id):
    result = services.find_similar_tickets(session_token(request), ticket_id)
    tickets = [{**{key: row[key] for key in ("ticket_id", "ticket_number", "title", "score", "reply")},
                "url": reverse("tickets:detail", args=(row["ticket_id"],))} for row in result["tickets"]]
    return JsonResponse({"status": result["status"], "tickets": tickets}, encoder=DeskJSONEncoder,
                        headers={"Cache-Control": "private, no-store"})


@require_GET
def detail(request, ticket_id, as_json=False):
    return render_detail(request, ticket_id, as_json=as_json)


@require_GET
def inquiry_display(request, ticket_id):
    with services.open_desk(session_token(request)) as desk:
        result = desk.inquiry_display(ticket_id)
    result["ticket"]["sentiment_label"] = analysis_label(result["ticket"], "sentiment")
    return JsonResponse(record_output(result), encoder=DeskJSONEncoder, headers={"Cache-Control": "private, no-store"})


@require_GET
def inquiry_original(request, ticket_id, message_id):
    with services.open_desk(session_token(request)) as desk:
        original = desk.inquiry_original(ticket_id, message_id, request.GET.get("field", "body"))
    return JsonResponse({"text": original}, headers={"Cache-Control": "private, no-store"})


@require_POST
def retry_inquiry(request, ticket_id, message_id):
    services.retry_inquiry(session_token(request), ticket_id, message_id)
    return JsonResponse({"queued": True}, status=202)


@require_POST
def review_inquiry_sentiment(request, ticket_id, message_id):
    services.review_inquiry_sentiment(session_token(request), ticket_id, message_id,
                                      **validate_form(InquirySentimentForm, request))
    return HttpResponse(status=204)


def render_detail(request, ticket_id, *, as_json=False, followup_form=None, followup_error=None, status=200):
    with services.open_desk(session_token(request)) as desk:
        try:
            ticket_id = UUID(str(ticket_id))
        except ValueError:
            raise DeskError(422, "INVALID_REQUEST", "조회 조건의 형식과 범위를 확인해 주세요.") from None
        result = desk.detail(ticket_id, with_controls=not as_json, all_quick_replies=not as_json)
        if as_json:
            return JsonResponse(record_output(result), encoder=DeskJSONEncoder)
        staff = desk.actor["staff_user_id"]
        ticket = result["ticket"]
        from apps.assignment.presentation.workload import manager
        can_release = not result["link_only"] and ticket["assignee_id"] and ticket["status"] in ("신규","재문의") and (
            desk.actor["is_company_admin"] or str(ticket["assigned_team_id"]) == desk.actor["team_id"]
        ) and manager(desk._cursor, desk.actor)
        can_act = not result["link_only"] and actions.can_act_on_ticket(desk.actor, ticket)
        routing = {}
        if result["can_conduct"] and (can_act or desk.actor["all_categories"]):
            category_transfer.options(desk._cursor, desk.actor, ticket_id, routing)
        routing["can_resolve"] = desk.actor["is_company_admin"] and ticket["status"] in ("신규", "재문의")
        result["routing"] = routing
        is_assignee = actions.can_act_on_ticket(desk.actor, ticket, allow_super_admin=False)
        last_reply = next((row for row in reversed(result["messages"])
                           if row["message_type"] == "reply" and row["staff_user_id"] == staff), None)
        uncertain = any(row["delivery_status"] in ("sending", "unknown") for row in result["messages"])
        retry_message = last_reply if last_reply and last_reply["delivery_status"] == "failed" and not uncertain else None
        reply_available = (result["can_conduct"] and is_assignee and ticket["status"] != "해결"
                          and not uncertain and not result["inquiry_pending"]
                          and not result.get("customer_deleted_discord_thread"))
        gmail_route = {}
        if reply_available and ticket["channel"] in ("gmail", "mcp") and ticket["csv_import_kind"] != "migration":
            gmail_route = desk.gmail_reply_preview(ticket_id, retry_message and retry_message["reply_source_event_id"],
                                                  notion=ticket["channel"] == "mcp")
    retry_draft = retry_message["body"] if retry_message else ""
    conversation = []
    no_customer = object()
    previous_customer = no_customer
    for entry in sorted(result["messages"] + result["memos"] + result.get("transfer_notes", []), key=lambda row: row["created_at"]):
        customer = entry["sender_type"] == "customer"
        author = entry["author_name"] if customer else None
        conversation.append({**entry, "show_avatar": not customer or author != previous_customer})
        previous_customer = author if customer else no_customer
    assignees = result.get("assignment_recipients", [])
    default_assignee = result["ticket"]["assignee_id"]
    if not any(row["staff_user_id"] == default_assignee for row in assignees):
        default_assignee = staff
    if followup_form is None:
        followup_form = TicketFollowUpForm(initial={"assignee_id": default_assignee})
    return render(request, "tickets/detail.html", {
        **result, "conversation": conversation, "actor": desk.actor, "scope": request.GET.get("scope", "all"), "active": "detail",
        "can_act_on_ticket": can_act,
        "can_release": can_release,
        "gpu_hours": aws_gpu.HOURS if aws_gpu.enabled() else "",
        "can_review_inquiry": result["can_conduct"] and can_act
        and (ticket["analysis_enabled"] or ticket["title_analysis_state"])
        and ticket["status"] != "해결" and ticket["inquiry_state"] != "linked",
        "inquiry_sentiments": SENTIMENTS,
        "can_self_assign": result["can_conduct"] and not is_assignee and not uncertain,
        "reply_available": reply_available and not gmail_route.get("error"), "gmail_route": gmail_route,
        "show_duplicate_candidates": bool(ticket["csv_import_kind"]) or ticket["channel"] not in ("gmail", "discord"),
        "show_memos": request.GET.get("memos") == "1",
        "request_key": uuid4(), "memo_request_key": uuid4(), "retry_draft": retry_draft, "retry_message": retry_message, "delivery_uncertain": uncertain,
        "followup_form": followup_form, "followup_error": followup_error,
    }, status=status)


@require_POST
def register_followup(request, ticket_id):
    form = TicketFollowUpForm(record_input(request.POST, TicketFollowUpForm.base_fields))
    try:
        with open_followup(session_token(request)) as desk:
            if not form.is_valid():
                error = next(iter(form.errors.values()))[0]
            else:
                _, created = desk.register_from_ticket(ticket_id, form.cleaned_data)
                return redirect(page_url("tracked", notice="registered" if created else "existing"))
    except DeskError as exc:
        if exc.code not in ("STAFF_NOT_FOUND", "TRACK_CHANGED"):
            raise
        return render_detail(request, ticket_id, followup_form=form, followup_error=exc.message, status=exc.status)
    return render_detail(request, ticket_id, followup_form=form, followup_error=error, status=422)


@require_GET
def detail_controls(request, ticket_id, control):
    with services.open_desk(session_token(request)) as desk:
        result = desk.detail(ticket_id, with_controls=True)
    if not result["can_conduct"]:
        raise DeskError(403, "TICKET_CONDUCT_FORBIDDEN", "티켓 상담 권한이 없습니다.")
    if control == "quick-replies":
        return JsonResponse({"items": result["quick_replies"]}, encoder=DeskJSONEncoder)
    return JsonResponse(record_output({key: result[key] for key in ("transfer_recipients", "review_channels")}),
                        encoder=DeskJSONEncoder)


@require_POST
def ticket_summary(request, ticket_id):
    return JsonResponse(services.summarize_ticket(session_token(request), ticket_id,
                                                 handover=request.POST.get("view") == "handover"))


@require_POST
def ticket_action(request, ticket_id, action, as_json=False):
    data = record_input(action_forms.fields(request), ("recipient_id", "review_channel_id"))
    token = session_token(request)
    if action == "messages":
        message = action_forms.message_payload(data)
        retry = action_forms.identifier(data["retry_message"]) if data.get("retry_message") else None
        expected = action_forms.identifier(data["gmail_source_event"]) if data.get("gmail_source_event") else None
        result = actions.store_message(token, ticket_id, *message, files=action_forms.uploaded_references(request),
                                       retry_message=retry,
                                       expected_source=expected, expected_recipient=data.get("gmail_recipient"),
                                       require_preview=not as_json,
                                       reuse_retry_files=data.get("reuse_retry_files", "1") == "1")
    elif action == "transfer" and data.get("mode") == "mismatch":
        choice = data.get("destination_category")
        category = None if choice == "other" else action_forms.identifier(choice)
        reason = action_forms.text(data["reason"], "이관 사유").strip() if data.get("reason") else ""
        target = category_transfer.move(token, ticket_id, category, reason, data.get("expected_team", ""),
                                        data.get("version"))
        if as_json:
            return JsonResponse({"destination": target})
        return redirect(reverse("tickets:list", query={"routed": target}))
    elif action == "transfer":
        result = actions.transfer(token, ticket_id, action_forms.identifier(data.get("recipient_id")),
                                  action_forms.text(data.get("reason"), "이관 사유"),
                                  action_forms.text(data["attached_reply"], "첨부 답변") if data.get("attached_reply") else None,
                                  immediate=not as_json, files=action_forms.uploaded_references(request))
    else:
        memo = action_forms.text(data.get("memo"), "상세 메모")
        attachment = action_forms.review_attachment(request, data)
        if data.get("recipient_id"):
            recipient = action_forms.identifier(data["recipient_id"])
            result = actions.request_staff_review(token, ticket_id, recipient, memo, attachment,
                                                  files=action_forms.uploaded_references(request))
        else:
            channel = action_forms.identifier(data.get("review_channel_id"))
            result = actions.request_review(token, ticket_id, channel, memo, attachment)
    if as_json:
        return JsonResponse(record_output(result), encoder=DeskJSONEncoder, status=200 if action == "messages" else 201)
    url = reverse("tickets:detail", args=(ticket_id,))
    params = request.GET.copy()
    if action == "messages" and message[0] == "memo":
        params["memos"] = "1"
    return redirect(f"{url}?{params.urlencode()}" if params else url)


@require_POST
def self_assign(request, ticket_id):
    expected = request.POST.get("expected_assignee")
    reason = action_forms.text(request.POST.get("assignment_reason", "").strip(), "할당 사유", limit=500)
    actions.assign(session_token(request), ticket_id,
                   expected_assignee=action_forms.identifier(expected) if expected else None,
                   reason=reason)
    return redirect(reverse("tickets:detail", args=(ticket_id,), query=request.GET))


@require_GET
def similar_tickets(request, ticket_id):
    result = services.find_similar_tickets(session_token(request), ticket_id, keyword_preview=True)
    response = render(request, "tickets/includes/similar_results.html",
                      {"similar_items": result["tickets"], "similar_status": result["status"]})
    response.headers["Cache-Control"] = "private, no-store"
    return response


@require_GET
def original_attachment(request, ticket_id, event_id, index):
    with services.open_desk(session_token(request)) as desk:
        source, file = desk.original_attachment(ticket_id, event_id, index)
    body = original_attachments.content(source, file)
    preview = file["preview"] and request.GET.get("preview") == "1"
    response = HttpResponse(body, content_type=file["content_type"] if preview else "application/octet-stream")
    response.headers["Content-Disposition"] = content_disposition_header(not preview, file["filename"])
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Security-Policy"] = "sandbox; default-src 'none'"
    response.headers["Cache-Control"] = "private, no-store"
    return response


@require_POST
def assign_ticket(request, ticket_id):
    actions.assign(session_token(request), ticket_id, action_forms.identifier(record_input(request.POST, ("recipient_id",)).get("recipient_id")))
    return redirect(reverse("tickets:detail", args=(ticket_id,), query=request.GET))


@require_POST
def close_ticket(request, ticket_id):
    actions.close_ticket(session_token(request), ticket_id)
    return redirect(reverse("tickets:detail", args=(ticket_id,), query=request.GET))


@require_POST
def complete_ticket(request, ticket_id):
    actions.complete_ticket(session_token(request), ticket_id)
    return redirect(reverse("tickets:detail", args=(ticket_id,), query=request.GET))


@require_POST
def accept_transfer(request, ticket_id, request_uuid):
    actions.accept_transfer(session_token(request), ticket_id, request_uuid)
    return JsonResponse({"status": "accepted"})


@require_GET
def ticket_requests(request):
    kind = request.GET.get("kind")
    if kind not in (None, "transfer", "review"):
        raise action_forms.invalid("받은 요청 유형을 확인해 주세요.")
    return JsonResponse(record_output({"items": actions.received_requests(session_token(request), kind)}), encoder=DeskJSONEncoder)


@require_GET
def message_attachment(request, ticket_id, attachment_id):
    with services.open_desk(session_token(request)) as desk:
        file = desk.message_attachment(ticket_id, attachment_id)
    if file is None:
        raise DeskError(404, "ATTACHMENT_NOT_FOUND", "첨부 자료를 찾을 수 없습니다.")
    response = HttpResponse(bytes(file["content"]), content_type=file["content_type"])
    response.headers["Content-Disposition"] = content_disposition_header(True, file["filename"])
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@require_GET
def request_attachment(request, action_uuid, attachment_id=None):
    attachment = actions.request_attachment(session_token(request), action_uuid, attachment_id)
    response = HttpResponse(bytes(attachment["content"]), content_type=attachment["content_type"])
    response.headers["Content-Disposition"] = content_disposition_header(True, attachment["original_filename"])
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response

@require_POST
def add_memo(request, ticket_id):
    data = validate_form(MemoForm, request)
    memo = services.add_memo(session_token(request), ticket_id, data["body"])
    return JsonResponse(record_output(memo), status=201, encoder=DeskJSONEncoder)


@require_POST
def decide_inquiry(request, ticket_id, as_json=False):
    data = record_input(action_forms.fields(request), ("target_id",))
    decision = data.get("decision")
    if decision not in ("link", "merge", "standalone"):
        raise action_forms.invalid("연결 또는 새 티켓 처리를 선택해 주세요.")
    target = action_forms.identifier(data.get("target_id")) if decision in ("link", "merge") else None
    if decision == "merge":
        result = recontact.merge_into(session_token(request), ticket_id, target)
    else:
        result = recontact.decide(session_token(request), ticket_id, target)
    if as_json:
        return JsonResponse(record_output(result), encoder=DeskJSONEncoder)
    return redirect(reverse("tickets:detail", args=(ticket_id,), query=request.GET))
