"""Durable document imports using the existing PDF queue and worker command."""
import asyncio
import logging
from pathlib import Path
from threading import Event
from time import monotonic

from django.db import connection, transaction

from apps.accounts.roles import SUPER_ADMIN, VOC_ADMIN
from apps.skills.policy.scripts.document import DocumentError
from apps.skills.policy.scripts.parse_pdf import parse_pdf, parse_queued_file
from config.database import fetch_rows
from . import repository

logger = logging.getLogger(__name__)


def enqueue(cursor, actor, target, fields, filename, content, *, job_id=None):
    meta = target or fields
    cursor.execute("""
        INSERT INTO knowledge.pdf_import_job
          (job_id,company_id,staff_user_id,document_id,expected,document_kind,title,category,effective_from,original_name,content)
        VALUES (COALESCE(%s::uuid, gen_random_uuid()),%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (job_id) DO NOTHING RETURNING job_id
    """, (job_id, actor["company_id"], actor["staff_user_id"], meta.get("document_id"), fields.get("expected"),
          meta.get("document_kind", "internal"), meta["title"], meta["category"], fields["effective_from"],
          filename, content))
    row = cursor.fetchone()
    if not row:
        raise DocumentError("이미 접수된 업로드입니다. 등록 현황을 확인해 주세요.")
    return row[0]


