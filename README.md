# superset-api

An ergonomic, typed Python package for data teams working with **Apache Superset** and **PostgreSQL**:

- **Ad-hoc & programmatic Superset exploration**: query published/draft dashboards, inspect charts on a dashboard, and find unused datasets.
- **Postgres SQL lineage parsing** (powered by `sqlglot`): extract physical upstream tables from complex virtual datasets with CTEs (chained, nested, recursive, shadowed), nested subqueries, `LATERAL` joins, `UNION`s, aliases, optional schemas, and Superset Jinja templates.
- **Dagster lineage integration**: turn Superset dashboards and datasets into `dagster.AssetKey` dependency tuples to extend your Dagster lineage graph.
- **Environment promotion (`sys-dev` → `prod`)**: export dashboards, charts, or datasets from one Superset instance, remap database UUIDs / URIs / schemas in memory, and import cleanly into another.

## Installation

```bash
pip install .
# or editable for local development:
pip install -e ".[dev]"
```

## Quick Start

### 1. Ad-Hoc Superset Queries

```python
from superset_api import SupersetClient

with SupersetClient("https://superset.company.com", username="admin", password="secret") as client:
    # Or initialize from SUPERSET_URL / SUPERSET_USERNAME / SUPERSET_PASSWORD:
    # client = SupersetClient.from_env()

    published = client.get_published_dashboards()
    for dash in published:
        print(dash.id, dash.dashboard_title)

    # Charts on a dashboard (by ID or slug)
    charts = client.get_dashboard_charts("executive-overview")
    print([c.slice_name for c in charts])

    # Datasets not referenced by any chart
    unused = client.get_unused_datasets()
    print([(d.id, d.qualified_name) for d in unused])
```

### 2. Postgres SQL Table Extraction

```python
from superset_api import extract_tables

sql = """
WITH regional_sales AS (
    SELECT region, SUM(amount) AS total
    FROM orders o
    GROUP BY region
),
active_customers AS (
    SELECT customer_id, region
    FROM crm.customers
    WHERE is_active = true
)
SELECT rs.region, ac.customer_id
FROM regional_sales rs
JOIN active_customers ac ON rs.region = ac.region
WHERE ac.customer_id IN (SELECT id FROM analytics.vip_accounts)
"""

tables = extract_tables(sql, default_schema="public")
for ref in tables:
    print(ref.qualified_name, "-> schema:", ref.schema, "effective:", ref.effective_schema)
# analytics.vip_accounts
# crm.customers
# public.orders
```

### 3. Extending a Dagster + dbt Lineage Tree

To avoid calling the live Superset API every time the Dagster code server starts, use a **warehouse snapshot + `AssetSpec` loader** pattern:

1. **Sync asset**: Fetches Superset datasets, charts, dashboards, and parsed Postgres table references and writes them to a metadata table in your warehouse.
2. **Code-location loader**: Reads that warehouse table at `Definitions` load time and emits layered `AssetSpec`s (`dbt model → superset dataset → superset chart → superset dashboard`). Using integer IDs in the `AssetKey` prevents collisions when charts or datasets share names.

