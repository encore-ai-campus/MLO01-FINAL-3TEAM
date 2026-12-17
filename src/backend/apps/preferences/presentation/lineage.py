from urllib.parse import urlencode
from uuid import UUID

from django import forms
from django.conf import settings
from django.db import DatabaseError
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET

from apps.accounts.presentation.views import session_token
from apps.accounts.roles import can_engineer
from apps.accounts.services import current_actor
from apps.chat import trace as policy_trace
from apps.tickets import softening_trace, summary_trace
from config.database import read_snapshot
from config.http import DeskError

from .. import lineage, lineage_assets, result_lineage
from ..training import browser_url
from .lineage_map import map_data
from .result_lineage import classification_graph, model_graph, trace_url
from .queue_monitoring import monitoring_context


class LineageSearchForm(forms.Form):
    view = forms.ChoiceField(choices=(("flow", "데이터 흐름"), ("event", "이벤트 추적"),
                                      ("replay", "재전송 검증"), ("quality", "데이터 품질"), ("model", "모델 학습 이력")))
    mode = forms.ChoiceField(choices=(("source", "원천 이벤트 재전송"), ("flink", "Flink 요청 재전송")))
    q = forms.CharField(label="티켓 번호·UUID 또는 이벤트 UUID", max_length=36, required=False,
                        widget=forms.TextInput(attrs={"placeholder": "예: #00000042"}))
    page = forms.IntegerField(min_value=1, max_value=100000, initial=1)
    model_page = forms.IntegerField(min_value=1, max_value=100000)
    run = forms.CharField(max_length=250, required=False)
    purpose = forms.ChoiceField(choices=(("train", "학습"), ("eval", "평가")))
    feature = forms.UUIDField(required=False)
    classification = forms.UUIDField(required=False)
    target = forms.ChoiceField(choices=(("model", "모델 버전"), ("ticket", "티켓 분석"), ("assets", "뷰 · Grafana")), required=False)
    asset_source = forms.RegexField(lineage_assets.PROJECT_RELATION, max_length=128, required=False)
    asset_column = forms.RegexField(r"[a-z_][a-z_0-9]*\Z", max_length=63, required=False)

    def clean_q(self):
        query = self.cleaned_data["q"]
        number = query.removeprefix("#")
        if number.isascii() and number.isdigit() and len(number) <= 8:
            return number.zfill(8)
        if query:
            try:
                return str(UUID(query))
            except ValueError:
                raise forms.ValidationError("티켓 번호 또는 올바른 티켓·이벤트 UUID를 입력해 주세요.") from None
        return query


class PolicyRunSearchForm(forms.Form):
    question = forms.CharField(label="질문", max_length=400, required=False)
    date = forms.DateField(label="실행 날짜", required=False, widget=forms.DateInput(attrs={"type": "date"}))
    run_page = forms.IntegerField(min_value=1, max_value=100000, required=False, widget=forms.HiddenInput)


def ai_result(request):
    with read_snapshot() as cursor:
        actor = current_actor(session_token(request), cursor)
        can_policy = actor.get("can_lookup_policy") and "lineage" not in actor["restricted_menu_codes"]
        can_summary = summary_trace.can_access(cursor, actor)
        can_softening = softening_trace.can_access(actor)
        available = {"policy": can_policy, "summary": can_summary, "softening": can_softening}
        kind = request.GET.get("kind") or next((key for key, allowed in available.items() if allowed), "")
        if not available.get(kind):
            raise DeskError(403, "LINEAGE_FORBIDDEN", "AI 결과 추적에 접근할 권한이 없습니다.")
        access = {"ai_kind": kind, "ai_can_policy": can_policy, "ai_can_summary": can_summary,
                  "ai_can_softening": can_softening}
        if kind == "softening":
            query = request.GET.get("ticket", "").strip()
            if can_engineer(actor.get("role")):
                return redirect(request.path + trace_url(view="flow", target="ticket", q=query, panel="softening"))
            ticket = softening_trace.get(cursor, actor["company_id"], query) if query else None
            recent = [] if query else softening_trace.recent(cursor, actor["company_id"])
        else:
            return ai_execution(request, actor, cursor, access)
    return render(request, "preferences/lineage.html", {
        "actor": actor, "active": "lineage", "view": "flow", "target": "ai",
        "ai_only": not can_engineer(actor.get("role")), **access,
        "softening_query": query, "softening_ticket": ticket, "ai_recent": recent,
    }, status=404 if query and not ticket else 200)


