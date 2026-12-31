import json
import logging
from contextlib import contextmanager
from http.client import HTTPException

from django.db import DatabaseError, connection, transaction

from apps.accounts.services import TICKET_HANDLE, current_actor, require_work_permission
from apps.assignment.repository import record_manual_event
from apps.semantic import client as semantic
from apps.semantic.chunking import query_parts
from apps.skills import aws_gpu
from apps.skills.handover.scripts.summarize import summarize as summarize_handover
from config.database import read_snapshot
from config.http import DeskError

from . import action_repository, actions, gmail_reply, original_attachments, recontact, repository, softening, summary, summary_trace
from .status import TERMINAL_STATUSES
from .category_access import allowed_categories, in_scope, require_ticket, visible_rows


def review_inquiry_sentiment(token, ticket_id, message_id, *, sentiment, analysis_version):
    with actions.write_ticket(token, ticket_id) as (cursor, actor, ticket):
        actions.require_assignee(actor, ticket)
        previous = softening.review_sentiment(cursor, actor["company_id"], ticket_id, message_id,
                                             sentiment, analysis_version)
        if previous is not None:
            record_manual_event(cursor, ticket_id, "ticket_message_sentiment_changed",
                                actor=actor["staff_user_id"], reason=None, details={
                                    "ticket_message_uuid": message_id,
                                    "body_version": previous["body_version"],
                                    "preprocess_version": previous["preprocess_version"],
                                    "sentiment_before": previous["sentiment"], "sentiment_after": sentiment,
                                })


def retry_inquiry(token, ticket_id, message_id):
    with transaction.atomic(), connection.cursor() as cursor:
        actor = current_actor(token, cursor)
        if not actor["can_read"]:
            raise DeskError(403, "TICKET_READ_FORBIDDEN", "티켓 조회 권한이 없습니다.")
        require_work_permission(cursor, actor, TICKET_HANDLE)
        require_ticket(cursor, actor, ticket_id)
        queued = softening.retry(cursor, actor["company_id"], ticket_id, message_id)
        if queued is None:
            raise DeskError(404, "INQUIRY_NOT_FOUND", "문의 메시지를 찾을 수 없습니다.")
        if not queued:
            raise DeskError(409, "INQUIRY_RETRY_UNAVAILABLE", "실패한 문의를 다시 시도할 수 있습니다.")


def add_memo(token, ticket_id, body):
    with transaction.atomic(), connection.cursor() as cursor:
        actor = current_actor(token, cursor)
        if not actor["can_read"]:
            raise DeskError(403, "TICKET_READ_FORBIDDEN", "티켓 조회 권한이 없습니다.")
        require_work_permission(cursor, actor, TICKET_HANDLE)
        ticket = action_repository.lock_ticket(cursor, actor, ticket_id)
        if ticket is None:
            raise DeskError(404, "TICKET_NOT_FOUND", "티켓을 찾을 수 없습니다.")
        if ticket["inquiry_state"] == "linked" or ticket["status"] == "문의 종료":
            raise DeskError(409, "TICKET_CLOSED", "종료되었거나 기존 티켓에 연결된 문의입니다.")
        actions.require_writable_conversation(cursor, actor, ticket)
        memo = repository.add_memo(cursor, actor["company_id"], actor["staff_user_id"], ticket_id, body)
        if memo is None:
            raise DeskError(404, "TICKET_NOT_FOUND", "티켓을 찾을 수 없습니다.")
        return memo


