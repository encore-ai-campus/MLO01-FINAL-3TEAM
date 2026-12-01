"""Download the bundled synthetic upload examples from a fixed list."""
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

from django.http import FileResponse, Http404
from django.views.decorators.http import require_GET

from .access import management

ARCHIVE = Path(__file__).with_name("samples") / "사내규정_드롭테스트.zip"
FILES = {
    "hwpx": ("HWPX", "고객상담_운영규정.hwpx"),
    "xlsx": ("XLSX", "고객상담_운영규정.xlsx"),
    "xlsm": ("XLSM", "고객상담_운영규정.xlsm"),
    "pptx": ("PPTX", "고객상담_운영규정.pptx"),
    "pdf-text": ("텍스트 PDF", "고객상담_운영규정_텍스트.pdf"),
    "pdf-scan": ("스캔 PDF", "고객상담_운영규정_스캔.pdf"),
    "pdf-mixed": ("혼합 PDF", "고객상담_운영규정_혼합.pdf"),
}


@require_GET
@management
def download(request, actor, kind):
    if kind == "all":
        return FileResponse(ARCHIVE.open("rb"), as_attachment=True, filename=ARCHIVE.name)
    if kind not in FILES:
        raise Http404
    _, name = FILES[kind]
    with ZipFile(ARCHIVE) as archive:
        sample = BytesIO(archive.read(name))
    return FileResponse(sample, as_attachment=True, filename=name)
