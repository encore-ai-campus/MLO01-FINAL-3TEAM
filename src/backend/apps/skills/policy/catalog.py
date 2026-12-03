"""Recognize company-wide inventory requests before ranking individual clauses."""
import re


# Match the whole question so a subject such as "환불" stays in clause search.
CATALOG_REQUEST = re.compile(r"""
    (?:현재|지금)? (?:볼수있는|조회가능한)?
    (?:(?:우리|저희)(?:회사)?|회사|당사)? (?:에는|에서|에|의|는)?
    (?:현재|지금)? (?:상담할때|상담시)?
    (?:등록된|등록되어있는|등록돼있는|시행중인|적용중인|게시된|보유한|
       (?:조회|검색)가능한|(?:확인할|참고할|조회할|검색할|볼)수있는)?
    (?:전체|모든|어떤|무슨)?
    (?:사내|내부)? (?:규정(?:문서)?|정책|문서) (?:들)? (?:에는|은|는|이|가|을|를|의)?
    (?:전체|모두|전부)?
    (?:(?:목록|리스트|종류|제목|이름|문서명)(?:은|는|이|가|을|를|만)?
        (?:어떻게(?:돼|되나요)|뭐야|뭔가요)?)?
    (?:
        (?:뭐(?:뭐)?가?|무엇이|어떤(?:게|것이|것들이)|몇(?:건|개)가?)?
        (?:등록되어|등록돼|(?:확인할|조회할|검색할|볼)수)? 있(?:어|어요|나|나요|지|죠|습니까|는지)
      | 뭐뭐(?:야|예요)
    )?
    (?:좀|쭉|전부|모두)? (?:(?:알려|보여|나열해|정리해)(?:줘|줘요|주세요|줄래|줄래요|주실래요))?
""", re.VERBOSE)


def requests_catalog(question):
    text = "".join(question.split()).strip("?!.,？。！")
    text = re.sub(r"^안녕하세요[.!！。,]*", "", text)
    return CATALOG_REQUEST.fullmatch(text) is not None


def catalog_answer(titles):
    if not titles:
        return "안녕하세요. 현재 조회하실 수 있는 사내 규정이 없습니다. 게시 여부와 시행일을 관리자에게 확인해 주세요."
    listing = "\n".join(f"{i}. {title}" for i, title in enumerate(titles, 1))
    return f"안녕하세요. 현재 조회하실 수 있는 사내 규정은 다음 {len(titles)}건입니다.\n\n{listing}"
