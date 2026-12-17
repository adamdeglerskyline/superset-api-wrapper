"""Unit tests for Postgres SQL table extraction."""

import pytest

from superset_api import SQLParseError, TableReference, extract_tables


def test_simple_select_with_and_without_schema():
    sql = "SELECT id, email FROM public.users u JOIN orders o ON u.id = o.user_id"
    refs = extract_tables(sql)
    assert refs == [
        TableReference(table="orders", schema=None),
        TableReference(table="users", schema="public"),
    ]


def test_default_schema_applies_only_when_schema_omitted():
    sql = "SELECT * FROM orders o JOIN analytics.events e ON o.id = e.order_id"
    refs = extract_tables(sql, default_schema="public")
    assert refs == [
        TableReference(table="events", schema="analytics", default_schema="public"),
        TableReference(table="orders", schema=None, default_schema="public"),
    ]
    assert refs[0].effective_schema == "analytics"
    assert refs[0].qualified_name == "analytics.events"
    assert refs[1].effective_schema == "public"
    assert refs[1].qualified_name == "public.orders"


def test_chained_and_nested_ctes_excluded():
    sql = """
    WITH base_orders AS (
        SELECT id, customer_id, amount FROM raw.orders WHERE status = 'paid'
    ),
    customer_totals AS (
        SELECT bo.customer_id, SUM(bo.amount) AS total
        FROM base_orders bo
        JOIN crm.customers c ON bo.customer_id = c.id
        GROUP BY bo.customer_id
    )
    SELECT ct.customer_id, ct.total
    FROM customer_totals ct
    WHERE ct.total > 100
    """
    refs = extract_tables(sql)
    assert [(r.schema, r.table) for r in refs] == [
        ("crm", "customers"),
        ("raw", "orders"),
    ]


def test_recursive_cte():
    sql = """
    WITH RECURSIVE org_tree AS (
        SELECT id, manager_id, name FROM hr.employees WHERE manager_id IS NULL
        UNION ALL
        SELECT e.id, e.manager_id, e.name
        FROM hr.employees e
        INNER JOIN org_tree ot ON e.manager_id = ot.id
    )
    SELECT * FROM org_tree
    """
    refs = extract_tables(sql)
    assert [(r.schema, r.table) for r in refs] == [("hr", "employees")]


def test_cte_shadowing_schema_qualified_physical_table():
    sql = """
    WITH orders AS (
        SELECT id, total FROM raw.orders WHERE total > 0
    )
    SELECT o.id, i.sku
    FROM orders o
    JOIN inventory_items i ON o.id = i.order_id
    """
    refs = extract_tables(sql, default_schema="public")
    assert [(r.effective_schema, r.table) for r in refs] == [
        ("public", "inventory_items"),
        ("raw", "orders"),
    ]


def test_nested_subqueries_in_from_join_where_exists_and_select():
    sql = """
    SELECT
        u.id,
        (SELECT MAX(p.paid_at) FROM billing.payments p WHERE p.user_id = u.id) AS last_paid
    FROM auth.users u
    JOIN (
        SELECT user_id, COUNT(*) AS cnt
        FROM app_sessions
        GROUP BY user_id
    ) s ON u.id = s.user_id
    WHERE u.org_id IN (
        SELECT o.id FROM accounts.orgs o WHERE o.active = TRUE
    )
    AND EXISTS (
        SELECT 1 FROM feature_flags ff WHERE ff.user_id = u.id
    )
    """
    refs = extract_tables(sql, default_schema="public")
    assert [(r.effective_schema, r.table) for r in refs] == [
        ("accounts", "orgs"),
        ("auth", "users"),
        ("billing", "payments"),
        ("public", "app_sessions"),
        ("public", "feature_flags"),
    ]


def test_lateral_subquery_and_union_all():
    sql = """
    SELECT u.id, latest.created_at
    FROM users u
    LEFT JOIN LATERAL (
        SELECT e.created_at
        FROM telemetry.events e
        WHERE e.user_id = u.id
        ORDER BY e.created_at DESC
        LIMIT 1
    ) latest ON TRUE
    UNION ALL
    SELECT a.id, a.created_at
    FROM archive.legacy_users a
    """
    refs = extract_tables(sql, default_schema="public")
    assert [(r.effective_schema, r.table) for r in refs] == [
        ("archive", "legacy_users"),
        ("public", "users"),
        ("telemetry", "events"),
    ]


def test_quoted_postgres_identifiers_preserve_case():
    sql = 'SELECT * FROM "Analytics"."UserEvents" ue JOIN Public.Sessions s ON ue.sid = s.id'
    refs = extract_tables(sql)
    assert [(r.schema, r.table) for r in refs] == [
        ("Analytics", "UserEvents"),
        ("public", "sessions"),
    ]


def test_table_valued_functions_ignored():
    sql = """
    SELECT d::date, u.item
    FROM generate_series('2026-01-01'::date, '2026-01-10'::date, '1 day'::interval) AS d
    CROSS JOIN unnest(ARRAY['a', 'b']) AS u(item)
    JOIN metrics.daily_kpis k ON k.day = d::date
    """
    refs = extract_tables(sql)
    assert [(r.schema, r.table) for r in refs] == [("metrics", "daily_kpis")]


def test_superset_jinja_templates_and_comments():
    sql = """
    {# Superset virtual dataset with Jinja filters #}
    SELECT
        user_id,
        SUM(revenue) AS rev
    FROM finance.invoices
    WHERE created_at >= {{ from_dttm or "'2026-01-01'" }}
    {% if filter_values('country') %}
        AND country IN ('US', 'CA')
    {% endif %}
    GROUP BY 1
    """
    refs = extract_tables(sql)
    assert [(r.schema, r.table) for r in refs] == [("finance", "invoices")]


def test_invalid_sql_strict_vs_non_strict():
    bad_sql = "SELECT * FROM ((("
    assert extract_tables(bad_sql, strict=False) == []
    with pytest.raises(SQLParseError):
        extract_tables(bad_sql, strict=True)


def test_empty_sql_returns_empty():
    assert extract_tables("") == []
    assert extract_tables("   \n  ") == []
