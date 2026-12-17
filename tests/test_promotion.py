"""Unit tests for cross-environment asset promotion (sys-dev -> prod)."""

import io
import json
from typing import Any
import zipfile

import yaml

from superset_api import (
    DatabaseMapping,
    SupersetClient,
    inspect_bundle,
    promote_charts,
    promote_dashboards,
    promote_datasets,
    rewrite_bundle,
)
from tests.test_client import FakeResponse, FakeSession


def _make_export_zip(*, wrapped_root: str = "") -> bytes:
    prefix = f"{wrapped_root}/" if wrapped_root else ""
    db_uuid = "11111111-1111-1111-1111-111111111111"
    ds_uuid = "22222222-2222-2222-2222-222222222222"
    chart_uuid = "33333333-3333-3333-3333-333333333333"
    dash_uuid = "44444444-4444-4444-4444-444444444444"

    files = {
        f"{prefix}metadata.yaml": yaml.safe_dump({"version": "1.0.0", "type": "assets"}),
        f"{prefix}databases/analytics_dev.yaml": yaml.safe_dump(
            {
                "database_name": "analytics_dev",
                "sqlalchemy_uri": "postgresql://dev@dev-db:5432/analytics",
                "uuid": db_uuid,
                "version": "1.0.0",
            },
            sort_keys=False,
        ),
        f"{prefix}datasets/orders_mart.yaml": yaml.safe_dump(
            {
                "table_name": "orders_mart",
                "schema": "dev_mart",
                "database_uuid": db_uuid,
                "uuid": ds_uuid,
                "version": "1.0.0",
            },
            sort_keys=False,
        ),
        f"{prefix}charts/orders_by_day.yaml": yaml.safe_dump(
            {
                "slice_name": "Orders by Day",
                "viz_type": "line",
                "dataset_uuid": ds_uuid,
                "uuid": chart_uuid,
                "version": "1.0.0",
            },
            sort_keys=False,
        ),
        f"{prefix}dashboards/executive_orders.yaml": yaml.safe_dump(
            {
                "dashboard_title": "Executive Orders",
                "uuid": dash_uuid,
                "version": "1.0.0",
            },
            sort_keys=False,
        ),
    }

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


def test_inspect_and_rewrite_bundle_with_explicit_mapping_and_wrapped_root():
    raw_zip = _make_export_zip(wrapped_root="dashboard_export_20261216T210000")
    inspected = inspect_bundle(raw_zip)
    assert len(inspected["databases"]) == 1
    assert len(inspected["datasets"]) == 1
    assert inspected["dashboards"][0]["dashboard_title"] == "Executive Orders"

    prod_db_uuid = "99999999-9999-9999-9999-999999999999"

    def prod_handler(method: str, url: str, **kwargs: Any) -> FakeResponse:
        if url.endswith("/api/v1/database/"):
            return FakeResponse(
                200,
                {
                    "count": 1,
                    "result": [
                        {
                            "id": 50,
                            "database_name": "analytics_prod",
                            "uuid": prod_db_uuid,
                        }
                    ],
                },
            )
        return FakeResponse(404, {"message": "Not found"})

    prod_client = SupersetClient(
        "https://superset-prod.internal",
        access_token="prod-tok",
        session=FakeSession(prod_handler),
    )

    rewritten_zip, remapped_dbs, password_map = rewrite_bundle(
        raw_zip,
        db_mappings=[
            DatabaseMapping(
                source_name="analytics_dev",
                target_name="analytics_prod",
                target_sqlalchemy_uri="postgresql://prod@prod-db:5432/analytics",
                target_password="prod_secret_password",
                schema_map={"dev_mart": "prod_mart"},
            )
        ],
        target_client=prod_client,
    )

    assert remapped_dbs == {"11111111-1111-1111-1111-111111111111": prod_db_uuid}
    assert password_map == {"databases/analytics_dev.yaml": "prod_secret_password"}

    rewritten_info = inspect_bundle(rewritten_zip)
    db_entry = rewritten_info["databases"][0]
    ds_entry = rewritten_info["datasets"][0]
    assert db_entry["uuid"] == prod_db_uuid
    assert db_entry["database_name"] == "analytics_prod"
    assert db_entry["sqlalchemy_uri"] == "postgresql://prod@prod-db:5432/analytics"
    assert ds_entry["database_uuid"] == prod_db_uuid
    assert ds_entry["schema"] == "prod_mart"


def test_promote_dashboards_dry_run_and_live_import():
    raw_zip = _make_export_zip()
    prod_db_uuid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    import_calls: list[dict[str, Any]] = []

    def dev_handler(method: str, url: str, **kwargs: Any) -> FakeResponse:
        if url.endswith("/api/v1/dashboard/export/"):
            return FakeResponse(200, content=raw_zip)
        if url.endswith("/api/v1/chart/export/"):
            return FakeResponse(200, content=raw_zip)
        if url.endswith("/api/v1/dataset/export/"):
            return FakeResponse(200, content=raw_zip)
        return FakeResponse(404, {"message": "Not found"})

    def prod_handler(method: str, url: str, **kwargs: Any) -> FakeResponse:
        if url.endswith("/api/v1/database/"):
            return FakeResponse(
                200,
                {
                    "count": 1,
                    "result": [
                        {
                            "id": 9,
                            "database_name": "analytics_dev",
                            "uuid": prod_db_uuid,
                        }
                    ],
                },
            )
        if url.endswith("/api/v1/security/csrf_token/"):
            return FakeResponse(200, {"result": "csrf-prod"})
        if url.endswith(
            ("/api/v1/dashboard/import/", "/api/v1/chart/import/", "/api/v1/dataset/import/")
        ):
            import_calls.append({"url": url, **kwargs})
            return FakeResponse(200, {"message": "OK"})
        return FakeResponse(404, {"message": "Not found"})

    dev_client = SupersetClient(
        "https://superset-sys-dev.internal",
        access_token="dev-tok",
        session=FakeSession(dev_handler),
    )
    prod_client = SupersetClient(
        "https://superset-prod.internal",
        access_token="prod-tok",
        session=FakeSession(prod_handler),
    )

    # Dry run does not call import
    dry_result = promote_dashboards(
        dev_client,
        prod_client,
        [12],
        schema_map={"dev_mart": "prod_mart"},
        dry_run=True,
    )
    assert dry_result.dry_run is True
    assert dry_result.response is None
    assert dry_result.remapped_databases == {
        "11111111-1111-1111-1111-111111111111": prod_db_uuid
    }
    assert len(import_calls) == 0

    # Live promotion for dashboards, charts, and datasets
    dash_res = promote_dashboards(dev_client, prod_client, [12], overwrite=True)
    chart_res = promote_charts(dev_client, prod_client, [33], overwrite=False)
    ds_res = promote_datasets(
        dev_client,
        prod_client,
        [44],
        passwords={"databases/analytics_dev.yaml": "override-pw"},
    )

    assert dash_res.response == {"message": "OK"}
    assert chart_res.asset_type == "chart"
    assert ds_res.asset_type == "dataset"
    assert len(import_calls) == 3
    assert import_calls[0]["url"].endswith("/api/v1/dashboard/import/")
    assert import_calls[1]["data"]["overwrite"] == "false"
    assert json.loads(import_calls[2]["data"]["passwords"]) == {
        "databases/analytics_dev.yaml": "override-pw"
    }