```python
import json
from dagster import AssetKey, AssetSpec, Definitions, asset
from superset_api import SupersetClient, extract_dataset_tables

# 1. Scheduled / manual asset that snapshots Superset metadata into your warehouse
@asset(group_name="superset_meta")
def superset_metadata_snapshot(warehouse):
    with SupersetClient.from_env() as client:
        dashboards = client.get_published_dashboards()
        charts = client.list_charts()
        # Hydrate full dataset records so virtual SQL queries are included
        datasets = [client.get_dataset(ds.id) for ds in client.list_datasets()]
        dashboard_chart_ids = {
            d.id: [c.id for c in client.get_dashboard_charts(d.id)]
            for d in dashboards
        }

    payload = {
        "datasets": [
            {
                "id": ds.id,
                "name": ds.qualified_name,
                "database": ds.database_name,
                # Match your DagsterDbtTranslator AssetKey shape, e.g. [schema, table]
                "upstream_keys": [
                    list(ref.dagster_asset_key_path())
                    for ref in extract_dataset_tables(ds, default_schema="public")
                ],
            }
            for ds in datasets
        ],
        "charts": [
            {
                "id": c.id,
                "name": c.slice_name,
                "viz_type": c.viz_type,
                "dataset_id": c.datasource_id,
            }
            for c in charts
        ],
        "dashboards": [
            {
                "id": d.id,
                "title": d.dashboard_title,
                "slug": d.slug,
                "chart_ids": dashboard_chart_ids[d.id],
            }
            for d in dashboards
        ],
    }

    # Persist snapshot to your warehouse (e.g. meta.superset_snapshot)
    warehouse.write_json("meta.superset_snapshot", json.dumps(payload))


# 2. Lightweight loader called at Dagster Definitions load time (no Superset API call)
def load_superset_asset_specs(warehouse) -> list[AssetSpec]:
    raw = warehouse.read_json_or_none("meta.superset_snapshot")
    if not raw:
        return []  # Safe on first bootstrap before the sync asset has run

    snapshot = json.loads(raw)
    specs: list[AssetSpec] = []

    for ds in snapshot["datasets"]:
        specs.append(
            AssetSpec(
                key=AssetKey(["superset", "dataset", str(ds["id"])]),
                deps=[AssetKey(path) for path in ds["upstream_keys"]],
                group_name="superset",
                metadata={"dataset_name": ds["name"], "database": ds["database"]},
            )
        )

    for chart in snapshot["charts"]:
        deps = (
            [AssetKey(["superset", "dataset", str(chart["dataset_id"])])]
            if chart["dataset_id"] is not None
            else []
        )
        specs.append(
            AssetSpec(
                key=AssetKey(["superset", "chart", str(chart["id"])]),
                deps=deps,
                group_name="superset",
                metadata={"chart_name": chart["name"], "viz_type": chart["viz_type"]},
            )
        )

    for dash in snapshot["dashboards"]:
        specs.append(
            AssetSpec(
                key=AssetKey(["superset", "dashboard", str(dash["id"])]),
                deps=[
                    AssetKey(["superset", "chart", str(cid)])
                    for cid in dash["chart_ids"]
                ],
                group_name="superset",
                metadata={"title": dash["title"], "slug": dash["slug"]},
            )
        )

    return specs


# defs = Definitions(
#     assets=[superset_metadata_snapshot, *dbt_assets, *load_superset_asset_specs(warehouse)]
# )
```

> **Tip**: Make sure `ref.dagster_asset_key_path(key_prefix=...)` matches the exact `AssetKey` format produced by your `DagsterDbtTranslator` (for example `["analytics", "orders"]` vs `["postgres", "analytics", "orders"]`). After `superset_metadata_snapshot` finishes, trigger a Dagster code-location reload (`reloadRepositoryLocation` GraphQL mutation) or wait for the next deploy to surface newly added Superset assets.

### 4. Promoting Assets (`sys-dev` → `prod`)

```python
from superset_api import DatabaseMapping, SupersetClient, promote_dashboards

dev = SupersetClient("https://superset-sys-dev.company.com", username="ci", password="...")
prod = SupersetClient("https://superset-prod.company.com", username="ci", password="...")

result = promote_dashboards(
    source_client=dev,
    target_client=prod,
    dashboard_ids=[12, 18],
    db_mappings=[
        DatabaseMapping(
            source_name="analytics_dev",
            target_name="analytics_prod",
            target_sqlalchemy_uri="postgresql://prod_user@prod-db:5432/analytics",
            target_password="prod_db_password",
            schema_map={"dev_mart": "prod_mart"},
        )
    ],
    dry_run=False,  # Set True to inspect remapping without importing
)

print("Files in bundle:", result.files_in_bundle)
print("Remapped DB UUIDs:", result.remapped_databases)
```
