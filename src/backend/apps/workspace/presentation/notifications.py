from urllib.parse import urlencode

from django.http import JsonResponse
from django.urls import reverse
from django.views.decorators.http import require_GET

from apps.accounts.presentation.views import session_token
from apps.accounts.services import current_actor
from apps.collaboration.repository import assignment_notice_rows, notification_rows
from apps.followup import repository
from apps.followup.services import reminders
from config.database import read_snapshot
from config.http import DeskJSONEncoder


def collaboration_entry(row):
    return {
        "kind": row["kind"],
        "label": "받은 이관" if row["kind"] == "transfer" else "검토 요청 회신",
        "title": f'#{row["ticket_number"]} {row["title"]}',
        "body": " · ".join(value for value in (row["author"], row["body"]) if value),
        "url": reverse("workspace:request", args=[row["id"]]),
        "occurred_at": row["occurred_at"],
        "unread": row["unread"],
    }


def assignment_entry(row):
    body = f'{row["author"]}님이 티켓을 가져갔습니다.'
    if row["reason"]:
        body += f' · 할당 사유 {row["reason"]}'
    return {
        "kind": "assignment",
        "label": "담당자 변경",
        "title": f'#{row["ticket_number"]} {row["title"]}',
        "body": body,
        "url": reverse("tickets:detail", args=[row["ticket_id"]]),
        "read_url": reverse("workspace:inbox-read", args=["assignment", row["id"]]),
        "occurred_at": row["occurred_at"],
        "unread": row["unread"],
    }


def followup_entry(row, *, reminder=False):
    if reminder:
        body = row["label"]
    else:
        body = " · ".join(value for value in (row["author"], (row["body"] or "")[:180]) if value)
        if not body:
            body = "새 상담 메모가 등록됐습니다." if row["kind"] == "memo" else "고객이 새 문의를 보냈습니다."
    return {
        "kind": "followup",
        "label": "팔로업 연락 알림" if reminder else "팔로업 업데이트",
        "title": f'#{row["ticket_number"]} {row["title"]}',
        "body": body,
        "url": reverse("followup:page") + "?" + urlencode({"tab": "tracked", "selected": row["ticket_id"]}),
        "occurred_at": row["occurred_at"],
        "unread": row["unread"] if reminder else True,
        "tracked_ticket": row["ticket_id"],
    }


@require_GET
def index(request):
    with read_snapshot() as cursor:
        actor = current_actor(session_token(request), cursor)
        if not actor["can_read"]:
            return JsonResponse({"items": []})
        company, staff = actor["company_id"], actor["staff_user_id"]
        entries = [collaboration_entry(row) for row in notification_rows(cursor, (company, staff))]
        entries.extend(assignment_entry(row) for row in assignment_notice_rows(cursor, (company, staff)))
        entries.extend(followup_entry(row) for row in repository.notifications(cursor, company, staff))
        tracks = repository.tracks(cursor, company, staff)
        contacts = repository.contacts(cursor, company, staff, True, False)
        entries.extend(followup_entry(row, reminder=True) for row in reminders(tracks, contacts))
    entries.sort(key=lambda row: row["occurred_at"], reverse=True)
    return JsonResponse({"items": entries}, encoder=DeskJSONEncoder)
