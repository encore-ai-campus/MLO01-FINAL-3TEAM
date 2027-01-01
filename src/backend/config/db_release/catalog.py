"""PostgreSQL 16 structural contract. Never read business rows or export function bodies."""
import hashlib
import json
import re

SETTINGS_TABLES = {"messenger_destination", "quick_reply", "quick_reply_favorite", "staff_assignment_policy"}

SCOPES = {"platform": ("public", "voc", "knowledge", "voc_monitor", "evaluation"),
          "feature_store": ("feature_store",), "operators": ("public",)}

# Stable identities, not OIDs, physical column order, statistics, owners or sequences' values.
QUERIES = {
    "schema": "SELECT nspname, true FROM pg_namespace WHERE nspname = ANY(%s)",
    "relation": """SELECT name, relkind, relpersistence, relrowsecurity, relforcerowsecurity,
                 CASE WHEN relkind IN ('v','m') THEN pg_get_viewdef(oid,false) END, reloptions
                 FROM rel""",
    "column": """SELECT name||'.'||a.attname, format_type(a.atttypid,a.atttypmod),
                 a.attnotnull, a.attidentity, a.attgenerated, pg_get_expr(d.adbin,d.adrelid),
                 a.attcollation::regcollation::text
                 FROM rel JOIN pg_attribute a ON a.attrelid=rel.oid
                 LEFT JOIN pg_attrdef d ON d.adrelid=rel.oid AND d.adnum=a.attnum
                 WHERE a.attnum>0 AND NOT a.attisdropped AND relkind IN ('r','p','f')""",
    "constraint": """SELECT name||'.'||c.conname, pg_get_constraintdef(c.oid,false),c.convalidated
                    FROM rel JOIN pg_constraint c ON c.conrelid=rel.oid""",
    "index": """SELECT name||'.'||i.relname,regexp_replace(pg_get_indexdef(i.oid), '^CREATE (UNIQUE )?INDEX [^ ]+ ON ', ''),x.indisunique,x.indisvalid,x.indisready
               FROM rel JOIN pg_index x ON x.indrelid=rel.oid JOIN pg_class i ON i.oid=x.indexrelid""",
    "trigger": """SELECT name||'.'||t.tgname,pg_get_triggerdef(t.oid,false),t.tgenabled
                 FROM rel JOIN pg_trigger t ON t.tgrelid=rel.oid WHERE NOT t.tgisinternal""",
    "function": """SELECT n.nspname||'.'||p.proname||'('||oidvectortypes(p.proargtypes)||')',
                  pg_get_functiondef(p.oid) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
                  WHERE n.nspname=ANY(%s) AND p.prokind IN ('f','p') AND NOT EXISTS
                  (SELECT FROM pg_depend d WHERE d.classid='pg_proc'::regclass AND d.objid=p.oid AND d.deptype='e')""",
    "extension": "SELECT extname, true FROM pg_extension WHERE extname='vector'",
}
REL = """WITH rel AS (SELECT c.oid, n.nspname||'.'||c.relname AS name,c.relkind,c.relpersistence,
          c.relrowsecurity,c.relforcerowsecurity,c.reloptions FROM pg_class c JOIN pg_namespace n
          ON n.oid=c.relnamespace WHERE n.nspname=ANY(%s) AND c.relkind IN ('r','p','v','m','S','f')
          AND NOT EXISTS (SELECT FROM pg_depend d WHERE d.classid='pg_class'::regclass
                          AND d.objid=c.oid AND d.deptype='e')) """


def snapshot(cur, scope):
    cur.execute("SET LOCAL search_path = pg_catalog, public")
    cur.execute("SET LOCAL TimeZone = 'UTC'")
    cur.execute("SET LOCAL DateStyle = 'ISO, MDY'")
    cur.execute("SET LOCAL extra_float_digits = 1")
    result = {}
    for kind, query in QUERIES.items():
        if kind == "extension":
            if scope != "platform":
                continue
            cur.execute(query)
        else:
            prefix = "" if kind in ("schema", "function") else REL
            cur.execute(prefix + query, (list(SCOPES[scope]),))
        objects = {}
        for key, *definition in cur.fetchall():
            if scope == "operators" and kind != "schema" and not key.startswith("public.platform_operator_"):
                continue
            if kind == "column" and definition[0] in ("voc.vector", "voc.vector(1024)"):
                definition[0] = definition[0][4:]
            # Only the explicitly supported settings tables can move between
            # schemas. Keep foreign keys to every other table schema-sensitive.
            if kind in ("constraint", "index") and key.split(".")[1] in SETTINGS_TABLES:
                for table in SETTINGS_TABLES:
                    definition[0] = re.sub(r"(^|REFERENCES )(?:public|voc)\." + table + r"(?= |\()",
                                           r"\1" + table, definition[0])
            if key in objects:
                raise ValueError("ambiguous object " + key)
            raw = json.dumps(definition, ensure_ascii=False, separators=(",", ":"))
            objects[key] = "sha256:" + hashlib.sha256(raw.encode()).hexdigest()
        result[kind] = objects
    return result


def compare(expected, actual):
    # settings_schema.sql explicitly supports four settings tables in either schema.
    aliases = {name for name in SETTINGS_TABLES
               if "public." + name not in actual["relation"] and "voc." + name in actual["relation"]}
    for kind, wanted in expected.items():
        seen = {}
        for name, value in actual[kind].items():
            parts = name.split(".")
            if len(parts) >= 2 and parts[0] == "voc" and parts[1] in aliases:
                name = "public." + name[4:]
            seen[name] = value
        # A legacy constraint/index may still carry the old column name. Consume
        # at most one equivalent definition on the same relation per match.
        unmatched = set(seen) - set(wanted)
        for key in sorted(wanted):
            if key in seen:
                if wanted[key] != seen[key]:
                    yield "changed", kind, key
                continue
            alias = None
            if kind in ("constraint", "index"):
                alias = next((other for other in sorted(unmatched)
                              if other.rsplit(".", 1)[0] == key.rsplit(".", 1)[0]
                              and seen[other] == wanted[key]), None)
            if alias:
                unmatched.remove(alias)
                yield "renamed", kind, key
            else:
                yield "missing", kind, key
        for key in sorted(unmatched):
            yield "extra", kind, key