def ai_execution(request, actor, cursor, access):
    kind = access["ai_kind"]
    source = summary_trace if kind == "summary" else policy_trace
    execution = request.GET.get("execution")
    try:
        run = source.get(cursor, actor["company_id"], UUID(execution)) if execution else None
    except ValueError:
        run = None
    summary_ticket = request.GET.get("ticket", "") if kind == "summary" else ""
    if summary_ticket:
        try:
            summary_ticket = UUID(summary_ticket)
        except ValueError:
            raise DeskError(404, "LINEAGE_TICKET_NOT_FOUND", "조회할 수 있는 티켓 기록 없음") from None
        if run and str(run["ticket_id"]) != str(summary_ticket):
            run = None
    recent = []
    if kind == "policy":
        access.update(policy_runs_context(request, cursor, actor["company_id"], execution))
    elif not execution:
        recent = summary_trace.recent(cursor, actor["company_id"], ticket=summary_ticket)
    stages = dict(source.STAGES)
    stage = request.GET.get("ai_step")
    if stage not in stages:
        stage = next(iter(stages))
    original = page_number = None
    if run and kind == "policy":
        policy_trace.prepare(run)
        originals = {row["section_id"]: row for part in run["parts"].values() for row in part.get("parsed", [])}
        original = originals.get(request.GET.get("section")) or next(iter(originals.values()), None)
        if original and original["pages"]:
            page_number = next((number for number in original["pages"] if str(number) == request.GET.get("pdf_page")),
                               original["pages"][0])
    return render(request, "preferences/lineage.html", {
        "actor": actor, "active": "lineage", "view": "flow", "target": "ai",
        "ai_only": not can_engineer(actor.get("role")),
        **access,
        "ai_run": run, "ai_stage": stage, "ai_stages": source.STAGES, "ai_title": stages[stage],
        "ai_execution": execution, "ai_recent": recent, "ai_original": original, "ai_pdf_page": page_number,
        "summary_ticket": summary_ticket, "can_open_ticket_analysis": can_engineer(actor.get("role")),
    }, status=404 if execution and not run else 200)


def policy_runs_context(request, cursor, company, execution):
    base_url = trace_url(view="flow", target="ai", kind="policy")
    form = PolicyRunSearchForm(request.GET)
    if not form.is_valid():
        return {"policy_search": form, "policy_list_url": base_url, "policy_runs": []}

    selection = form.cleaned_data
    question, day, page = selection["question"], selection["date"], selection["run_page"] or 1
    filters = {key: value for key, value in (("question", question), ("date", day)) if value}
    base_url += "&" + urlencode(filters) if filters else ""
    runs, has_next = [], False
    if not execution:
        runs, has_next = policy_trace.search_runs(cursor, company, question=question, day=day, page=page)
    return {
        "policy_search": form, "policy_runs": runs, "policy_filtered": bool(filters),
        "policy_list_url": base_url + (f"&run_page={page}" if page > 1 else ""),
        "policy_previous_url": f"{base_url}&run_page={page - 1}" if page > 1 else "",
        "policy_next_url": f"{base_url}&run_page={page + 1}" if has_next and page < 100000 else "",
    }


def ticket_summary_context(request, cursor, company, ticket_id, selection):
    show = request.GET.get("panel") == "summary"
    page_number = 1
    if show:
        page = forms.IntegerField(required=False, min_value=1, max_value=100000)
        try:
            page_number = page.clean(request.GET.get("summary_page")) or 1
        except forms.ValidationError:
            pass
    page_size = 10
    preview_limit = page_size + 1 if show and page_number == 1 else 1
    runs = summary_trace.recent(cursor, company, ticket=ticket_id, limit=preview_limit)
    params = {"view": "flow", "target": "ticket", "q": selection["q"], "panel": "summary"}
    if selection["classification"]:
        params["classification"] = selection["classification"]
    link = trace_url(**params)
    context = {"summary_link": link, "latest_summary_run": runs[0] if runs else None}
    if not show:
        return context
    if page_number > 1:
        runs = summary_trace.recent(cursor, company, ticket=ticket_id, limit=page_size + 1,
                                    offset=(page_number - 1) * page_size)
    page_link = link + (f"&summary_page={page_number}" if page_number > 1 else "")
    run_id = request.GET.get("summary_run")
    execution = runs[0]["run_id"] if runs else None
    if run_id:
        try:
            execution = UUID(run_id)
        except ValueError:
            execution = None
    run = summary_trace.get(cursor, company, execution, ticket=ticket_id) if execution else None
    stages = dict(summary_trace.STAGES)
    stage = request.GET.get("summary_step")
    if stage not in stages:
        stage = "summary"
    return {**context, "show_summary": True, "summary_runs": runs[:page_size], "summary_page_link": page_link,
            "summary_previous": page_number - 1 if page_number > 1 else None,
            "summary_next": page_number + 1 if len(runs) > page_size and page_number < 100000 else None,
            "summary_missing": bool(run_id and not run), "ai_run": run, "ai_stage": stage,
            "ai_stages": summary_trace.STAGES, "ai_title": stages[stage]}



