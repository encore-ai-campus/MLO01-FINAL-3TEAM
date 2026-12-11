"""Resolve local Office package parts and verify the declared file format."""
import posixpath

from .document import DocumentError, read_xml


def relationships(archive, part):
    directory, name = posixpath.split(part)
    rels = posixpath.join(directory, "_rels", name + ".rels")
    if rels not in archive.namelist():
        return {}
    output = {}
    for item in read_xml(archive, rels):
        if item.get("TargetMode") == "External":
            continue
        target = posixpath.normpath(posixpath.join(directory, item.attrib["Target"])).lstrip("/")
        output[item.attrib["Id"]] = (item.attrib["Type"].rsplit("/", 1)[-1], target)
    return output


def office_document(archive, fmt, expected_type):
    types = read_xml(archive, "[Content_Types].xml")
    main = [target for kind, target in relationships(archive, "").values() if kind == "officeDocument"]
    overrides = {item.attrib["PartName"].lstrip("/"): item.attrib["ContentType"]
                 for item in types if "PartName" in item.attrib}
    defaults = {item.attrib["Extension"]: item.attrib["ContentType"] for item in types if "Extension" in item.attrib}
    if len(main) != 1 or overrides.get(main[0], defaults.get(main[0].rsplit(".", 1)[-1])) != expected_type:
        raise DocumentError(f"파일의 실제 형식이 {fmt.upper()}와 다릅니다. 원본 편집기에서 해당 형식으로 다시 저장해 주세요.")
    if fmt != "xlsm":
        macro_part = any(name.rsplit("/", 1)[-1].lower() == "vbaproject.bin" for name in archive.namelist())
        declared_types = (item.attrib["ContentType"].lower() for item in types)
        if macro_part or any("vbaproject" in mime or "macrosheet" in mime for mime in declared_types):
            raise DocumentError(f"매크로를 포함한 파일은 {fmt.upper()}로 등록할 수 없습니다.")
    return main[0]
