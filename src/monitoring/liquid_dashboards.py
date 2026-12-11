"""Production Liquid Glass primary layouts with stable legacy diagnostic panel IDs."""
import copy
import json
from pathlib import Path

PRIMARY = Path(__file__).with_name("liquid_primary.json")


def panels_recursive(panels):
    for panel in panels:
        yield panel
        yield from panels_recursive(panel.get("panels", ()))


def compact(panel):
    p = copy.deepcopy(panel)
    options = p.setdefault("options", {})
    defaults = p.setdefault("fieldConfig", {}).setdefault("defaults", {})
    defaults["noValue"] = "—"
    if p["type"] == "stat":
        # Numeric 0/1 is deliberately retained instead of oversized status words.
        defaults.pop("mappings", None)
        options.update(textMode="value_and_name", text={"valueSize": 20, "titleSize": 11})
    if p["type"] == "bargauge":
        options.update(displayMode="basic", namePlacement="left",
                       text={"valueSize": 15, "titleSize": 11})
    return p


def apply(documents):
    primary = json.loads(PRIMARY.read_text(encoding="utf-8"))
    result = []
    for original in documents:
        d = copy.deepcopy(original)
        name = d["uid"].removeprefix("voc-")
        d["tags"].append("voc-liquid-glass")
        d["version"] = 3
        if name not in primary:
            result.append(d)
            continue
        # Preserve every existing diagnostic query and ID for bookmarked and lineage links.
        children = []
        y = 22
        for panel in panels_recursive(d["panels"]):
            if panel["type"] in ("row", "text"):
                continue
            p = compact(panel)
            p["gridPos"] = {"x": 0, "y": y, "w": 24, "h": min(10, max(5, p["gridPos"]["h"]))}
            y += p["gridPos"]["h"]
            children.append(p)
        d["panels"] = copy.deepcopy(primary[name]) + [{
            "id": 2000, "title": "상세 분석 · 펼쳐서 보기", "type": "row",
            "collapsed": True, "gridPos": {"x": 0, "y": 21, "w": 24, "h": 1},
            "panels": children,
        }]
        result.append(d)
    return result