class TicketHistoryFilter(forms.Form):
    history_actor = forms.ChoiceField(label="실행 주체", required=False,
                                     choices=(("", "전체 주체"), ("system", "시스템"), ("user", "사용자")))
    history_from = forms.DateField(label="시작일", required=False,
                                   widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}))
    history_to = forms.DateField(label="종료일", required=False,
                                 widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}))
    history_operation = forms.ChoiceField(label="작업", required=False,
                                         choices=(("", "전체 작업"), ("softening", "UPDATE · 원문 순화"), ("sql_error", "UPDATE · 저장 오류")))
    history_run = forms.IntegerField(label="실행 번호", required=False, min_value=1,
                                     widget=forms.NumberInput(attrs={"placeholder": "전체 실행"}))

    def clean(self):
        cleaned = super().clean()
        start, end = cleaned.get("history_from"), cleaned.get("history_to")
        if start and end and start > end:
            self.add_error("history_to", "종료일은 시작일 이후여야 합니다.")
        return cleaned


def filter_ticket_history(rows, filters):
    for row in rows:
        run_id = row.get("run_id")
        operation = "softening" if run_id else "sql_error"
        if filters["history_actor"] == "user":
            continue
        if filters["history_operation"] and filters["history_operation"] != operation:
            continue
        if filters["history_run"] and filters["history_run"] != run_id:
            continue
        day = timezone.localdate(row["recorded_at"])
        if filters["history_from"] and day < filters["history_from"]:
            continue
        if filters["history_to"] and day > filters["history_to"]:
            continue
        yield row


def ticket_change_history(request, cursor, company, ticket_id):
    runs = softening_trace.comparison_runs(cursor, company, ticket_id)
    errors = lineage.processing_errors(cursor, company, ticket_id=ticket_id)
    rows = sorted([*runs, *errors], key=lambda row: row["recorded_at"], reverse=True)
    filters = TicketHistoryFilter(request.GET)
    if filters.is_valid():
        rows = list(filter_ticket_history(rows, filters.cleaned_data))
    by_id = {str(row["run_id"]): row for row in runs}
    before_key, after_key = request.GET.get("before_run"), request.GET.get("after_run")
    explicit_pair = before_key is not None or after_key is not None
    comparison_requested = explicit_pair or request.GET.get("compare") == "1"
    latest_by_message = {}
    default_before = default_after = None
    for row in rows:
        if not row.get("run_id"):
            continue
        message = row["ticket_message_id"]
        if message in latest_by_message:
            default_before, default_after = row, latest_by_message[message]
            break
        latest_by_message[message] = row

    notice = None
    before, after = default_before, default_after
    if explicit_pair:
        before, after = by_id.get(before_key), by_id.get(after_key)
        if before is None or after is None or before is after or before["ticket_message_id"] != after["ticket_message_id"]:
            notice = "같은 메시지의 서로 다른 실행 두 건을 선택해 주세요."
        else:
            before, after = sorted((before, after), key=lambda row: (row["recorded_at"], row["run_id"]))
    elif comparison_requested and before is None:
        notice = "이 조회 조건에서 비교할 수 있는 같은 메시지의 실행이 두 건 이상 필요합니다."
    return {"history_rows": rows, "history_filters": filters, "history_can_compare": default_before is not None,
            "comparison_before": before, "comparison_after": after, "comparison_notice": notice,
            "comparison_requested": comparison_requested}


