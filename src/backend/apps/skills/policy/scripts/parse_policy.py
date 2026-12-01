"""Route uploads using the declared extension and validate each underlying package."""
from io import BytesIO
from pathlib import Path
from struct import error as StructError
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile
from zlib import error as ZlibError

from lxml.etree import XMLSyntaxError
from openpyxl.utils.exceptions import CellCoordinatesException, IllegalCharacterError, InvalidFileException

from .document import MAX_FILE, DocumentError, checked_members
from .parse_docx import parse_docx
from .parse_hwpx import parse_hwpx
from .parse_xlsm import parse_xlsm

FORMATS = ("docx", "hwpx", "xlsm")


def parse_policy(filename, content):
    fmt = Path(filename).suffix.lower().lstrip(".")
    if fmt not in FORMATS or not content or len(content) > MAX_FILE:
        raise DocumentError("8 MiB 이하의 DOCX, HWPX 또는 XLSM 파일 한 개를 선택해 주세요.")
    try:
        if fmt == "docx":
            return parse_docx(filename, content)
        with ZipFile(BytesIO(content)) as archive:
            checked_members(archive)
            return parse_hwpx(archive) if fmt == "hwpx" else parse_xlsm(archive, content)
    except DocumentError:
        raise
    except (BadZipFile, StructError, ZlibError, XMLSyntaxError, ParseError, InvalidFileException, CellCoordinatesException,
            IllegalCharacterError, ArithmeticError, LookupError,
            TypeError, AttributeError, ValueError, RuntimeError, OSError, EOFError) as error:
        raise DocumentError(f"{fmt.upper()} 파일을 읽을 수 없습니다. 원본 편집기에서 해당 형식으로 다시 저장해 주세요.") from error
