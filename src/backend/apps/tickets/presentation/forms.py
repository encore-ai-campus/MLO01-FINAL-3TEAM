from dataclasses import dataclass
from datetime import date
from uuid import UUID

from django import forms

from config.http import DeskError

from ..status import PROCESSING_STATUSES

SORTS = ("default", "updated-desc", "updated-asc", "received-desc", "received-asc")
DEFAULT_LIST_SORT = "received-desc"
DEFAULT_LIST_STATUSES = ("신규", "재문의")
LEGACY_LIST_VIEWS = {
    "all": (),
    "active": DEFAULT_LIST_STATUSES,
    "answered": ("답변완료",),
    "closed": ("해결",),
}
LEGACY_STATUS_FILTERS = {"미처리": ("신규", "재문의"), "보류": ("신규",), "문의 종료": ("해결",)}


def normalize_status_filters(values):
    return list(dict.fromkeys(
        status for value in values for status in LEGACY_STATUS_FILTERS.get(value, (value,))
    ))
SENTIMENTS = ("긍정", "중립", "부정")


class InquirySentimentForm(forms.Form):
    sentiment = forms.ChoiceField(choices=[(value, value) for value in SENTIMENTS])
    analysis_version = forms.RegexField(r"\A[1-9][0-9]*:[1-9][0-9]*\Z", max_length=21)


def normalize_sentiment(value):
    return "부정" if value == "매우 부정" else value


@dataclass
class TicketQuery:
    scope: str
    search_by: str
    q: str
    sort: str
    page: int
    page_size: int
    days: int | None
    start: date | None
    end: date | None
    filters: dict[str, list[str]]


def parse_query(data, *, default_statuses=(), default_sort="default"):
    try:
        scope = data.get("scope", "all")
        view = data.get("view", "all")
        search_by = data.get("search_by", "title")
        q = data.get("q", "")
        page = int(data.get("page", 1))
        page_size = int(data.get("page_size", 10))
        days = int(data["days"]) if "days" in data else None
        start = date.fromisoformat(data["start"]) if "start" in data else None
        end = date.fromisoformat(data["end"]) if "end" in data else None
        if (scope not in ("all", "mine", "unassigned") or view not in LEGACY_LIST_VIEWS
                or search_by not in ("title", "customer", "id") or len(q) > 50 or page < 1):
            raise ValueError
    except (ValueError, OverflowError):
        raise DeskError(422, "INVALID_REQUEST", "조회 조건의 형식과 범위를 확인해 주세요.") from None
    sort = data.get("sort", "default")
    if sort == "default":
        sort = default_sort
    if sort not in SORTS or page_size not in (10, 20, 30, 50):
        raise DeskError(422, "INVALID_PAGE", "정렬 또는 페이지 크기를 확인해 주세요.")
    if (start is None) != (end is None) or (days is not None and start is not None):
        raise DeskError(422, "INVALID_PERIOD", "최근 기간 또는 시작일·종료일 한 쌍을 선택해 주세요.")
    filters = {key: data.getlist(key) for key in ("team", "assignee", "category", "status", "sentiment")}
    try:
        for key in ("team", "assignee", "category"):
            filters[key] = [value if value == ("other" if key == "category" else "unassigned") else str(UUID(value))
                            for value in filters[key]]
        view_statuses = LEGACY_LIST_VIEWS[view]
        filters["status"] = list(view_statuses) if view_statuses else normalize_status_filters(filters["status"])
        if not filters["status"] and "view" not in data:
            filters["status"] = list(default_statuses)
        filters["sentiment"] = list(dict.fromkeys(normalize_sentiment(value) for value in filters["sentiment"]))
        if not set(filters["status"]).issubset(PROCESSING_STATUSES) or not set(filters["sentiment"]).issubset(SENTIMENTS):
            raise ValueError
    except ValueError:
        raise DeskError(422, "INVALID_FILTER", "필터 값을 확인해 주세요.") from None
    return TicketQuery(scope, search_by, q.strip(), sort, page, page_size, days, start, end, filters)


class MemoForm(forms.Form):
    body = forms.CharField(max_length=1000)