@require_GET
def page(request):
    if request.GET.get("view", "flow") == "flow" and request.GET.get("target") == "ai":
        return ai_result(request)
    actor = current_actor(session_token(request))
    if not can_engineer(actor.get("role")):
        raise DeskError(403, "LINEAGE_FORBIDDEN", "데이터 리니지에 접근할 권한이 없습니다.")
    context = {"actor": actor, "active": "lineage", "ai_can_softening": softening_trace.can_access(actor)}
    if request.GET.get("view") == "monitor":
        query = request.GET.copy()
        query["view"] = "validation"
        return redirect(f"{request.path}?{query.urlencode()}")
    if request.GET.get("view") == "validation":
        context.update(monitoring_context(request), view="validation")
        return render(request, "preferences/lineage.html", context)
    form = LineageSearchForm({"view": request.GET.get("view", "flow"),
                              "q": request.GET.get("q", ""), "page": request.GET.get("page", "1"),
                              "model_page": request.GET.get("model_page", request.GET.get("page", "1") if not request.GET.get("run") else "1"),
                              "mode": request.GET.get("mode", "source"),
                              "run": request.GET.get("run", ""), "purpose": request.GET.get("purpose", "train"),
                              "feature": request.GET.get("feature", ""),
                              "classification": request.GET.get("classification", ""),
                              "target": request.GET.get("target", ""),
                              "asset_source": request.GET.get("source", ""),
                              "asset_column": request.GET.get("column", "") if request.GET.get("source") else ""})
    context["form"] = form
    status = 200
    if form.is_valid():
        selection = form.cleaned_data
        context.update(selection)
        view, target = selection["view"], selection["target"]
        model_view = view == "model" or (view == "flow" and target == "model")
        ticket_view = view == "event" or (view == "flow" and target == "ticket")
        result_query = trace_url(view=view, **({"target": target} if view == "flow" and target else {}))
        if view == "flow" and model_view and selection["model_page"] > 1:
            result_query += f'&model_page={selection["model_page"]}'
        context.update(model_view=model_view, ticket_view=ticket_view, result_query=result_query)
        company = actor["company_id"]
        context["previous_page"] = selection["page"] - 1
        context["next_page"] = selection["page"] + 1
        try:
            if ticket_view or view == "replay":
                if view == "flow" and not selection["q"]:
                    context.update(lineage.event_trace(company, "", 1, include_titles=False, recent_limit=5))
                    context["previous_page"] = 0
                else:
                    body_access = {"allow_body": True} if ticket_view and context["ai_can_softening"] else {}
                    context.update(lineage.event_trace(company, selection["q"], selection["page"],
                                                       include_titles=False, **body_access))
                event = context.get("event")
                if ticket_view and event and event["ticket_id"]:
                    trace = result_lineage.classification_trace(company, event, selection["classification"])
                    context.update(trace, **classification_graph(trace, event["ticket_number"]))
                    if view == "flow":
                        with read_snapshot() as cursor:
                            context["ai_can_summary"] = summary_trace.can_access(cursor, actor)
                            if context["ai_can_summary"]:
                                context.update(ticket_summary_context(request, cursor, company, event["ticket_id"], selection))
                            if context["ai_can_softening"]:
                                ticket_id = str(event["ticket_id"])
                                ticket = softening_trace.get(cursor, company, ticket_id, current_only=True)
                                context["ticket_softening_runs"] = ticket["results"] if ticket else []
                                panel = request.GET.get("panel")
                                # Keep links to comparisons created before the history tab working.
                                if panel == "softening" and ("before_run" in request.GET or "after_run" in request.GET):
                                    query = request.GET.copy()
                                    query["panel"] = "history"
                                    return redirect(f"{request.path}?{query.urlencode()}#softening-comparison")
                                if panel == "history":
                                    context.update(show_history=True, **ticket_change_history(request, cursor, company, ticket_id))
                                if panel == "softening":
                                    history = softening_trace.get(cursor, company, ticket_id)
                                    runs = history["results"] if history else []
                                    current = context["ticket_softening_runs"]
                                    for run in [*runs, *current]:
                                        run["key"] = f'{run["ticket_message_id"]}.{run["body_version"]}.{run["preprocess_version"]}'
                                    default = current[0]["key"] if current else runs[0]["key"] if runs else None
                                    key = request.GET.get("softening_run")
                                    selected = next((run for run in runs if run["key"] == key), None)
                                    if selected is None:
                                        selected = next((run for run in runs if run["key"] == default), None)
                                    context.update(show_softening=True, softening_history=runs, softening_run=selected)
                        if not trace.get("result"):
                            context.update(result_lineage.ticket_input(company, event, context["features"]))
            elif model_view:
                if view == "flow":
                    model_page = selection["model_page"]
                    history = lineage.model_history(company, model_page, registered_only=True)
                    context.update(
                        model_choices=history.get("runs", []),
                        model_previous_page=model_page - 1,
                        model_next_page=model_page + 1 if history.get("has_next") else None,
                        model_list_notice=history.get("notice"),
                    )
                if selection["run"]:
                    trace = result_lineage.model_trace(
                        company, selection["run"], selection["purpose"], selection["feature"], selection["page"],
                        show_input=view == "flow" and bool(actor.get("can_read")),
                    )
                    context.update(trace, **model_graph(trace, selection["purpose"], result_query))
                    if view == "flow" and trace.get("model") and not any(
                        choice["workflow_ref"] == selection["run"] for choice in context["model_choices"]
                    ):
                        context["off_list_model"] = trace["model"]
                elif view != "flow":
                    context.update(lineage.model_history(company, selection["page"]))
            elif view == "quality":
                context["days"] = "7" if request.GET.get("days") == "7" else "1"
                context.update(lineage.quality_report(company, int(context["days"])))
            elif view == "flow" and target == "assets":
                grafana_base = (browser_url(settings.VOC_GRAFANA_URL)
                                if "grafana" not in (actor.get("restricted_menu_codes") or ()) else "")
                if selection["asset_source"]:
                    context["asset_map"] = lineage_assets.downstream_trace(
                        selection["asset_source"], selection["asset_column"], grafana_base=grafana_base,
                    )
                else:
                    context.update(lineage_assets.asset_trace(
                        request.GET.get("asset"), request.GET.get("panel"), grafana_base=grafana_base,
                    ))
        except DatabaseError:
            context["notice"] = "리니지 데이터를 조회할 수 없습니다. 데이터 연결 및 스키마 준비 상태를 확인해 주세요."
            status = 503
        if view == "flow":
            context["mapping"] = map_data(context)
            if "asset_map" in context:
                context["mapping"].update(initial="assets", assetMap=context["asset_map"])
                if target == "assets" and selection["asset_source"] and request.GET.get("inline") == "1":
                    context["inline_asset"] = True
                    return render(request, "preferences/lineage_map.html", context)
    else:
        status = 400

    event = context.get("event")
    if event:
        if event.get("queue_claimed_at") or event.get("queue_failed_at"):
            context["standardization_path"] = "PostgreSQL 큐 → Flink 정제"
        else:
            context["historical_request_published_at"] = event.get("published_at")
            if context["historical_request_published_at"] or any(
                row["topic"] in {"voc.standardize.request.v4", "voc.standardized.v4"}
                for row in context.get("deliveries", ())
            ):
                context["standardization_path"] = "Kafka → Flink 정제"
    if event and context["view"] == "replay":
        topics = ({"voc.raw.discord", "voc.raw.gmail"} if context["mode"] == "source"
                  else {"voc.standardize.request.v4", "voc.standardized.v4"})
        context["replay_records"] = [row for row in context["deliveries"] if row["topic"] in topics]
    records = {}
    if event:
        records = {
            "bronze": "수집 확인",
            "flink": ("최종 실패" if event.get("queue_failed_at")
                      else "정제 결과 등록" if event.get("queue_result_at")
                      else "작업 선점" if event.get("queue_claimed_at")
                      else "검토 기록" if context["reviews"] and not event["schema_version"]
                      else "이전 전달 기록" if context.get("historical_request_published_at")
                      else "요청 등록" if event["queued_at"] else ""),
            "silver": "표준화 확인" if event["schema_version"] else "",
            "ticket": "적재 확인" if event["ticket_id"] else "",
            "feature": "저장 확인" if context["features"] else "",
            "gold": "포함 확인" if context["datasets"] else "",
            "model": ("등록 확인" if any(run["registry_version"] for run in context["runs"])
                      else "학습 실행 확인" if context["runs"] else ""),
        }
    step = request.GET.get("step", "bronze")
    if step not in lineage.FLOW:
        step = "bronze"
    context["steps"] = [
        {"key": key, "title": title, "layer": layer, "table": table,
         "status": records.get(key), "mappings": mappings}
        for key, (title, layer, table, mappings) in lineage.FLOW.items()
    ]
    context["stage"] = next(stage for stage in context["steps"] if stage["key"] == step)
    response = render(request, "preferences/lineage.html", context, status=status)
    if event and event["body_visible"]:
        response["Cache-Control"] = "private, no-store"
    return response
