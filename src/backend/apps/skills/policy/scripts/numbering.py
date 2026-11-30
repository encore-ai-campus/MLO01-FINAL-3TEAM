"""Render Word's ordinary automatic numbering, which Paragraph.text omits."""
import re

from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml.ns import qn


def value(element, tag, default=None):
    child = element.find(qn("w:" + tag)) if element is not None else None
    return child.get(qn("w:val"), default) if child is not None else default


class WordNumbering:
    def __init__(self, document):
        try:
            root = document.part.part_related_by(RT.NUMBERING).element
        except KeyError:
            root = ()
        self.nums = {e.get(qn("w:numId")): e for e in root if e.tag == qn("w:num")}
        self.abstract = {e.get(qn("w:abstractNumId")): e for e in root if e.tag == qn("w:abstractNum")}
        self.counts = {}

    def level(self, num, depth):
        override = num.find(f"{qn('w:lvlOverride')}[@{qn('w:ilvl')}='{depth}']")
        definition = override.find(qn("w:lvl")) if override is not None else None
        if definition is None:
            abstract = self.abstract[value(num, "abstractNumId")]
            definition = abstract.find(f"{qn('w:lvl')}[@{qn('w:ilvl')}='{depth}']")
        if definition is None:
            raise ValueError("missing Word numbering level")
        start = int(value(override, "startOverride", value(definition, "start", "1")))
        return definition, start

    def text(self, paragraph):
        properties = paragraph._p.find(qn("w:pPr"))
        direct = properties.find(qn("w:numPr")) if properties is not None else None
        number = value(direct, "numId")
        depth = value(direct, "ilvl")
        style = paragraph.style
        seen = set()
        while number is None and style is not None and style.style_id not in seen:
            seen.add(style.style_id)
            inherited = style.element.find(f"{qn('w:pPr')}/{qn('w:numPr')}")
            number = value(inherited, "numId")
            depth = depth if depth is not None else value(inherited, "ilvl")
            style = style.base_style
        if not number or number == "0":
            return paragraph.text
        num, depth = self.nums[number], int(depth or "0")
        definition, start = self.level(num, depth)
        counts = self.counts.setdefault(number, {})
        counts[depth] = counts.get(depth, start - 1) + 1
        for child in list(counts):
            if child > depth:
                child_level, _ = self.level(num, child)
                restart = int(value(child_level, "lvlRestart", str(child)))
                if restart and depth < restart:
                    del counts[child]
        pattern = value(definition, "lvlText", "")
        if value(definition, "numFmt") == "bullet":
            prefix = "•"
        else:
            def substitute(match):
                index = int(match[1]) - 1
                level, first = self.level(num, index)
                current = counts.get(index, first)
                fmt = value(level, "numFmt", "decimal")
                if fmt == "decimal":
                    return str(current)
                if fmt == "decimalZero":
                    return str(current).zfill(2)
                if fmt in ("lowerLetter", "upperLetter") and 1 <= current <= 26:
                    return chr(ord("a" if fmt == "lowerLetter" else "A") + current - 1)
                if fmt == "decimalEnclosedCircle" and 1 <= current <= 20:
                    return chr(0x2460 + current - 1)
                raise ValueError("unsupported Word numbering format")
            prefix = re.sub(r"%([1-9])", substitute, pattern)
        return f"{prefix} {paragraph.text}".strip()