class TicketDesk:
    """Authorized ticket reads share the employee and visibility snapshot."""

    def __init__(self, cursor, actor):
        self._cursor = cursor
        self.actor = actor

    def list_tickets(self, query, *, with_counts=False):
        if query.days is not None and query.days not in (1, 3, 7, 30):
            raise DeskError(422, "INVALID_PERIOD", "최근 기간은 1·3·7·30일 중에서 선택해 주세요.")
        if query.start is not None and not 0 <= (query.end - query.start).days < 365:
            raise DeskError(422, "INVALID_PERIOD", "시작일과 종료일을 포함해 최대 365일까지 조회할 수 있습니다.")
        return repository.list_tickets(
            self._cursor, self.actor["company_id"], self.actor["staff_user_id"], query, with_counts=with_counts,
            allowed=allowed_categories(self._cursor, self.actor),
        )

    def message_attachment(self, ticket_id, attachment_id):
        can_conduct = (in_scope(self._cursor, self.actor, ticket_id)
                       and action_repository.can_conduct(self._cursor, self.actor))
        return action_repository.visible_message_attachment(
            self._cursor, self.actor, ticket_id, attachment_id, can_conduct,
        )

    def original_attachment(self, ticket_id, event_id, index):
        sources = repository.original_attachment_sources(self._cursor, self.actor["company_id"], ticket_id, event_id)
        if sources:
            source = sources[0]
            files = original_attachments.files(source)
            if 0 <= index < len(files):
                return source, files[index]
        raise DeskError(404, "ORIGINAL_ATTACHMENT_NOT_FOUND", "원본 첨부파일을 찾을 수 없습니다.")

    def filter_options(self, *, grouped=False):
        options = repository.filter_options(self._cursor, self.actor["company_id"])
        allowed = allowed_categories(self._cursor, self.actor)
        own_other = False
        if allowed is not None:
            self._cursor.execute("""
                SELECT DISTINCT category_id, category_id IS NULL AND is_category_manual
                    AND category_status='succeeded' FROM visible_ticket
                WHERE company_id=%s AND assignee_id=%s
            """, (self.actor["company_id"], self.actor["staff_user_id"]))
            visible = set(allowed)
            for category_id, other in self._cursor.fetchall():
                own_other |= other
                if category_id:
                    visible.add(str(category_id))
            options["categories"] = [c for c in options["categories"] if str(c["id"]) in visible]
        buckets = {}
        for category in options["categories"]:
            buckets.setdefault(category.pop("team_id"), []).append(category)
        if grouped:
            groups = [{"label": team["name"], "items": buckets[team["id"]]}
                      for team in options["teams"] if team["id"] in buckets]
            if None in buckets:
                groups.append({"label": "담당 팀 미지정", "items": buckets[None]})
            if self.actor["all_categories"] or own_other:
                other = {"id": "other", "name": "기타 문의"}
                options["categories"].append(other)
                groups.append({"label": "분류 검토", "items": [other]})
            options["category_groups"] = groups
        return options

    def inquiry_original(self, ticket_id, message_id, field):
        if field not in ("body", "title"):
            raise DeskError(422, "INVALID_ORIGINAL_FIELD", "제목 또는 본문을 선택해 주세요.")
        text = softening.original(self._cursor, self.actor["company_id"], ticket_id, message_id, field)
        if text is None:
            raise DeskError(404, "INQUIRY_ORIGINAL_UNAVAILABLE", "문의 원문을 열 수 없습니다.")
        return text

    def inquiry_display(self, ticket_id):
        result = repository.inquiry_display(self._cursor, self.actor["company_id"], ticket_id)
        if result is None:
            raise DeskError(404, "TICKET_NOT_FOUND", "티켓을 찾을 수 없습니다.")
        result["can_retry"] = (in_scope(self._cursor, self.actor, ticket_id)
                               and action_repository.can_conduct(self._cursor, self.actor))
        return result

    def gmail_reply_preview(self, ticket_id, pinned_event, *, notion=False):
        require_ticket(self._cursor, self.actor, ticket_id)
        source = action_repository.reply_source(self._cursor, ticket_id, pinned_event)
        if not notion:
            return gmail_reply.preview(source)
        from . import reply_grants
        if not source:
            return {"error": "문의자의 이메일 주소와 원본 대화를 확인해 주세요."}
        try:
            if reply_grants.configured_provider("mcp") != "notion_gmail":
                raise ValueError
            if source["notion_followup"]:
                return gmail_reply.preview(source)
            if action_repository.first_email_reserved(self._cursor, ticket_id):
                return {"error": "최초 답변을 이미 발송했습니다."}
            reply_grants.initial_mailbox(source)
        except (OSError, KeyError, TypeError, ValueError):
            return {"error": "Gmail 발송 설정을 확인해 주세요."}
        return {"recipient": source["reply_address"], "event": str(source["source_event_id"]), "initial": True}

    def similar_source(self, ticket_id):
        require_ticket(self._cursor, self.actor, ticket_id)
        source = repository.similar_source(self._cursor, self.actor["company_id"], ticket_id)
        if source is None:
            raise DeskError(404, "TICKET_NOT_FOUND", "티켓을 찾을 수 없습니다.")
        return source

    def similar_results(self, ticket_id, source, vector=None):
        require_ticket(self._cursor, self.actor, ticket_id)
        rows = repository.similar_tickets(self._cursor, self.actor["company_id"], ticket_id, source, vector)
        return {"status": "ready", "tickets": visible_rows(self._cursor, self.actor, rows)}

    def chunk_source(self, ticket_id):
        require_ticket(self._cursor, self.actor, ticket_id)
        source = repository.chunk_search_source(self._cursor, self.actor["company_id"], ticket_id)
        if source is None:
            raise DeskError(404, "TICKET_NOT_FOUND", "티켓을 찾을 수 없습니다.")
        return source

    def chunk_matches(self, ticket_id, source, hits, vector):
        require_ticket(self._cursor, self.actor, ticket_id)
        rows = repository.similar_chunk_tickets(
            self._cursor, self.actor["company_id"], ticket_id, source["embedding_revision"], hits, json.dumps(vector),
            semantic.MODEL, semantic.query_revision(), more_groups=len(hits) == semantic.SEARCH_GROUP_LIMIT,
        )

        return visible_rows(self._cursor, self.actor, rows)

    def keyword_preview(self, ticket_id):
        require_ticket(self._cursor, self.actor, ticket_id)
        source = self.chunk_source(ticket_id)
        rows = repository.keyword_similar_tickets(self._cursor, self.actor["company_id"], ticket_id, source["body"])
        return visible_rows(self._cursor, self.actor, rows)

    def summary_source(self, ticket_id, handover=False):
        require_ticket(self._cursor, self.actor, ticket_id)
        require_work_permission(self._cursor, self.actor, TICKET_HANDLE)
        source = repository.summary_source(self._cursor, self.actor["company_id"], ticket_id)
        if source is None:
            raise DeskError(404, "TICKET_NOT_FOUND", "티켓을 찾을 수 없습니다.")
        if source["status"] in TERMINAL_STATUSES:
            raise DeskError(409, "TICKET_CLOSED", "종료된 문의는 요약할 수 없습니다.")
        if not (source["body"] or "").strip():
            raise DeskError(422, "TICKET_BODY_EMPTY", "요약할 고객 문의 본문이 없습니다.")
        if handover:
            source["messages"] = repository.handover_messages(self._cursor, self.actor["company_id"], ticket_id)
            if not any(row["role"] == "customer" for row in source["messages"]):
                fallback = {key: source[key] for key in ("body", "source_event_id", "message_id", "body_version",
                                                        "preprocess_version", "silver_schema_version", "body_source")}
                source["messages"].insert(0, {**fallback, "role": "customer", "source_id": str(ticket_id)})
            if not {"tickets", "lineage"}.intersection(self.actor["restricted_menu_codes"]):
                summary_trace.capture_layers(self._cursor, source["messages"])
        return source

    def detail(self, ticket_id, with_controls=False, *, all_quick_replies=False):
        # open_desk checks ticket.read. repository.detail enforces tenant and visibility.
        link_only = not in_scope(self._cursor, self.actor, ticket_id)
        can_conduct = not link_only and action_repository.can_conduct(self._cursor, self.actor)
        result = repository.detail(
            self._cursor, self.actor["company_id"], ticket_id, can_conduct, for_page=with_controls,
        )
        if result is None:
            raise DeskError(404, "TICKET_NOT_FOUND", "티켓을 찾을 수 없습니다.")
        result["link_only"] = link_only
        ticket = result["ticket"]
        can_conduct = can_conduct and ticket.get("agent_state") in (None, "HANDOFF")
        result["can_conduct"] = can_conduct
        result["can_decide_inquiry"] = can_conduct and recontact.can_decide(self.actor, ticket)
        pending = ticket["status"] not in TERMINAL_STATUSES and ticket["inquiry_state"] in ("classifying", "review")
        result["inquiry_pending"] = pending
        result["inquiry_candidates"] = (
            recontact.candidates(self._cursor, self.actor["company_id"], ticket_id)
            if pending and can_conduct and not ticket["inquiry_late"] else []
        )
        result["inquiry_link"] = recontact.visible_reference(
            self._cursor, self.actor["company_id"], ticket["inquiry_target_id"] or ticket["previous_ticket_id"],
        )
        for key in ("customer_tickets", "duplicate_candidates", "inquiry_candidates"):
            result[key] = visible_rows(self._cursor, self.actor, result[key])
        if result["inquiry_link"] and not visible_rows(self._cursor, self.actor, [result["inquiry_link"]]):
            result["inquiry_link"] = None
        if with_controls:
            sources = repository.original_attachment_sources(self._cursor, self.actor["company_id"], ticket_id)
            result["original_files"] = [file for source in sources for file in original_attachments.files(source)]
            can_link = (result["can_decide_inquiry"] and ticket["status"] not in TERMINAL_STATUSES
                        and ticket["channel"] in ("gmail", "discord") and not ticket["inquiry_late"])
            original = next((message for message in result["messages"] if message["sender_type"] == "customer"), {})
            result["history_items"] = [{
                **ticket,
                "current": True,
                "original_body": original.get("body"),
                "source_received_at": original.get("source_received_at") or ticket["created_at"],
            }]
            result["history_items"].extend({
                **item,
                "can_link": can_link and item["status"] not in TERMINAL_STATUSES and not item["inquiry_late"],
                "is_previous": item["ticket_id"] == ticket["previous_ticket_id"],
            } for item in result["customer_tickets"])
            result["has_linkable_ticket"] = any(row.get("can_link") for row in result["history_items"])
        if with_controls and can_conduct:
            result.update(action_repository.options(self._cursor, self.actor, result["ticket"]))
            result["quick_replies"] = action_repository.quick_replies(
                self._cursor, self.actor, ticket_id, same_category=not all_quick_replies,
            )
        return result


