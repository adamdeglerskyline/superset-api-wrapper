"""Unit tests for dataset/dashboard lineage and Dagster helpers."""

import json
from typing import Any

from superset_api import (
    Dataset,
    SupersetClient,
    TableReference,
    build_dashboard_lineage,
    extract_dataset_tables,
    to_dagster_lineage_map,
)
from tests.test_client import FakeResponse, FakeSession


def test_extract_dataset_tables_physical_and_virtual():
    physical = Dataset(id=1, table_name="users", schema="auth")
    assert extract_dataset_tables(physical) == [
        TableReference(table="users", schema="auth")
    ]

    virtual = Dataset(
        id=2,
        table_name="revenue_summary",
        schema="analytics",
        sql="""
        WITH paid_orders AS (
            SELECT order_id, customer_id, amount FROM raw.orders WHERE paid = true
        )
        SELECT po.customer_id, c.segment, SUM(po.amount) AS rev
        FROM paid_orders po
        JOIN customers c ON po.customer_id = c.id
        GROUP BY 1, 2
        """,
    )
    # Dataset's attached schema ("analytics") takes precedence over fallback ("public"),
    # while explicit SQL schema ("raw") takes precedence over both.
    refs = extract_dataset_tables(virtual, default_schema="public")
    assert [(r.effective_schema, r.table) for r in refs] == [
        ("analytics", "customers"),
        ("raw", "orders"),
    ]

    # When dataset.schema is None, unqualified tables fall back to default_schema.
    virtual_no_schema = Dataset(
        id=3,
        table_name="no_schema_summary",
        schema=None,
        sql="SELECT * FROM customers JOIN raw.orders ON customers.id = raw.orders.customer_id",
    )
    refs_fallback = extract_dataset_tables(virtual_no_schema, default_schema="public")
    assert [(r.effective_schema, r.table) for r in refs_fallback] == [
        ("public", "customers"),
        ("raw", "orders"),
    ]


def test_build_dashboard_lineage_hydrates_datasets_and_formats_dagster_deps():
    def handler(method: str, url: str, **kwargs: Any) -> FakeResponse:
        if url.endswith("/api/v1/dashboard/7"):
            return FakeResponse(
                200,
                {
                    "result": {
                        "id": 7,
                        "dashboard_title": "Executive Revenue",
                        "slug": "exec-revenue",
                        "published": True,
                    }
                },
            )
        if url.endswith("/api/v1/dashboard/7/charts"):
            return FakeResponse(
                200,
                {
                    "result": [
                        {
                            "id": 21,
                            "slice_name": "Revenue Trend",
                            "params": json.dumps({"datasource": "2__table"}),
                        },
                        {
                            "id": 22,
                            "slice_name": "Active Users",
                            "datasource_id": 3,
                        },
                    ]
                },
            )
        if url.endswith("/api/v1/dashboard/7/datasets"):
            # Summary payload omits "sql" key, triggering hydration via get_dataset
            return FakeResponse(
                200,
                {"result": [{"id": 2, "table_name": "rev_virtual", "schema": "mart"}]},
            )
        if url.endswith("/api/v1/dataset/2"):
            return FakeResponse(
                200,
                {
                    "result": {
                        "id": 2,
                        "table_name": "rev_virtual",
                        "schema": "mart",
                        "sql": "SELECT * FROM billing.invoices i JOIN customers c ON i.cid = c.id",
                    }
                },
            )
        if url.endswith("/api/v1/dataset/3"):
            return FakeResponse(
                200,
                {
                    "result": {
                        "id": 3,
                        "table_name": "users",
                        "schema": "auth",
                        "sql": None,
                    }
                },
            )
        return FakeResponse(404, {"message": "Not found"})

    client = SupersetClient(
        "https://superset.example.com",
        access_token="tok",
        session=FakeSession(handler),
    )
    lineage = build_dashboard_lineage(client, 7, default_schema="public")

    assert lineage.dashboard.dashboard_title == "Executive Revenue"
    assert len(lineage.charts) == 2
    assert [d.id for d in lineage.datasets] == [2, 3]
    assert [t.qualified_name for t in lineage.tables] == [
        "auth.users",
        "billing.invoices",
        "mart.customers",
    ]
    assert lineage.to_dagster_deps(key_prefix="postgres") == [
        ("postgres", "auth", "users"),
        ("postgres", "billing", "invoices"),
        ("postgres", "mart", "customers"),
    ]

    lineage_map = to_dagster_lineage_map([lineage], key_prefix=["warehouse", "pg"])
    assert lineage_map == {
        "exec-revenue": [
            ("warehouse", "pg", "auth", "users"),
            ("warehouse", "pg", "billing", "invoices"),
            ("warehouse", "pg", "mart", "customers"),
        ]
    }
    as_dict = lineage.to_dict()
    assert as_dict["dashboard"]["slug"] == "exec-revenue"
    assert len(as_dict["tables"]) == 3


def test_multi_database_same_schema_and_table_stay_distinct():
    def handler(method: str, url: str, **kwargs: Any) -> FakeResponse:
        if url.endswith("/api/v1/dashboard/9"):
            return FakeResponse(
                200,
                {"result": {"id": 9, "dashboard_title": "Cross DB", "slug": "cross-db"}},
            )
        if url.endswith("/api/v1/dashboard/9/charts"):
            return FakeResponse(200, {"result": []})
        if url.endswith("/api/v1/dashboard/9/datasets"):
            return FakeResponse(
                200,
                {
                    "result": [
                        {
                            "id": 10,
                            "table_name": "users",
                            "schema": "public",
                            "database": {"id": 1, "database_name": "app_db"},
                            "sql": None,
                        },
                        {
                            "id": 11,
                            "table_name": "users",
                            "schema": "public",
                            "database": {"id": 2, "database_name": "warehouse_db"},
                            "sql": None,
                        },
                    ]
                },
            )
        return FakeResponse(404, {"message": "Not found"})

    client = SupersetClient(
        "https://superset.example.com",
        access_token="tok",
        session=FakeSession(handler),
    )
    lineage = build_dashboard_lineage(client, 9)
    assert [(t.database_name, t.qualified_name) for t in lineage.tables] == [
        ("app_db", "public.users"),
        ("warehouse_db", "public.users"),
    ]
    assert lineage.to_dagster_deps(include_database=True) == [
        ("app_db", "public", "users"),
        ("warehouse_db", "public", "users"),
    ]
