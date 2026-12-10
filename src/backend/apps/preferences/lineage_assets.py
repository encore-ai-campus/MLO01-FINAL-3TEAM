"""Trace deployed view definitions and the Grafana queries shipped with the app."""

import json
import re
from functools import lru_cache
from urllib.parse import quote, urlencode

from django.conf import settings

from config.database import fetch_rows, read_snapshot

from .lineage_columns import projected_columns, used_columns


TICKET_VIEW = "public.visible_ticket"
PROJECT_RELATION = re.compile(r"(?:public|voc|voc_monitor)\.[a-z_][a-z_0-9]*\Z")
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


def dashboard_panels(board):
    """Include panels stored inside collapsed Grafana diagnostic rows."""
    for panel in (board or {}).get("panels", ()):
        if panel.get("type") == "row":
            yield from dashboard_panels(panel)
        else:
            yield panel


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


def grafana_panel_url(base, uid, panel_id):
    if not base or panel_id is None:
        return ""
    return f"{base}/d/{quote(uid, safe='')}?{urlencode({'viewPanel': panel_id})}"


class AssetGraph:
    def __init__(self, title, downstream=False):
        self.title = title
        self.downstream = downstream
        self.nodes, self.records, self.links, self.positions = {}, {}, {}, {}
        self.ids = {}
        self.urls = {}

    def add(self, name, kind, column, fields, *, key=None, url=""):
        key = key or name
        if key not in self.ids:
            identifier = self.ids[key] = f"asset-{len(self.ids)}"
            top = 28 + sum(1 for x, _ in self.positions.values() if x == column) * 100
            self.positions[identifier] = (column, top)
            self.nodes[identifier] = (name, kind, [])
            self.records[identifier] = fields
            if url:
                self.urls[identifier] = url

    def edge(self, source, target, label, evidence, steps):
        key = (self.ids[source], self.ids[target])
        link = self.links.setdefault(key, {
            "from": key[0], "to": key[1], "label": label, "basis": evidence,
            "queries": [], "maps": [], "reference": False,
        })
        link["queries"].extend(step for step in steps if step not in link["queries"])

    def data(self):
        return {"nodes": self.nodes, "records": self.records, "links": list(self.links.values()),
                "positions": self.positions, "title": self.title, "downstream": self.downstream, "urls": self.urls}


def downstream_entries(source, column):
    with read_snapshot() as cursor:
        schema = {}
        if column:
            cursor.execute("SET LOCAL search_path = pg_catalog")
            cursor.execute("""
                SELECT n.nspname,c.relname,a.attname
                FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid
                JOIN pg_namespace n ON n.oid=c.relnamespace
                WHERE n.nspname IN ('public','voc','voc_monitor')
                  AND c.relkind IN ('r','p','v','m','f') AND a.attnum>0 AND NOT a.attisdropped
            """)
            for namespace, relation, field in cursor.fetchall():
                schema.setdefault(namespace, {}).setdefault(relation, {})[field] = "UNKNOWN"
        cursor.execute("""
            WITH RECURSIVE view_links AS MATERIALIZED (
                SELECT DISTINCT s.oid AS source_id,v.oid AS view_id,d.refobjsubid AS source_column
                FROM pg_rewrite r
                JOIN pg_class v ON v.oid=r.ev_class JOIN pg_namespace vn ON vn.oid=v.relnamespace
                JOIN pg_depend d ON d.classid='pg_rewrite'::regclass AND d.objid=r.oid
                    AND d.refclassid='pg_class'::regclass
                JOIN pg_class s ON s.oid=d.refobjid JOIN pg_namespace sn ON sn.oid=s.relnamespace
                WHERE r.rulename='_RETURN' AND s.oid<>v.oid
                  AND v.relkind IN ('v','m') AND s.relkind IN ('r','p','v','m','f')
                  AND vn.nspname IN ('public','voc','voc_monitor') AND sn.nspname IN ('public','voc','voc_monitor')
            ), reachable(oid,depth) AS (
                SELECT c.oid,0 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                WHERE n.nspname||'.'||c.relname=%s AND c.relkind IN ('r','p','v','m','f')
                UNION
                SELECT l.view_id, p.depth+1 FROM reachable p JOIN view_links l ON l.source_id=p.oid
                WHERE p.depth<6
            ), assets AS (
                SELECT oid,max(depth) AS depth FROM reachable GROUP BY oid
            )
            SELECT n.nspname||'.'||c.relname AS name,c.relkind AS kind,a.depth,
                   CASE WHEN c.relkind IN ('v','m') THEN pg_get_viewdef(c.oid,true) END AS definition,
                   ARRAY(SELECT DISTINCT sn.nspname||'.'||s.relname FROM view_links l
                         JOIN assets parent ON parent.oid=l.source_id
                         JOIN pg_class s ON s.oid=parent.oid JOIN pg_namespace sn ON sn.oid=s.relnamespace
                         WHERE l.view_id=a.oid ORDER BY 1) AS parents,
                   ARRAY(SELECT ARRAY[sn.nspname||'.'||s.relname,att.attname::text] FROM view_links l
                         JOIN assets parent ON parent.oid=l.source_id
                         JOIN pg_class s ON s.oid=parent.oid JOIN pg_namespace sn ON sn.oid=s.relnamespace
                         JOIN pg_attribute att ON att.attrelid=s.oid AND att.attnum=l.source_column
                         WHERE l.view_id=a.oid) AS referenced_columns
            FROM assets a JOIN pg_class c USING(oid) JOIN pg_namespace n ON n.oid=c.relnamespace
            ORDER BY a.depth,name
        """, (source,))
        return fetch_rows(cursor), schema


