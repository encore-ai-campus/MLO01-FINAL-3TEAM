"""Run native PDF rendering and OCR outside the threaded Django process."""
import json
import logging
import os
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory

from .document import DocumentError

MAX_PAGES = 200
TIMEOUT = 60
INVALID = "PDF를 읽을 수 없습니다. 원본을 PDF로 다시 저장해 주세요."
logger = logging.getLogger(__name__)


def parse_pdf(content):
    if not content[:1024].removeprefix(b"\xef\xbb\xbf").lstrip().startswith(b"%PDF-"):
        raise DocumentError(INVALID)
    # PDFium is not thread-safe. A process per import also bounds its lifetime
    # and lets a timeout terminate Tesseract together with its parent.
    env = os.environ.copy()
    python = sys.executable
    runtime = env.get("VOC_POLICY_PDF_RUNTIME")
    if runtime:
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
    with TemporaryDirectory(prefix="policy-pdf-") as scratch, subprocess.Popen(
        [python, "-m", "apps.skills.policy.scripts.pdf_worker"],
        cwd=Path(__file__).resolve().parents[4], start_new_session=True, env={**env, "TMPDIR": scratch},
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as worker:
        try:
            output, _ = worker.communicate(content, timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(worker.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            worker.communicate()
            logger.warning("Policy PDF parsing exceeded %s seconds (input_bytes=%d)", TIMEOUT, len(content))
            raise DocumentError(f"PDF 처리 시간이 {TIMEOUT}초를 넘었습니다. 문서를 분할해 등록해 주세요.") from None
    if worker.returncode or not output:
        raise DocumentError("PDF 처리에 실패했습니다. 문서를 분할하거나 PDF로 다시 저장해 주세요.")
    result = json.loads(output)
    if "error" in result:
        raise DocumentError(result["error"])
    return result["sections"]
