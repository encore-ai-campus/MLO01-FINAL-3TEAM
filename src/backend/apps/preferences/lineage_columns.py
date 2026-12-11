"""Resolve column references without executing the SQL being inspected."""

import re

from sqlglot import exp, parse_one
from sqlglot.errors import SqlglotError
from sqlglot.lineage import lineage
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import build_scope


GRAFANA_VARIABLE = re.compile(r"\$__time(?:From|To)\(\)|\$\{[a-zA-Z0-9_:]+\}")


def query_scope(query, schema):
    try:
        parsed = parse_one(GRAFANA_VARIABLE.sub("NULL", query), read="postgres")
        return build_scope(qualify(parsed, dialect="postgres", schema=schema, db="public",
                                   validate_qualify_columns=False, infer_schema=False, identify=False))
    except SqlglotError:
        return None


def table_name(table):
    return f"{table.db or 'public'}.{table.name}"


def used_columns(query, schema):
    root = query_scope(query, schema)
    if root is None:
        return set()
    references = set()
    for scope in root.traverse():
        for column in scope.columns:
            table = scope.sources.get(column.table)
            if isinstance(table, exp.Table):
                references.add((table_name(table), column.name))
    return references


def projected_columns(query, schema, inputs):
    root = query_scope(query, schema)
    if root is None:
        return set()
    outputs = set()
    for field in root.expression.named_selects:
        try:
            trace = lineage(field, root.expression, scope=root, dialect="postgres", copy=False)
        except SqlglotError:
            continue
        if any((table_name(node.expression), node.name.rsplit(".", 1)[-1].strip('"')) in inputs
               for node in trace.walk() if isinstance(node.expression, exp.Table)):
            outputs.add(field)
    return outputs
