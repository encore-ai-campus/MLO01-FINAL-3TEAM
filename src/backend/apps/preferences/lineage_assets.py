"""Trace deployed view definitions and the Grafana queries shipped with the app."""

import json
import re
from functools import lru_cache

from django.conf import settings

from config.database import fetch_rows, read_snapshot


TICKET_VIEW = "public.visible_ticket"
SQL_RELATION = re.compile(r"\b(?:from|join)\s+((?:public|voc|voc_monitor)\.[a-z_][a-z_0-9]*)\b", re.I)
PROM_METRIC = re.compile(r"\b(?:(?:voc_|traefik_)[a-zA-Z0-9_:]+|up(?=\s*\{))")
QUOTED_LABEL = re.compile(r'"(?:[^"\\]|\\.)*"')
REL_TYPES = {"r": "PostgreSQL 테이블", "p": "파티션 테이블", "v": "PostgreSQL 뷰",
             "m": "머티리얼라이즈드 뷰", "f": "외부 테이블"}
METRIC_ORIGINS = (
    ("voc_model_", "모델 서빙 · src/ml/serving/server.py"),
    ("voc_flink_", "Flink · src/monitoring/exporter.py"),
    ("voc_collector_", "수집기 · src/monitoring/exporter.py"),
    ("voc_kafka_", "Kafka · src/monitoring/exporter.py"),
    ("traefik_", "Traefik · Prometheus 수집"),
    ("up", "Prometheus · 수집 대상 상태"),
)


@lru_cache(maxsize=1)
def dashboards():
    folder = settings.BASE_DIR.parent / "monitoring" / "grafana" / "dashboards"
    return {data["uid"]: data for path in sorted(folder.glob("*.json"))
            if (data := json.loads(path.read_text(encoding="utf-8"))).get("uid")}


def panel_queries(panel):
    queries = []
    for target in panel.get("targets", ()):
        if sql := target.get("rawSql"):
            queries.append(("SQL", sql, sorted(set(SQL_RELATION.findall(sql)))))
        if expression := target.get("expr"):
            metrics = sorted(set(PROM_METRIC.findall(QUOTED_LABEL.sub("", expression))))
            queries.append(("PromQL", expression, metrics))
    return queries


def relations(names):
    if not names:
        return {}, []
    with read_snapshot() as cursor:
        cursor.execute("""
            SELECT n.nspname||'.'||c.relname AS name, c.relkind AS kind,
                   CASE WHEN c.relkind IN ('v','m') THEN pg_get_viewdef(c.oid,true) END AS definition
            FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname||'.'||c.relname=ANY(%s)
        """, (names,))
        objects = {row["name"]: row for row in fetch_rows(cursor)}
        cursor.execute("""
            SELECT DISTINCT vn.nspname||'.'||v.relname AS view_name,
                   sn.nspname||'.'||s.relname AS source_name,s.relkind AS kind
            FROM pg_rewrite r
            JOIN pg_class v ON v.oid=r.ev_class JOIN pg_namespace vn ON vn.oid=v.relnamespace
            JOIN pg_depend d ON d.classid='pg_rewrite'::regclass AND d.objid=r.oid
                AND d.refclassid='pg_class'::regclass
            JOIN pg_class s ON s.oid=d.refobjid JOIN pg_namespace sn ON sn.oid=s.relnamespace
            WHERE v.relkind IN ('v','m') AND s.relkind IN ('r','p','v','m','f') AND s.oid<>v.oid
              AND vn.nspname||'.'||v.relname=ANY(%s)
            ORDER BY view_name,source_name
        """, (names,))
        return objects, fetch_rows(cursor)


def asset_trace(asset, panel_id):
    catalog = dashboards()
    choices = [(TICKET_VIEW, "티켓 조회 뷰"), *((uid, data["title"]) for uid, data in catalog.items())]
    asset = asset if asset in catalog else TICKET_VIEW
    board = catalog.get(asset)
    panels = [(panel, queries) for panel in (board or {}).get("panels", ())
              if (queries := panel_queries(panel))]
    panel, queries = next(((panel, items) for panel, items in panels if str(panel["id"]) == panel_id),
                          panels[0] if panels else ({}, []))
    relation_names = sorted({source for language, _, sources in queries if language == "SQL" for source in sources})
    objects, dependencies = relations(relation_names if board else [TICKET_VIEW])
    nodes, records, links, positions = {}, {}, {}, {}
    ids = {}

    def add(name, kind, column, fields):
        if name not in ids:
            identifier = ids[name] = f"asset-{len(ids)}"
            top = 28 + sum(1 for x, _ in positions.values() if x == column) * 100
            positions[identifier] = (column, top)
            nodes[identifier] = (name, kind, [])
            records[identifier] = fields
        return ids[name]

    def edge(source, target, label, evidence, steps=()):
        key = (ids[source], ids[target])
        link = links.setdefault(key, {"from": key[0], "to": key[1], "label": label, "basis": evidence,
                                      "queries": [], "maps": [], "reference": False})
        link["queries"].extend(step for step in steps if step not in link["queries"])

    for name in relation_names if board else [TICKET_VIEW]:
        obj = objects.get(name)
        kind = REL_TYPES.get(obj["kind"], "DB 자산") if obj else "DB 자산"
        fields = {"확인 근거": "PostgreSQL 카탈로그" if obj else "현재 연결 DB에서 자산을 찾을 수 없습니다."}
        if obj and obj["definition"]:
            fields["뷰 SQL"] = obj["definition"]
        add(name, kind, 318 if board else 530, fields)

    for dependency in dependencies:
        source, view = dependency["source_name"], dependency["view_name"]
        add(source, REL_TYPES[dependency["kind"]], 18, {"확인 근거": "PostgreSQL 카탈로그"})
        edge(source, view, "뷰가 참조하는 DB 자산", "PostgreSQL 카탈로그",
             [("뷰 SQL", objects[view]["definition"])])

    if board:
        board_name = board["title"]
        panel_name = panel.get("title", "선택 가능한 패널 쿼리가 없습니다.")
        add(board_name, "Grafana 대시보드", 630,
            {"대시보드 UID": asset, "패널": panel_name,
             **{f"{language} {index}": text for index, (language, text, _) in enumerate(queries, 1)}})
        for language, query, sources in queries:
            for source in sources:
                if language == "PromQL":
                    producer = next((name for prefix, name in METRIC_ORIGINS if source.startswith(prefix)), None)
                    add(source, "Prometheus 지표", 318, {"수집 구성요소": producer, "PromQL": query})
                edge(source, board_name, f"패널 조회 · {panel_name}", "Grafana 패널 정의",
                     [(language, query)])

    return {
        "asset_choices": choices, "asset_selection": asset, "asset_panel": panel.get("id"),
        "asset_panels": [(entry["id"], entry["title"]) for entry, _ in panels],
        "asset_map": {"nodes": nodes, "records": records, "links": list(links.values()), "positions": positions,
                      "title": board["title"] if board else TICKET_VIEW},
    }