def downstream_trace(source, column="", *, grafana_base=""):
    title = f"{source}.{column}" if column else source
    graph = AssetGraph(f"{title}의 하류", downstream=True)
    entries, schema = downstream_entries(source, column)
    tracked = {source: {column}}
    if column:
        namespace, relation = source.split(".")
        if column not in schema.get(namespace, {}).get(relation, {}):
            entries = []
        for entry in entries:
            if entry["name"] == source:
                continue
            inputs = {(parent, field) for parent, field in entry["referenced_columns"]
                      if field in tracked.get(parent, ())}
            entry["parents"] = sorted({parent for parent, _ in inputs})
            if inputs:
                tracked[entry["name"]] = projected_columns(entry["definition"], schema, inputs)
        entries = [entry for entry in entries if entry["name"] in tracked]

    for entry in entries:
        fields = {"확인 근거": "PostgreSQL 카탈로그"}
        if column:
            fields["선택한 컬럼" if entry["name"] == source else "연결된 출력 컬럼"] = (
                ", ".join(sorted(tracked[entry["name"]])) or None
            )
        if entry["definition"]:
            fields["뷰 SQL"] = entry["definition"]
        name = title if entry["name"] == source else entry["name"]
        graph.add(name, REL_TYPES[entry["kind"]], 18 + entry["depth"] * 260, fields, key=entry["name"])
    for entry in entries:
        for parent in entry["parents"]:
            graph.edge(parent, entry["name"], f'{entry["name"]} 뷰 참조', "PostgreSQL 카탈로그",
                       [("뷰 SQL", entry["definition"])])

    panel_column = 18 + max((entry["depth"] + 1 for entry in entries), default=1) * 260
    for uid, board in dashboards().items():
        for panel in dashboard_panels(board):
            for language, query, inputs in panel_queries(panel):
                sources = {name for name in inputs if name in graph.ids}
                if language != "SQL" or not sources:
                    continue
                if column:
                    sources &= {name for name, field in used_columns(query, schema) if field in tracked.get(name, ())}
                    if not sources:
                        continue
                key = f'{uid}:{panel["id"]}'
                graph.add(panel["title"], f'Grafana · {board["title"]}', panel_column,
                          {"대시보드": board["title"], "대시보드 UID": uid, "패널 ID": panel["id"]},
                          key=key, url=grafana_panel_url(grafana_base, uid, panel["id"]))
                for name in sorted(sources):
                    graph.edge(name, key, f'패널 조회 · {panel["title"]}', "Grafana 패널 정의", [("SQL", query)])

    if not entries:
        graph.add(title, "DB 자산", 18, {"확인 근거": "현재 연결 DB에서 자산을 찾을 수 없습니다."})
    return graph.data()


def asset_trace(asset, panel_id, *, grafana_base=""):
    catalog = dashboards()
    choices = [(TICKET_VIEW, "티켓 조회 뷰"), *((uid, data["title"]) for uid, data in catalog.items())]
    asset = asset if asset in catalog else TICKET_VIEW
    board = catalog.get(asset)
    panels = [(panel, queries) for panel in dashboard_panels(board)
              if (queries := panel_queries(panel))]
    panel, queries = next(((panel, items) for panel, items in panels if str(panel["id"]) == panel_id),
                          panels[0] if panels else ({}, []))
    relation_names = sorted({source for language, _, sources in queries if language == "SQL" for source in sources})
    objects, dependencies = relations(relation_names if board else [TICKET_VIEW])
    graph = AssetGraph(board["title"] if board else TICKET_VIEW)

    for name in relation_names if board else [TICKET_VIEW]:
        obj = objects.get(name)
        kind = REL_TYPES.get(obj["kind"], "DB 자산") if obj else "DB 자산"
        fields = {"확인 근거": "PostgreSQL 카탈로그" if obj else "현재 연결 DB에서 자산을 찾을 수 없습니다."}
        if obj and obj["definition"]:
            fields["뷰 SQL"] = obj["definition"]
        graph.add(name, kind, 318 if board else 530, fields)

    for dependency in dependencies:
        source, view = dependency["source_name"], dependency["view_name"]
        graph.add(source, REL_TYPES[dependency["kind"]], 18, {"확인 근거": "PostgreSQL 카탈로그"})
        graph.edge(source, view, "뷰가 참조하는 DB 자산", "PostgreSQL 카탈로그",
                   [("뷰 SQL", objects[view]["definition"])])

    if board:
        board_name = board["title"]
        panel_name = panel.get("title", "선택 가능한 패널 쿼리가 없습니다.")
        graph.add(board_name, "Grafana 대시보드", 630,
                  {"대시보드 UID": asset, "패널": panel_name,
                   **{f"{language} {index}": text for index, (language, text, _) in enumerate(queries, 1)}},
                  url=grafana_panel_url(grafana_base, asset, panel.get("id")))
        for language, query, sources in queries:
            for source in sources:
                if language == "PromQL":
                    producer = next((name for prefix, name in METRIC_ORIGINS if source.startswith(prefix)), None)
                    graph.add(source, "Prometheus 지표", 318, {"수집 구성요소": producer, "PromQL": query})
                graph.edge(source, board_name, f"패널 조회 · {panel_name}", "Grafana 패널 정의",
                           [(language, query)])

    return {
        "asset_choices": choices, "asset_selection": asset, "asset_panel": panel.get("id"),
        "asset_panels": [(entry["id"], entry["title"]) for entry, _ in panels],
        "asset_map": graph.data(),
    }