@contextmanager
def open_desk(token):
    if not token or len(token) > 128:
        raise DeskError(401, "LOGIN_REQUIRED", "로그인해 주세요.")
    with read_snapshot() as cursor:
        actor = current_actor(token, cursor)
        if not actor["can_read"]:
            raise DeskError(403, "TICKET_READ_FORBIDDEN", "티켓 조회 권한이 없습니다.")
        yield TicketDesk(cursor, actor)


def _chunk_matches(token, ticket_id):
    with open_desk(token) as desk:
        company = desk.actor["company_id"]
        source = desk.chunk_source(ticket_id)
    if not source["body"].strip():
        return []
    searches = []
    try:
        for part in query_parts(source["body"], "ticket"):
            vector = semantic.ticket_vector(part, company)
            hits = semantic.search_index(
                vector, company, "ticket", exclude=ticket_id,
                ticket_scope=(source["ticket_domain"], source["created_us"], source["ticket_no"]),
            )
            if hits:
                searches.append((hits, vector))
    except semantic.Unavailable:
        # If the second request fails, the first shortlist is still usable.
        pass
    if not searches:
        return []
    with open_desk(token) as desk:
        if desk.actor["company_id"] != company or desk.chunk_source(ticket_id) != source:
            return []
        best = {}
        for hits, vector in searches:
            for row in desk.chunk_matches(ticket_id, source, hits, vector):
                other = best.get(row["ticket_id"])
                if other is None or row["score"] > other["score"]:
                    best[row["ticket_id"]] = row
        return sorted(best.values(), key=lambda row: (-row["score"], row["ticket_id"]))[:5]