def jobs(cursor, actor, job_id=None, *, document_kind="internal"):
    # Do not load binary uploads or expose other administrators' jobs.
    cursor.execute("""
        SELECT job_id, document_id, document_kind, title, original_name, state, processed_pages, total_pages,
               version_id, error, created_at
        FROM knowledge.pdf_import_job
        WHERE company_id=%s AND staff_user_id=%s
          AND CASE WHEN %s::uuid IS NULL THEN document_kind=%s ELSE job_id=%s END
        ORDER BY (state IN ('queued','processing')) DESC, created_at DESC LIMIT 10
    """, (actor["company_id"], actor["staff_user_id"], job_id, document_kind, job_id))
    rows = fetch_rows(cursor)
    for row in rows:
        done, total = row["processed_pages"], row["total_pages"]
        row["percent"] = min(99, 100 * done // total) if total else 0
        if row["state"] == "completed":
            row.update(label="등록 완료", percent=100)
        elif row["state"] == "failed":
            row["label"] = "등록 실패"
        elif row["state"] == "queued":
            row["label"] = "처리 대기 중"
        elif not total:
            row["label"] = "문서 분석 중"
        else:
            row["label"] = "초안 저장 중" if done == total else "본문 추출 중"
    return rows


def _claim(cursor):
    # A short transaction claims the next upload. No locks are held during OCR.
    # Reclaim a lost worker's lease once. Its old attempt can never commit.
    cursor.execute("""
        UPDATE knowledge.pdf_import_job
        SET state='processing', updated_at=now(), attempt=attempt+1, processed_pages=0, total_pages=0
        WHERE job_id=(
            SELECT job_id FROM knowledge.pdf_import_job
            WHERE state='queued' OR (state='processing' AND attempt < 2 AND updated_at < now()-interval '90 seconds')
            ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1
        ) RETURNING *
    """)
    return next(iter(fetch_rows(cursor)), None)


def _cleanup(cursor):
    cursor.execute("""
        UPDATE knowledge.pdf_import_job SET state='failed', content=NULL, updated_at=now(),
            error='문서 처리가 중단됐습니다. 다시 등록해 주세요.'
        WHERE state='processing' AND attempt=2 AND updated_at < now()-interval '90 seconds'
    """)
    cursor.execute("""
        DELETE FROM knowledge.pdf_import_job
        WHERE state IN ('failed','completed') AND updated_at < now()-interval '24 hours'
    """)


class LostLease(Exception):
    pass


def _finish(job, content, sections):
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("""
            SELECT 1 FROM public.staff_user s JOIN public.company c USING(company_id)
            WHERE s.company_id=%s AND s.staff_user_id=%s AND s.role IN (%s,%s)
              AND s.deactivated_at IS NULL AND lower(c.email_domain)=lower(split_part(s.email,'@',2))
            FOR SHARE OF s,c
        """, (job["company_id"], job["staff_user_id"], SUPER_ADMIN, VOC_ADMIN))
        if not cursor.fetchone():
            raise DocumentError("등록 권한을 확인해 주세요.")
        document = job["document_id"]
        if not document:
            # Re-read after acquiring the company lock in case a rename completed during OCR.
            cursor.execute("""
                SELECT category FROM knowledge.pdf_import_job
                WHERE company_id=%s AND job_id=%s AND attempt=%s AND state='processing'
            """, (job["company_id"], job["job_id"], job["attempt"]))
            current = cursor.fetchone()
            if not current:
                raise LostLease
            document = repository.upload_target(cursor, job["company_id"], job["title"], current[0],
                                                document_kind=job["document_kind"])
            if not document:
                raise DocumentError("사용할 수 없는 카테고리입니다. 다시 선택해 주세요.")
        version = repository.save_draft(cursor, job, document, job["effective_from"], job["original_name"],
                                        content, sections, job["expected"], document_kind=job["document_kind"])
        if not version:
            raise DocumentError("개정할 문서를 찾을 수 없습니다.")
        cursor.execute("""
            UPDATE knowledge.pdf_import_job SET state='completed', content=NULL, version_id=%s, updated_at=now()
            WHERE job_id=%s AND attempt=%s AND state='processing'
        """, (version, job["job_id"], job["attempt"]))
        if not cursor.rowcount:
            raise LostLease  # Roll back the draft along with the stale completion.


def run_one(stop=None):
    with connection.cursor() as cursor:
        job = _claim(cursor)
    if not job:
        return False
    lease = (job["job_id"], job["attempt"])
    last_pages, last_write = (0, 0), monotonic()

    def progress(done, total):
        nonlocal last_pages, last_write
        if stop and stop.is_set():
            raise LostLease
        if last_pages == (done, total) and monotonic() - last_write < 15:
            return
        with connection.cursor() as cursor:
            cursor.execute("""
                UPDATE knowledge.pdf_import_job SET processed_pages=%s, total_pages=%s, updated_at=now()
                WHERE job_id=%s AND attempt=%s AND state='processing'
            """, (done, total, *lease))
            if not cursor.rowcount:
                raise LostLease
        last_pages, last_write = (done, total), monotonic()

    try:
        content = bytes(job.pop("content"))
        extension = Path(job["original_name"]).suffix.lower()[1:]
        sections = (parse_pdf(content, progress=progress) if extension == "pdf"
                    else parse_queued_file(extension, content, progress))
        _finish(job, content, sections)
        return True
    except LostLease:
        return True
    except repository.RevisionConflict:
        message = "다른 개정판이 등록됐습니다. 개정판 등록 화면을 다시 열어 주세요."
    except DocumentError as error:
        message = str(error)
    except Exception as error:
        logger.error("Document import %s failed (%s)", job["job_id"], type(error).__name__)
        message = "문서 등록에 실패했습니다. 잠시 후 다시 등록해 주세요."
    with connection.cursor() as cursor:
        cursor.execute("""
            UPDATE knowledge.pdf_import_job SET state='failed', content=NULL, error=%s, updated_at=now()
            WHERE job_id=%s AND attempt=%s AND state='processing'
        """, (message, *lease))
    return True


def consume(stop, *, drain=False):
    # Reuse a single thread-local DB connection between idle polls.
    cleanup_at = 0
    try:
        while not stop.is_set():
            try:
                if monotonic() >= cleanup_at:
                    with connection.cursor() as cursor:
                        _cleanup(cursor)
                    cleanup_at = monotonic() + 60
                if not run_one(None if drain else stop):
                    stop.wait(2)
            except Exception as error:
                logger.warning("Document queue unavailable (%s)", type(error).__name__)
                connection.close()
                stop.wait(10)
    finally:
        connection.close()


async def monitor():
    stop = Event()
    try:
        await asyncio.to_thread(consume, stop)
    finally:
        stop.set()
