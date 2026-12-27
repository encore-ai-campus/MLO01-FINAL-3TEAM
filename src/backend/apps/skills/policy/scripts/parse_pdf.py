"""Run native PDF rendering and OCR outside the threaded Django process."""
from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory, TemporaryFile
from time import monotonic

from .document import DocumentError

MAX_PAGES = 200
TIMEOUT = 60
IMPORT_TIMEOUT = 900
INVALID = "PDF를 읽을 수 없습니다. 원본을 PDF로 다시 저장해 주세요."
logger = logging.getLogger(__name__)


def validate_pdf(content):
    if not content[:1024].removeprefix(b"\xef\xbb\xbf").lstrip().startswith(b"%PDF-"):
        raise DocumentError(INVALID)


@contextmanager
def _pdf_input(content, scratch):
    # A slow OCR import can outlast the first progress poll. Retrying communicate()
    # without input can strand the tail of a pipe write, so hand off complete stdin.
    with TemporaryFile(dir=scratch) as source:
        source.write(content)
        source.seek(0)
        yield source


def _communicate(worker, timeout, progress, path):
    if progress is None:
        return worker.communicate(timeout=timeout)[0]
    deadline = monotonic() + timeout
    output = None
    while output is None:
        try:
            output, _ = worker.communicate(timeout=min(0.5, deadline - monotonic()))
        except subprocess.TimeoutExpired:
            if monotonic() >= deadline:
                raise
        progress(*(json.loads(path.read_text()) if path.exists() else (0, 0)))
    return output


def parse_pdf(content, *, progress=None):
    validate_pdf(content)
    timeout = IMPORT_TIMEOUT if progress else TIMEOUT
    return _run_parser(content, progress, timeout)


def parse_queued_file(extension, content, progress):
    # Office files and images use the application runtime, independent of Docling.
    return _run_parser(content, progress, IMPORT_TIMEOUT, extension)


def _run_parser(content, progress, timeout, extension="pdf"):
    pdf = extension == "pdf"
    label = "PDF" if pdf else "문서"
    module = "pdf_worker" if pdf else "document_worker"
    args = [] if pdf else [extension]
    # PDFium is not thread-safe. A process per import also bounds its lifetime
    # and lets a timeout terminate Tesseract together with its parent.
    env = os.environ.copy()
    python = sys.executable
    runtime = env.get("VOC_POLICY_PDF_RUNTIME")
    if pdf and runtime:
        root = Path(runtime)
        interpreter = root / "env" / "bin" / "python"
        if not root.is_absolute() or not interpreter.is_file() or not os.access(interpreter, os.X_OK):
            raise DocumentError("PDF 파서의 Python 실행 환경을 확인해 주세요.")
        python = str(interpreter)
        env.setdefault("VOC_POLICY_PDF_DOCLING_MODELS", str(root / "models"))
    if env.get("VOC_POLICY_PDF_DOCLING_MODELS"):
        env["HF_HUB_OFFLINE"] = "1"
        env.setdefault("OMP_NUM_THREADS", "1")
        env.setdefault("OPENBLAS_NUM_THREADS", "1")
    with TemporaryDirectory(prefix="policy-pdf-") as scratch, _pdf_input(content, scratch) as source, subprocess.Popen(
        [python, "-m", "apps.skills.policy.scripts." + module, *args],
        cwd=Path(__file__).resolve().parents[4], start_new_session=True,
        env={**env, "TMPDIR": scratch, "VOC_PDF_PROGRESS": str(Path(scratch) / "progress") if progress else ""},
        stdin=source, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as worker:
        try:
            output = _communicate(worker, timeout, progress, Path(scratch) / "progress")
        except subprocess.TimeoutExpired:
            logger.warning("Policy document parsing exceeded %s seconds (input_bytes=%d)", timeout, len(content))
            raise DocumentError(f"{label} 처리 시간이 {timeout}초를 넘었습니다. 문서를 분할해 등록해 주세요.") from None
        finally:
            if worker.poll() is None:
                try:
                    os.killpg(worker.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                worker.communicate()
    if worker.returncode or not output:
        if not pdf:
            raise DocumentError("문서 처리에 실패했습니다. 파일을 확인해 주세요.")
        raise DocumentError("PDF 처리에 실패했습니다. 문서를 분할하거나 PDF로 다시 저장해 주세요.")
    result = json.loads(output)
    if "error" in result:
        raise DocumentError(result["error"])
    return result["sections"]
