"""Route uploads using the declared extension and validate each underlying package."""
from io import BytesIO
from pathlib import Path
from struct import error as StructError
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile
from zlib import error as ZlibError

from lxml.etree import XMLSyntaxError

from .document import FILE_SIZE_ERROR, MAX_FILE, DocumentError, checked_members

IMAGE_FORMATS = {"png": "PNG", "jpg": "JPEG", "jpeg": "JPEG", "webp": "WEBP"}
FORMATS = ("docx", "hwpx", "xlsx", "xlsm", "pptx", "pdf", *IMAGE_FORMATS)
UNSUPPORTED_FORMAT = "지원하지 않는 파일 형식입니다."


def validate_image_header(fmt, content):
    signature = {"png": b"\x89PNG\r\n\x1a\n", "jpg": b"\xff\xd8\xff",
                 "jpeg": b"\xff\xd8\xff", "webp": b"RIFF"}[fmt]
    if not content.startswith(signature) or (fmt == "webp" and content[8:12] != b"WEBP"):
        raise DocumentError("이미지 확장자와 실제 파일 형식을 확인해 주세요.")


def parse_policy(filename, content):
    fmt = Path(filename).suffix.lower().lstrip(".")
    if fmt not in FORMATS:
        raise DocumentError(UNSUPPORTED_FORMAT)
    if not content or len(content) > MAX_FILE:
        raise DocumentError(FILE_SIZE_ERROR)
    # URL checks and worker startup only need the supported extensions.
    # Load spreadsheet dependencies (including NumPy) only for spreadsheets.
    extra_errors = ()
    if fmt in ("xlsx", "xlsm"):
        from openpyxl.utils.exceptions import CellCoordinatesException, IllegalCharacterError, InvalidFileException
        from .parse_excel import parse_excel

        extra_errors = (CellCoordinatesException, IllegalCharacterError, InvalidFileException)
    elif fmt == "pptx":
        from pptx.exc import PythonPptxError
        from .parse_pptx import parse_pptx

        extra_errors = (PythonPptxError,)

    try:
        if fmt in IMAGE_FORMATS:
            from .parse_image import parse_image
            return parse_image(filename, content)
        if fmt == "pdf":
            from .parse_pdf import parse_pdf

            return parse_pdf(content)
        if fmt == "docx":
            from .parse_docx import parse_docx

            return parse_docx(filename, content)
        with ZipFile(BytesIO(content)) as archive:
            checked_members(archive)
            if fmt == "hwpx":
                from .parse_hwpx import parse_hwpx

                return parse_hwpx(archive)
            if fmt == "pptx":
                return parse_pptx(archive, content)
            return parse_excel(archive, content, fmt)
    except DocumentError:
        raise
    except (BadZipFile, StructError, ZlibError, XMLSyntaxError, ParseError,
            *extra_errors, ArithmeticError, LookupError,
            TypeError, AttributeError, ValueError, RuntimeError, OSError, EOFError) as error:
        raise DocumentError(f"{fmt.upper()} 파일을 읽을 수 없습니다. 원본 편집기에서 해당 형식으로 다시 저장해 주세요.") from error
