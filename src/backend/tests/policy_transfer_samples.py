"""Synthetic regulations in native Word and Excel tables, with independent expected outcomes."""
from io import BytesIO

from docx import Document
from docx.oxml import OxmlElement
from openpyxl import Workbook
from openpyxl.worksheet.table import Table

from apps.skills.policy.scripts.parse_policy import parse_policy


def sample_documents():
    doc = Document()
    for heading, entries in (
        ("현장 인계", [
            ("폐관 후 악기 반납", "경비실은 접수하지 않는다.", "다음 개관일에 무대 창구로 가져온다."),
            ("흙이 묻은 탐사화", "침수 흔적이 있으면 건조기를 사용하지 않는다.", "솔로 닦은 뒤 건조대에 둔다."),
            ("외부 행사 점자 지도", "마지막 한 장은 외부로 대출하지 않는다.", "방문자에게 지도 복사본을 제공한다.")]),
        ("인쇄와 복제", [
            ("소리책 녹음본", "낭독자 동의가 없으면 내려받을 수 없다.", "열람 단말기에서만 재생한다."),
            ("별자리 도판 인쇄", "형광 잉크 도판은 복사하지 않는다.", "대체 흑백 자료를 제공한다."),
            ("탐사화 표본 사진", "위치 표식은 공개하지 않는다.", "기록용 사진에서 좌표를 지운다.")]),
        ("야간 접수", [
            ("무인 악기 반납함", "활과 현은 무인함에 넣지 않는다.", "관리 번호를 입력하고 빈 케이스만 맡긴다."),
            ("점자 지도 제작 요청", "학교 휴무일에는 당일 수령할 수 없다.", "교정 담당자의 서명을 받는다."),
            ("녹음실 출입", "미성년자는 단독 입실할 수 없다.", "예약표에 동행자를 적는다.")]),
    ):
        doc.add_heading(heading, level=1)
        table = doc.add_table(rows=1, cols=3)
        table.rows[0]._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
        for cell, value in zip(table.rows[0].cells, ("방문 이유", "그대로 진행할 수 없는 때", "현장 안내")):
            cell.text = value
        for row in entries:
            for cell, value in zip(table.add_row().cells, row):
                cell.text = value
    doc.add_heading("장기 보관", level=1)
    doc.add_paragraph("기증받은 필름 원본은 서고에서 12개월 동안 보관한다.")
    doc.add_paragraph("다만, 곰팡이가 발견되면 기간에 관계없이 즉시 격리한다.")
    doc.add_paragraph("일반 인쇄 기증품은 이 목록에서 관리하지 않는다.")

    book = Workbook()
    book.remove(book.active)
    for idx, (heading, columns, rows) in enumerate((
        ("무대 비품", ("고정쇠", "식별 표식", "반출 제한", "받침대"), [
            ("3개", "이동식 보면대 P7", "야외 공연에는 반출하지 않는다.", "1개"),
            ("7개", "접이식 보면대 P8", "부식 흔적이 있으면 대여하지 않는다.", "2개")]),
        ("사전 점검", ("감독 기록", "경보가 울린 지점", "이용자에게 알릴 말"), [
            ("실외 점검표에 적는다.", "무대 승강기 경보", "담당 기사 점검 전까지 승강기를 멈춘다."),
            ("창문을 잠근다.", "서고 누수 경보", "필름 상자를 마른 선반으로 옮긴다."),
            ("임시 표식을 단다.", "금관악기 부식", "수리 부서에서 대여 가능 여부를 회신한다.")]),
        ("예약 변경", ("접수 창구", "신청 사유", "예정 시간"), [
            ("무대 창구", "야외 공연을 실내로 전환", "빈 강당을 배정한 뒤 입장 시간을 알린다."),
            ("기록실", "필름 열람 순서 변경", "보존 담당자가 승인하기 전에는 기존 시간을 유지한다."),
            ("자료실", "낭독실 예약 연장", "다음 예약이 있는 날에는 연장을 허용하지 않는다.")]),
        ("방문자 안내", ("방문 동선", "빌린 물품", "회수 담당"), [
            ("정문에 도착하면 초인종을 누른다.", "휴대용 경보기", "보안 직원이 회수한다."),
            ("서문으로 이동한다.", "야간 공연 의상", "의상실에서 오염 검사를 한다.")]),
    )):
        sheet = book.create_sheet(heading)
        for row in (columns, *rows):
            sheet.append(row)
        sheet.add_table(Table(displayName=f"Rules{idx}", ref=sheet.dimensions))
    docs = []
    for name, file in (("방문객 업무 수첩.docx", doc), ("공동시설 당직 일지.xlsx", book)):
        data = BytesIO()
        file.save(data)
        docs.append((name, data.getvalue()))
    return docs


# A pair is one counselor turn. Each expectation names a section and mandatory facts.
CASES = (
    (("문 닫은 뒤 악기를 돌려주면 경비실에 맡겨도 돼요?", "현장 인계", ("경비실", "다음 개관일")),
     ("P8 보면대 고정쇠와 받침대 수량은? 부식 흔적이 있어요.", "무대 비품", ("7개", "2개", "대여하지"))),
    (("서고 누수 경보가 울렸을 때 필름 상자는 어디로 옮겨요?", "사전 점검", ("마른 선반",)),
     ("기증 필름 원본에 곰팡이가 있어도 12개월간 그대로 보관해요?", "장기 보관", ("12개월", "즉시 격리"))),
    (("점자 지도가 마지막 한 장인데 외부 행사에 빌려줘도 돼요?", "현장 인계", ("대출하지", "복사본")),
     ("낭독실 뒤에 다음 예약이 있어도 연장할 수 있나요?", "예약 변경", ("다음 예약", "허용하지"))),
    (("무인 반납함에 악기 활도 넣어도 돼요?", "야간 접수", ("넣지", "빈 케이스")),
     ("야간 공연 의상은 어느 문으로 가서 반납하나요?", "방문자 안내", ("서문", "의상실"))),
    (("야외 공연에 쓸 P7 보면대의 받침대랑 고정쇠는 몇 개죠?", "무대 비품", ("3개", "1개", "반출하지")),
     ("형광 잉크로 찍은 별자리 도판을 복사하고 싶대요.", "인쇄와 복제", ("복사하지", "흑백"))),
    (("낭독자 동의 없이 소리책 녹음본을 내려받으려면요?", "인쇄와 복제", ("동의", "단말기")),
     ("휴무일에 학교에서 점자 지도 제작을 요청하면 바로 수령해요?", "야간 접수", ("당일 수령", "서명"))),
)


def sources():
    records = []
    for title, contents in sample_documents():
        for section in parse_policy(title, contents):
            records.append(dict(section_id=str(len(records)), title=title, version_no=1,
                                heading_path=section["heading"], body_text=section["body"],
                                source_positions=section["positions"]))
    return records
