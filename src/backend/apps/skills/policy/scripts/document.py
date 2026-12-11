"""Common archive checks and citable sections for policy imports."""
import re
from io import BytesIO
from zipfile import ZipFile

from lxml import etree

MAX_FILE_MIB = 16
MAX_FILE = MAX_FILE_MIB * 1024 * 1024
FILE_SIZE_ERROR = f"내용이 있는 {MAX_FILE_MIB} MiB 이하의 규정 파일을 선택해 주세요."
MAX_EXPANDED = 32 * 1024 * 1024
COLUMN_REVIEW = " (OCR · 단 경계 불명확 · 원문 확인)"
COLUMN_REVIEW_MESSAGE = "스캔에서 좌우 조항의 경계를 확인하기 어렵습니다. 규정 원문을 확인해 주세요."
ARTICLE = re.compile(r"^제\s*\d+\s*([편장절조])(?:의\s*\d+)?(?=$|[\s(（\[.:：·])")
HEADER = re.compile(r"(?:구분|유형|분류|구간|종류|항목|내용|대상|조건|사유|여부|기준|방식|기간|기한|금액|수수료|처리|처리 방법|절차|예외|비고)$")


class DocumentError(ValueError):
    pass


def clause_column(label):
    return "".join(label.split()) in {"조항", "조문", "조항명", "조항번호", "조문번호"}


def checked_members(archive):
    members = archive.infolist()
    names = set(archive.namelist())
    if (len(members) > 1500 or len(names) != len(members)
            or sum(m.file_size for m in members) > MAX_EXPANDED or any(m.flag_bits & 1 for m in members)):
        raise DocumentError("암호를 해제하거나 문서를 분할해 다시 등록해 주세요.")
    return names


def read_xml(archive: ZipFile, name):
    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
    root = etree.parse(BytesIO(archive.read(name)), parser)
    if root.docinfo.doctype:
        raise DocumentError("DTD를 포함한 문서는 등록할 수 없습니다.")
    return root.getroot()


def article_level(text):
    match = ARTICLE.match(text)
    return "편장절조".index(match[1]) + 1 if match else None


def set_heading(levels, level, title):
    for old in list(levels):
        if old >= level:
            del levels[old]
    levels[level] = title


class Sections:
    def __init__(self):
        self.result = []
        self.lines = []
        self.positions = []
        self.path = ()
        self.size = 0

    def add(self, path, location, value):
        for part in value.splitlines():
            line = part.strip()
            if not line:
                continue
            if path != self.path:
                self.flush()
                self.path = path
            self.size += len(line) + len(location) + sum(map(len, path))
            if self.size > MAX_EXPANDED:
                raise DocumentError("추출된 규정이 너무 큽니다. 문서를 분할해 등록해 주세요.")
            self.lines.append(line)
            self.positions.append(location)

    def flush(self):
        if self.lines:
            start, end = self.positions[0], self.positions[-1]
            self.result.append({"heading": " › ".join(self.path) or "본문", "body": "\n".join(self.lines),
                                "locator": start if start == end else f"{start} ~ {end}", "positions": self.positions})
            self.lines, self.positions = [], []

    def finish(self):
        self.flush()
        if not self.result:
            raise DocumentError("추출할 본문이나 표가 없습니다. 텍스트가 포함된 문서를 등록해 주세요.")
        return self.result