def find_similar_tickets(token, ticket_id, *, keyword_preview=False):
    try:
        if semantic.enabled("ticket"):
            rows = _chunk_matches(token, ticket_id)
            if rows:
                return {"status": "ready", "tickets": rows}
        result = _stored_similar_tickets(token, ticket_id)
    except semantic.TicketPending:
        result = {"status": "preparing", "tickets": []}
    except DeskError as error:
        if not keyword_preview or error.code != "EMBEDDING_UNAVAILABLE":
            raise
        result = {"status": "preparing", "tickets": []}
    if keyword_preview and result["status"] == "preparing":
        with open_desk(token) as desk:
            result["tickets"] = desk.keyword_preview(ticket_id)
    return result


def _stored_similar_tickets(token, ticket_id):
    preparing = {"status": "preparing", "tickets": []}
    with open_desk(token) as desk:
        source = desk.similar_source(ticket_id)
        if not source["ready"] or not source["embedding_model"]:
            return preparing
        if not source["embedding_model"].startswith("qwen3:"):
            return desk.similar_results(ticket_id, source)

        company = desk.actor["company_id"]

    # Qwen query vectors include an instruction absent from stored documents.
    try:
        vector = semantic.ticket_vector(source["body"], company, stored_model=source["embedding_model"])
    except semantic.Unavailable as error:
        if str(error) == "http_409":
            return preparing
        raise DeskError(503, "EMBEDDING_UNAVAILABLE", "유사 티켓을 조회할 수 없습니다.") from None
    with open_desk(token) as desk:
        if desk.actor["company_id"] != company:
            return preparing
        current = desk.similar_source(ticket_id)
        if not current["ready"] or any(current[k] != source[k] for k in ("body", "embedding_model", "embedding_revision")):
            return preparing
        return desk.similar_results(ticket_id, current, json.dumps(vector))


