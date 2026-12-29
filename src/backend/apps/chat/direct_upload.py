"""Stage private policy files for the existing import queue. Disabled without a bucket."""
import hashlib
import json
import logging
import re
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from django.conf import settings
from django.core import signing
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils.crypto import constant_time_compare, salted_hmac

from apps.skills.policy.scripts.document import DocumentError, FILE_SIZE_ERROR, MAX_FILE
from apps.skills.policy.scripts.parse_policy import FORMATS, IMAGE_FORMATS, UNSUPPORTED_FORMAT

logger = logging.getLogger(__name__)
TTL = 300
SALT = "chat.policy.direct-upload.v1"
INVALID = "업로드 정보가 만료되었거나 변경되었습니다. 파일을 다시 선택해 주세요."
UNAVAILABLE = "임시 저장소에 연결할 수 없습니다. 잠시 후 다시 시도해 주세요."


def _storage():
    # A cross-origin POST cannot rely on S3 redirecting a new bucket to its region.
    region = settings.VOC_POLICY_UPLOAD_REGION
    return boto3.client(
        "s3", region_name=region, endpoint_url=f"https://s3.{region}.amazonaws.com",
        config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"},
                      connect_timeout=3, read_timeout=15, retries={"total_max_attempts": 2}),
    )


def _binding(request, actor, document, fields):
    # Never include the management cookie, staff ID or document text in a browser ticket.
    meta = {k: v for k, v in fields.items() if k != "document"}
    scope = [request.policy_visit, actor["company_id"], actor["staff_user_id"],
             settings.VOC_POLICY_UPLOAD_BUCKET, document, meta]
    return salted_hmac(SALT, json.dumps(scope, sort_keys=True, default=str), algorithm="sha256").hexdigest()


def prepare(request, actor, document, fields, images_ready):
    name = request.POST.get("filename", "")
    fmt = Path(name).suffix.lower()[1:]
    if (not name or len(name.encode("utf-8")) > 255 or re.search(r"[\\/\x00-\x1f\x7f]", name)
            or fmt not in FORMATS or (fmt in IMAGE_FORMATS and not images_ready)):
        raise DocumentError(UNSUPPORTED_FORMAT)
    try:
        size = int(request.POST.get("size", ""))
    except ValueError:
        raise DocumentError(FILE_SIZE_ERROR) from None
    if not 0 < size <= MAX_FILE:
        raise DocumentError(FILE_SIZE_ERROR)
    digest = request.POST.get("sha256", "")
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise DocumentError(INVALID)
    job = str(uuid4())
    mime = {"Content-Type": "application/octet-stream"}
    try:
        post = _storage().generate_presigned_post(
            Bucket=settings.VOC_POLICY_UPLOAD_BUCKET, Key="policy-inbox/" + job,
            Fields=mime.copy(), Conditions=[mime, ["content-length-range", size, size]], ExpiresIn=TTL)
    except (BotoCoreError, ClientError):
        raise DocumentError(UNAVAILABLE) from None
    ticket = signing.dumps([job, name, size, digest, _binding(request, actor, document, fields)], salt=SALT)
    return {**post, "ticket": ticket}


def receive(request, actor, document, fields):
    try:
        job, name, size, digest, binding = signing.loads(request.POST.get("upload_ticket", ""),
                                                          salt=SALT, max_age=TTL)
    except signing.BadSignature:
        raise DocumentError(INVALID) from None
    if not constant_time_compare(binding, _binding(request, actor, document, fields)):
        raise DocumentError(INVALID)
    try:
        obj = _storage().get_object(Bucket=settings.VOC_POLICY_UPLOAD_BUCKET, Key="policy-inbox/" + job)
        with closing(obj["Body"]) as body:
            if obj["ContentLength"] != size:
                raise DocumentError(INVALID)
            content = body.read(size + 1)
    except (BotoCoreError, ClientError, OSError):
        raise DocumentError(UNAVAILABLE) from None
    if len(content) != size or hashlib.sha256(content).hexdigest() != digest:
        raise DocumentError(INVALID)
    return job, SimpleUploadedFile(name, content)


def discard(job):
    # The bucket also needs a lifecycle rule for abandoned and failed uploads.
    try:
        _storage().delete_object(Bucket=settings.VOC_POLICY_UPLOAD_BUCKET, Key="policy-inbox/" + job)
    except (BotoCoreError, ClientError, OSError):
        logger.warning("Temporary policy upload cleanup deferred for job %s", job)
