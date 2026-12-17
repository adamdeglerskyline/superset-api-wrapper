"""PostgreSQL SQL table lineage extraction powered by sqlglot."""

from __future__ import annotations

import re
from typing import Iterable

import sqlglot
import sqlglot.expressions as exp
from sqlglot.errors import ParseError
from sqlglot.optimizer.scope import Scope, traverse_scope

from .exceptions import SQLParseError
from .models import TableReference

_JINJA_COMMENT_RE = re.compile(r"\{#.*?#\}", re.DOTALL)
_JINJA_BLOCK_RE = re.compile(r"\{%-?\s*.*?\s*-?%\}", re.DOTALL)
_JINJA_EXPR_RE = re.compile(r"\{\{-?\s*.*?\s*-?\}\}", re.DOTALL)


def _strip_jinja(sql: str) -> str:
    """Sanitize Superset Jinja templating into parseable Postgres SQL."""
    cleaned = _JINJA_COMMENT_RE.sub(" ", sql)
    cleaned = _JINJA_BLOCK_RE.sub(" ", cleaned)
    cleaned = _JINJA_EXPR_RE.sub("'__jinja__'", cleaned)
    return cleaned


def _identifier_name(node: exp.Expression | str | None, normalize_case: bool) -> str | None:
    """Extract identifier name, preserving case for double-quoted Postgres identifiers."""
    if node is None:
        return None
    if isinstance(node, exp.Identifier):
        name = node.name
        if not name:
            return None
        if normalize_case and not node.quoted:
            return name.lower()
        return name
    if isinstance(node, str):
        if not node:
            return None
        return node.lower() if normalize_case else node
    return None


def _table_to_reference(
    table: exp.Table,
    default_schema: str | None,
    normalize_case: bool,
    database_name: str | None = None,
) -> TableReference | None:
    """Convert a sqlglot ``exp.Table`` node into a ``TableReference`` if physical."""
    if not isinstance(table.this, exp.Identifier):
        # Ignore table-valued functions like generate_series(...) or unnest(...)
        return None

    table_name = _identifier_name(table.this, normalize_case=normalize_case)
    if not table_name:
        return None

    schema_name = _identifier_name(table.args.get("db"), normalize_case=normalize_case)
    catalog_name = _identifier_name(table.args.get("catalog"), normalize_case=normalize_case)

    norm_default = (
        default_schema.lower()
        if (default_schema and normalize_case)
        else default_schema
    )

    return TableReference(
        table=table_name,
        schema=schema_name,
        catalog=catalog_name,
        default_schema=norm_default or None,
        database_name=database_name,
    )


def _collect_scope_cte_names(scope: Scope) -> set[str]:
    """Collect lowercase CTE names visible in the current scope and its ancestors."""
    names: set[str] = set()
    current: Scope | None = scope
    while current is not None:
        for cte_name in getattr(current, "cte_sources", {}) or {}:
            names.add(cte_name.lower())
        for cte in current.expression.find_all(exp.CTE):
            if cte.alias_or_name:
                names.add(cte.alias_or_name.lower())
        current = current.parent
    return names


def _extract_from_statement(
    statement: exp.Expression,
    default_schema: str | None,
    normalize_case: bool,
    database_name: str | None = None,
) -> list[TableReference]:
    """Extract physical TableReference objects from a single parsed AST statement."""
    refs: list[TableReference] = []

    try:
        scopes = traverse_scope(statement)
    except Exception:
        scopes = []

    if scopes:
        for scope in scopes:
            cte_names = _collect_scope_cte_names(scope)
            for source in scope.sources.values():
                if not isinstance(source, exp.Table):
                    continue
                if (
                    source.args.get("db") is None
                    and source.args.get("catalog") is None
                    and source.name.lower() in cte_names
                ):
                    continue
                ref = _table_to_reference(
                    source,
                    default_schema=default_schema,
                    normalize_case=normalize_case,
                    database_name=database_name,
                )
                if ref is not None:
                    refs.append(ref)
        return refs

    # Fallback for non-SELECT statements where traverse_scope returns nothing
    cte_names = {
        cte.alias_or_name.lower()
        for cte in statement.find_all(exp.CTE)
        if cte.alias_or_name
    }
    for table in statement.find_all(exp.Table):
        if (
            table.args.get("db") is None
            and table.args.get("catalog") is None
            and table.name.lower() in cte_names
        ):
            continue
        ref = _table_to_reference(
            table,
            default_schema=default_schema,
            normalize_case=normalize_case,
            database_name=database_name,
        )
        if ref is not None:
            refs.append(ref)

    return refs


def _dedupe_and_sort(refs: Iterable[TableReference]) -> list[TableReference]:
    """Deduplicate TableReference items and sort deterministically."""
    unique = set(refs)
    return sorted(
        unique,
        key=lambda r: (
            r.database_name or "",
            r.catalog or "",
            r.effective_schema or "",
            r.table,
        ),
    )


def extract_tables(
    sql: str,
    default_schema: str | None = None,
    *,
    strict: bool = False,
    normalize_case: bool = True,
    database_name: str | None = None,
) -> list[TableReference]:
    """Extract physical PostgreSQL source tables referenced by a SQL query.

    Handles CTEs (chained, nested, recursive, and CTEs sharing names with
    schema-qualified physical tables), nested subqueries (FROM, JOIN, WHERE,
    SELECT, HAVING, LATERAL), set operations (UNION/INTERSECT/EXCEPT), aliases,
    quoted Postgres identifiers, table-valued functions, and Superset Jinja
    template tags.

    Args:
        sql: PostgreSQL SQL query string.
        default_schema: Optional fallback schema applied when a table reference
            omits an explicit schema (accessible via ``TableReference.effective_schema``).
        strict: If True, raise ``SQLParseError`` when ``sqlglot`` fails to parse
            the query; if False, return ``[]`` on parse errors.
        normalize_case: If True (default), lowercase unquoted Postgres identifiers
            while preserving the case of double-quoted identifiers.

    Returns:
        Sorted, deduplicated list of ``TableReference`` objects.
    """
    if not sql or not sql.strip():
        return []

    cleaned_sql = _strip_jinja(sql)
    if not cleaned_sql.strip():
        return []

    try:
        statements = sqlglot.parse(cleaned_sql, read="postgres")
    except ParseError as exc:
        if strict:
            raise SQLParseError(f"Failed to parse Postgres SQL: {exc}") from exc
        return []

    all_refs: list[TableReference] = []
    for stmt in statements:
        if stmt is None:
            continue
        all_refs.extend(
            _extract_from_statement(
                stmt,
                default_schema=default_schema,
                normalize_case=normalize_case,
                database_name=database_name,
            )
        )

    return _dedupe_and_sort(all_refs)
