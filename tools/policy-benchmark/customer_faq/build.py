"""고객용 FAQ 520문항의 검토용 사본을 만들고 실제 파서 결과를 검사한다."""
import argparse
import hashlib
import io
import json
from pathlib import Path
import re

from docx import Document

from apps.skills.policy.scripts.parse_docx import parse_docx

HERE = Path(__file__).resolve().parent
QUESTION = re.compile(r"Q(\d+)  (.+)")
COUNT = 520


def digest(data):
    return hashlib.sha256(data).hexdigest()


def sections(doc):
    """Return the original paragraphs so the template, styles and locations survive."""
    questions = {}
    current = None
    for number, p in enumerate(doc.paragraphs, 1):
        if p.style.name == "Heading 1":
            current = None
        elif p.style.name == "Heading 2":
            match = QUESTION.fullmatch(p.text)
            if not match or int(match[1]) != len(questions) + 1:
                raise ValueError(f"문항 번호 누락 또는 중복 (문단 {number})")
            current = int(match[1])
            questions[current] = [p]
        elif current is not None:
            questions[current].append(p)
    if len(questions) != COUNT or any(len(rows) < 2 for rows in questions.values()):
        raise ValueError("520개 문항과 각 문항의 답변이 필요합니다.")
    return questions


def revise(source, changes):
    doc = Document(io.BytesIO(source))
    groups = sections(doc)
    expected = parse_docx("FAQ.docx", source)
    if len(expected) != COUNT:
        raise ValueError("파싱 문항 수 불일치")
    seen = set()
    for record in changes:
        number = record["number"]
        if type(number) is not int or number not in groups or number in seen:
            raise ValueError(f"대상 문항 번호 오류 {number}")
        seen.add(number)
        paragraphs = groups[number]
        title, body = record["title"], record["paragraphs"]
        if not isinstance(body, list) or len(body) != len(paragraphs) - 1:
            raise ValueError(f"Q{number} 문단 수 변경")
        for value in [title, *body]:
            if not isinstance(value, str) or not value.strip() or len(value.splitlines()) != 1 or value != value.strip():
                raise ValueError(f"Q{number} 제목 또는 본문 오류")
        heading = f"Q{number:02}  {title}"
        section = expected[number - 1]
        group, _, leaf = section["heading"].rpartition(" › ")
        if not group or leaf != paragraphs[0].text:
            raise ValueError(f"Q{number} 제목 경로 불일치")
        section.update(heading=f"{group} › {heading}", body="\n".join(body))
        for p, text in zip(paragraphs, [heading, *body]):
            if len(p.runs) != 1:
                raise ValueError(f"Q{number} 원본 서식 확인 필요")
            p.runs[0].text = text
    target = io.BytesIO()
    doc.save(target)
    data = target.getvalue()
    parsed = parse_docx("FAQ.docx", data)
    if parsed != expected:
        raise ValueError("재파싱 결과가 다릅니다. 본문과 위치를 확인하세요.")
    for field in ("heading", "body"):
        values = [s[field] for s in parsed]
        if field == "heading":
            values = [QUESTION.fullmatch(s.rsplit(" › ", 1)[-1])[2] for s in values]
        if len({"".join(v.split()) for v in values}) != COUNT:
            raise ValueError(f"중복된 문항 {field}")
    return data


def keep_partial_returns(manifest):
    """Leave Q321–330 at their original wording in a separate control document."""
    original = set(range(321, 331))
    changes = manifest["changes"]
    removed = [c["number"] for c in changes if c["number"] in original]
    if len(removed) != len(original) or set(removed) != original:
        raise ValueError("부분 반품 대조군 10문항을 확인하세요")
    return {**manifest, "changes": [c for c in changes if c["number"] not in original]}


def build(source, output, manifest):
    if output.suffix.lower() != ".docx":
        raise ValueError("DOCX 출력 파일을 지정하세요.")
    data = source.read_bytes()
    if digest(data) != manifest["source_sha256"]:
        raise ValueError("기준판 SHA-256 불일치. 다른 판본에는 적용할 수 없습니다.")
    result = revise(data, manifest["changes"])
    with output.open("xb") as f:
        f.write(result)
    return digest(result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--keep-partial-returns", action="store_true",
                        help="대조용 사본에서 Q321~330만 기준판 문구 유지")
    args = parser.parse_args()
    spec = json.loads((HERE / "revision.json").read_text(encoding="utf-8"))
    if args.keep_partial_returns:
        spec = keep_partial_returns(spec)
    print(build(args.source, args.output, spec))