def summarize_ticket(token, ticket_id, *, handover=False):
    with open_desk(token) as desk:
        source = desk.summary_source(ticket_id, handover)
        company = desk.actor["company_id"]
    # Release the read transaction before waiting for inference.
    audit = {}
    try:
        if not handover:
            return summary.summarize_inquiry(source["body"], source["channel"])
        result = summarize_handover(source["messages"], source["channel"], audit=audit)
    except aws_gpu.Unavailable as error:
        raise DeskError(503, "SUMMARY_UNAVAILABLE", error.notice) from None
    except summary.EmptyInquiry:
        raise DeskError(422, "SUMMARY_QUOTED_ONLY", "인용된 메일을 제외하면 요약할 본문이 없습니다.") from None
    except (OSError, HTTPException):
        raise DeskError(503, "SUMMARY_UNAVAILABLE", "요약 모델에 연결할 수 없습니다.") from None
    except ValueError:
        message = "한국어 요약을 생성하지 못했습니다. 다시 시도해 주세요." if handover else "모델이 유효한 요약을 만들지 못했습니다."
        raise DeskError(502, "SUMMARY_INVALID", message) from None

    try:
        with transaction.atomic(), connection.cursor() as cursor:
            actor = current_actor(token, cursor)
            if actor["company_id"] == company and summary_trace.can_access(cursor, actor):
                url = summary_trace.save(cursor, company, ticket_id, result, source["messages"], audit)
                if url:
                    result["trace_url"] = url
    except DatabaseError:
        logging.getLogger(__name__).exception("Ticket summary trace could not be saved")
    return result
