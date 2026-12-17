"""Lineage extraction and Dagster asset dependency helpers."""

from __future__ import annotations

from typing import TYPE_CHECKING, Iterable

from .models import AssetLineage, Chart, Dataset, TableReference
from .sql_parser import extract_tables

if TYPE_CHECKING:
    from .client import SupersetClient


def extract_dataset_tables(
    dataset: Dataset,
    *,
    default_schema: str | None = None,
    strict: bool = False,
) -> list[TableReference]:
    """Extract upstream Postgres ``TableReference`` objects for a Superset dataset.

    Schema precedence for unqualified table references:
    1. Explicit schema written in the SQL query.
    2. Dataset's attached schema (``dataset.schema``).
    3. Caller-provided ``default_schema`` fallback.

    For virtual SQL datasets, parses ``dataset.sql`` with ``sqlglot`` (Postgres dialect).
    For physical table/view datasets, returns the single referenced table.
    """
    if dataset.sql and dataset.sql.strip():
        return extract_tables(
            dataset.sql,
            default_schema=dataset.schema or default_schema,
            strict=strict,
            database_name=dataset.database_name,
        )

    table_name = dataset.table_name.strip() if dataset.table_name else ""
    if not table_name:
        return []

    return [
        TableReference(
            table=table_name,
            schema=dataset.schema,
            default_schema=default_schema,
            database_name=dataset.database_name,
        )
    ]


def build_dashboard_lineage(
    client: SupersetClient,
    id_or_slug: int | str,
    *,
    default_schema: str | None = None,
) -> AssetLineage:
    """Build full Dashboard -> Charts -> Datasets -> Postgres Tables lineage."""
    dashboard = client.get_dashboard(id_or_slug)
    charts: list[Chart] = client.get_dashboard_charts(id_or_slug)
    raw_datasets: list[Dataset] = client.get_dashboard_datasets(id_or_slug)

    datasets_by_id: dict[int, Dataset] = {}
    for ds in raw_datasets:
        # Hydrate full dataset if summary payload omitted SQL / kind info
        if ds.sql is None and "sql" not in ds.raw:
            ds = client.get_dataset(ds.id)
        datasets_by_id[ds.id] = ds

    for chart in charts:
        if chart.datasource_id is not None and chart.datasource_id not in datasets_by_id:
            datasets_by_id[chart.datasource_id] = client.get_dataset(chart.datasource_id)

    datasets = sorted(datasets_by_id.values(), key=lambda d: d.id)
    dataset_tables: dict[int, list[TableReference]] = {}
    all_tables_set: set[TableReference] = set()

    for ds in datasets:
        refs = extract_dataset_tables(ds, default_schema=default_schema)
        dataset_tables[ds.id] = refs
        all_tables_set.update(refs)

    sorted_tables = sorted(
        all_tables_set,
        key=lambda r: (
            r.database_name or "",
            r.catalog or "",
            r.effective_schema or "",
            r.table,
        ),
    )

    return AssetLineage(
        dashboard=dashboard,
        charts=charts,
        datasets=datasets,
        tables=sorted_tables,
        dataset_tables=dataset_tables,
    )


def build_workspace_lineage(
    client: SupersetClient,
    *,
    published_only: bool = False,
    default_schema: str | None = None,
) -> list[AssetLineage]:
    """Build ``AssetLineage`` for all (or only published) dashboards in Superset."""
    dashboards = (
        client.get_published_dashboards()
        if published_only
        else client.list_dashboards()
    )
    return [
        build_dashboard_lineage(client, dash.id, default_schema=default_schema)
        for dash in dashboards
    ]


def to_dagster_lineage_map(
    lineages: Iterable[AssetLineage],
    *,
    key_prefix: str | tuple[str, ...] | list[str] | None = None,
    include_database: bool = False,
) -> dict[str, list[tuple[str, ...]]]:
    """Map dashboard identifiers to deduplicated Dagster upstream AssetKey tuples."""
    mapping: dict[str, list[tuple[str, ...]]] = {}
    for lineage in lineages:
        dash = lineage.dashboard
        key = dash.slug or f"dashboard_{dash.id}"
        mapping[key] = lineage.to_dagster_deps(
            key_prefix=key_prefix,
            include_database=include_database,
        )
    return mapping
