"""Apache Superset REST API client."""

from __future__ import annotations

import base64
import json
import os
import time
from typing import Any, Sequence

import requests

from .exceptions import (
    SupersetAPIError,
    SupersetAuthError,
    SupersetNotFoundError,
)
from .lineage import (
    build_dashboard_lineage,
    extract_dataset_tables,
)
from .models import (
    AssetLineage,
    Chart,
    Dashboard,
    Database,
    Dataset,
    TableReference,
)


def _decode_jwt_exp(token: str) -> float | None:
    """Decode the ``exp`` (Unix timestamp) claim from a JWT without verifying signature."""
    parts = token.split(".")
    if len(parts) != 3:
        return None
    payload_b64 = parts[1]
    padding = "=" * (-len(payload_b64) % 4)
    try:
        raw = base64.urlsafe_b64decode(payload_b64 + padding)
        payload = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    exp = payload.get("exp") if isinstance(payload, dict) else None
    if isinstance(exp, (int, float)):
        return float(exp)
    return None


class SupersetClient:
    """Ergonomic, typed wrapper around the Apache Superset ``/api/v1`` REST API."""

    def __init__(
        self,
        base_url: str,
        username: str | None = None,
        password: str | None = None,
        *,
        provider: str = "db",
        access_token: str | None = None,
        refresh_token: str | None = None,
        timeout: float = 30.0,
        verify_ssl: bool = True,
        token_refresh_leeway: float = 30.0,
        session: requests.Session | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self.provider = provider
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.timeout = timeout
        self.verify_ssl = verify_ssl
        self.token_refresh_leeway = token_refresh_leeway
        self._owns_session = session is None
        self._session = session or requests.Session()
        self._csrf_token: str | None = None

    @classmethod
    def from_env(cls, prefix: str = "SUPERSET_") -> SupersetClient:
        """Instantiate a client from environment variables.

        Reads ``{prefix}URL``, ``{prefix}USERNAME``, ``{prefix}PASSWORD``,
        ``{prefix}PROVIDER`` (default ``"db"``), ``{prefix}ACCESS_TOKEN``, and
        ``{prefix}VERIFY_SSL`` (default ``"true"``).
        """
        url = os.environ.get(f"{prefix}URL")
        if not url:
            raise SupersetAuthError(
                f"Environment variable {prefix}URL is required to initialize SupersetClient."
            )
        verify_raw = os.environ.get(f"{prefix}VERIFY_SSL", "true").strip().lower()
        verify_ssl = verify_raw not in {"0", "false", "no", "off"}

        return cls(
            base_url=url,
            username=os.environ.get(f"{prefix}USERNAME"),
            password=os.environ.get(f"{prefix}PASSWORD"),
            provider=os.environ.get(f"{prefix}PROVIDER", "db"),
            access_token=os.environ.get(f"{prefix}ACCESS_TOKEN"),
            verify_ssl=verify_ssl,
        )

    def __enter__(self) -> SupersetClient:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def close(self) -> None:
        """Close the underlying HTTP session if created by this client."""
        if self._owns_session:
            self._session.close()

    def _url(self, path: str) -> str:
        if not path.startswith("/"):
            path = f"/{path}"
        return f"{self.base_url}{path}"

    @staticmethod
    def _parse_error_message(response: requests.Response) -> tuple[str, Any]:
        try:
            body = response.json()
        except ValueError:
            body = response.text

        if isinstance(body, dict):
            msg = body.get("message") or body.get("msg") or body.get("error")
            if isinstance(msg, (dict, list)):
                return json.dumps(msg), body
            if msg:
                return str(msg), body
            return json.dumps(body), body
        return str(body or response.reason), body

    def login(self) -> str:
        """Authenticate via ``POST /api/v1/security/login`` and store JWT tokens."""
        if not self.username or self.password is None:
            raise SupersetAuthError(
                "Username and password are required to log in to Superset."
            )

        payload = {
            "username": self.username,
            "password": self.password,
            "provider": self.provider,
            "refresh": True,
        }
        response = self._session.request(
            "POST",
            self._url("/api/v1/security/login"),
            json=payload,
            timeout=self.timeout,
            verify=self.verify_ssl,
        )
        if response.status_code >= 400:
            msg, _ = self._parse_error_message(response)
            raise SupersetAuthError(
                f"Login failed ({response.status_code}): {msg}"
            )

        data = response.json()
        access_token = data.get("access_token")
        if not access_token:
            raise SupersetAuthError("Superset login response did not include access_token.")

        self.access_token = access_token
        if data.get("refresh_token"):
            self.refresh_token = data["refresh_token"]
        self._csrf_token = None
        return access_token

    def refresh(self) -> str:
        """Refresh the JWT access token via ``POST /api/v1/security/refresh``."""
        if not self.refresh_token:
            if self.username and self.password is not None:
                return self.login()
            raise SupersetAuthError("No refresh_token or credentials available to refresh auth.")

        response = self._session.request(
            "POST",
            self._url("/api/v1/security/refresh"),
            headers={"Authorization": f"Bearer {self.refresh_token}"},
            timeout=self.timeout,
            verify=self.verify_ssl,
        )
        if response.status_code >= 400:
            if self.username and self.password is not None:
                return self.login()
            msg, _ = self._parse_error_message(response)
            raise SupersetAuthError(
                f"Token refresh failed ({response.status_code}): {msg}"
            )

        data = response.json()
        access_token = data.get("access_token")
        if not access_token:
            raise SupersetAuthError("Refresh response did not include access_token.")

        self.access_token = access_token
        self._csrf_token = None
        return access_token

    def get_csrf_token(self, force_refresh: bool = False) -> str:
        """Fetch and cache the CSRF token via ``GET /api/v1/security/csrf_token/``."""
        if self._csrf_token and not force_refresh:
            return self._csrf_token

        data = self._request_json("GET", "/api/v1/security/csrf_token/")
        token = data.get("result")
        if not token:
            raise SupersetAuthError("CSRF endpoint did not return a result token.")
        self._csrf_token = str(token)
        return self._csrf_token

    def _is_token_expiring(self) -> bool:
        """Return True if the current JWT access token is expired or within leeway."""
        if not self.access_token:
            return False
        exp = _decode_jwt_exp(self.access_token)
        if exp is None:
            return False
        return time.time() >= (exp - self.token_refresh_leeway)

    def _can_refresh_auth(self) -> bool:
        return bool(self.refresh_token) or (
            bool(self.username) and self.password is not None
        )

    def _ensure_authenticated(self) -> None:
        if not self.access_token:
            if self.username and self.password is not None:
                self.login()
            return
        if self._is_token_expiring() and self._can_refresh_auth():
            self.refresh()

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        retry_auth: bool = True,
    ) -> requests.Response:
        self._ensure_authenticated()

        req_headers: dict[str, str] = {}
        if self.access_token:
            req_headers["Authorization"] = f"Bearer {self.access_token}"

        is_mutating = method.upper() in {"POST", "PUT", "DELETE", "PATCH"}
        if is_mutating and path != "/api/v1/security/csrf_token/":
            csrf_token = self.get_csrf_token()
            req_headers["X-CSRFToken"] = csrf_token
            req_headers["Referer"] = self.base_url

        if headers:
            req_headers.update(headers)

        response = self._session.request(
            method.upper(),
            self._url(path),
            params=params,
            json=json_body,
            data=data,
            files=files,
            headers=req_headers,
            timeout=self.timeout,
            verify=self.verify_ssl,
        )

        if response.status_code == 401 and retry_auth:
            self.refresh()
            return self._request(
                method,
                path,
                params=params,
                json_body=json_body,
                data=data,
                files=files,
                headers=headers,
                retry_auth=False,
            )

        if response.status_code == 404:
            msg, body = self._parse_error_message(response)
            raise SupersetNotFoundError(404, msg, response_body=body)

        if response.status_code >= 400:
            msg, body = self._parse_error_message(response)
            raise SupersetAPIError(response.status_code, msg, response_body=body)

        return response

    def _request_json(
        self,
        method: str,
        path: str,
        **kwargs: Any,
    ) -> dict[str, Any]:
        response = self._request(method, path, **kwargs)
        if not response.content:
            return {}
        return dict(response.json())

    def _paginate(
        self,
        endpoint: str,
        *,
        page_size: int = 100,
        filters: list[dict[str, Any]] | None = None,
        columns: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Iterate through all pages of a Superset list endpoint."""
        results: list[dict[str, Any]] = []
        page = 0

        while True:
            query: dict[str, Any] = {"page": page, "page_size": page_size}
            if filters:
                query["filters"] = filters
            if columns:
                query["columns"] = columns

            payload = self._request_json(
                "GET",
                endpoint,
                params={"q": json.dumps(query)},
            )
            rows = payload.get("result") or []
            if not rows:
                break

            results.extend(rows)

            total_count = payload.get("count")
            if len(rows) < page_size:
                break
            if isinstance(total_count, int) and len(results) >= total_count:
                break
            page += 1

        return results

    # ------------------------------------------------------------------
    # Dashboards
    # ------------------------------------------------------------------

    def list_dashboards(
        self,
        *,
        published: bool | None = None,
        search: str | None = None,
    ) -> list[Dashboard]:
        """List dashboards, optionally filtered by published state or title search."""
        filters: list[dict[str, Any]] = []
        if published is not None:
            filters.append({"col": "published", "opr": "eq", "value": published})
        if search:
            filters.append({"col": "dashboard_title", "opr": "ct", "value": search})

        rows = self._paginate("/api/v1/dashboard/", filters=filters or None)
        dashboards = [Dashboard.from_api(row) for row in rows]

        if published is not None:
            dashboards = [d for d in dashboards if d.published is published]
        if search:
            needle = search.lower()
            dashboards = [
                d for d in dashboards if needle in d.dashboard_title.lower()
            ]
        return dashboards

    def get_published_dashboards(self) -> list[Dashboard]:
        """Return all published dashboards."""
        return self.list_dashboards(published=True)

    def get_unpublished_dashboards(self) -> list[Dashboard]:
        """Return all draft / unpublished dashboards."""
        return self.list_dashboards(published=False)

    def get_dashboard(self, id_or_slug: int | str) -> Dashboard:
        """Fetch detailed metadata for a dashboard by integer ID or slug."""
        data = self._request_json("GET", f"/api/v1/dashboard/{id_or_slug}")
        return Dashboard.from_api(data.get("result", data))

    def get_dashboard_charts(self, id_or_slug: int | str) -> list[Chart]:
        """Return all charts placed on the specified dashboard."""
        data = self._request_json("GET", f"/api/v1/dashboard/{id_or_slug}/charts")
        rows = data.get("result") or []
        return [Chart.from_api(row) for row in rows]

    def get_dashboard_datasets(self, id_or_slug: int | str) -> list[Dataset]:
        """Return all datasets backing the specified dashboard's charts."""
        data = self._request_json("GET", f"/api/v1/dashboard/{id_or_slug}/datasets")
        rows = data.get("result") or []
        return [Dataset.from_api(row) for row in rows]

    # ------------------------------------------------------------------
    # Charts
    # ------------------------------------------------------------------

    def list_charts(
        self,
        *,
        dashboard_id: int | None = None,
        dataset_id: int | None = None,
    ) -> list[Chart]:
        """List charts, optionally filtered by dashboard ID or dataset ID."""
        if dashboard_id is not None:
            charts = self.get_dashboard_charts(dashboard_id)
            if dataset_id is not None:
                charts = [c for c in charts if c.datasource_id == dataset_id]
            return charts

        filters: list[dict[str, Any]] = []
        if dataset_id is not None:
            filters.append({"col": "datasource_id", "opr": "eq", "value": dataset_id})

        rows = self._paginate("/api/v1/chart/", filters=filters or None)
        charts = [Chart.from_api(row) for row in rows]
        if dataset_id is not None:
            charts = [c for c in charts if c.datasource_id == dataset_id]
        return charts

    def get_chart(self, chart_id: int) -> Chart:
        """Fetch detailed metadata for a single chart."""
        data = self._request_json("GET", f"/api/v1/chart/{chart_id}")
        return Chart.from_api(data.get("result", data))

    def get_charts_for_dataset(self, dataset_id: int) -> list[Chart]:
        """Return all charts powered by a given dataset ID."""
        return self.list_charts(dataset_id=dataset_id)

    # ------------------------------------------------------------------
    # Datasets
    # ------------------------------------------------------------------

    def list_datasets(
        self,
        *,
        database_id: int | None = None,
        schema: str | None = None,
        virtual_only: bool = False,
        physical_only: bool = False,
    ) -> list[Dataset]:
        """List datasets with optional database, schema, or kind filters."""
        if virtual_only and physical_only:
            raise ValueError("virtual_only and physical_only cannot both be True.")

        filters: list[dict[str, Any]] = []
        if schema is not None:
            filters.append({"col": "schema", "opr": "eq", "value": schema})

        rows = self._paginate("/api/v1/dataset/", filters=filters or None)
        datasets = [Dataset.from_api(row) for row in rows]

        if database_id is not None:
            datasets = [d for d in datasets if d.database_id == database_id]
        if schema is not None:
            datasets = [d for d in datasets if d.schema == schema]
        if virtual_only:
            datasets = [d for d in datasets if d.is_virtual]
        if physical_only:
            datasets = [d for d in datasets if not d.is_virtual]
        return datasets

    def get_dataset(self, dataset_id: int) -> Dataset:
        """Fetch detailed metadata (including virtual SQL) for a dataset."""
        data = self._request_json("GET", f"/api/v1/dataset/{dataset_id}")
        return Dataset.from_api(data.get("result", data))

    def get_dataset_related_objects(self, dataset_id: int) -> dict[str, Any]:
        """Fetch charts and dashboards that depend on a dataset."""
        return self._request_json(
            "GET", f"/api/v1/dataset/{dataset_id}/related_objects"
        )

    def get_unused_datasets(self) -> list[Dataset]:
        """Return datasets that are not referenced by any chart."""
        datasets = self.list_datasets()
        charts = self.list_charts()
        used_dataset_ids = {
            chart.datasource_id
            for chart in charts
            if chart.datasource_id is not None
        }
        return [ds for ds in datasets if ds.id not in used_dataset_ids]

    # ------------------------------------------------------------------
    # Databases
    # ------------------------------------------------------------------

    def list_databases(self) -> list[Database]:
        """List all configured database connections."""
        rows = self._paginate("/api/v1/database/")
        return [Database.from_api(row) for row in rows]

    def get_database(self, database_id: int) -> Database:
        """Fetch details for a single database connection."""
        data = self._request_json("GET", f"/api/v1/database/{database_id}")
        return Database.from_api(data.get("result", data))

    # ------------------------------------------------------------------
    # Export / Import
    # ------------------------------------------------------------------

    def _export_bundle(self, endpoint: str, ids: Sequence[int]) -> bytes:
        id_list = [int(item_id) for item_id in ids]
        if not id_list:
            raise ValueError("At least one asset ID must be provided for export.")
        response = self._request(
            "GET",
            endpoint,
            params={"q": json.dumps(id_list)},
        )
        return response.content

    def _import_bundle(
        self,
        endpoint: str,
        bundle: bytes,
        *,
        overwrite: bool = True,
        passwords: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        form_data: dict[str, Any] = {
            "overwrite": "true" if overwrite else "false",
        }
        if passwords:
            form_data["passwords"] = json.dumps(passwords)

        files = {
            "formData": ("superset_export.zip", bundle, "application/zip"),
        }
        return self._request_json("POST", endpoint, data=form_data, files=files)

    def export_dashboards(self, ids: Sequence[int]) -> bytes:
        """Export one or more dashboards (and dependencies) as a ZIP archive."""
        return self._export_bundle("/api/v1/dashboard/export/", ids)

    def export_charts(self, ids: Sequence[int]) -> bytes:
        """Export one or more charts (and dependencies) as a ZIP archive."""
        return self._export_bundle("/api/v1/chart/export/", ids)

    def export_datasets(self, ids: Sequence[int]) -> bytes:
        """Export one or more datasets (and dependencies) as a ZIP archive."""
        return self._export_bundle("/api/v1/dataset/export/", ids)

    def export_all_assets(self) -> bytes:
        """Export all Superset assets as a ZIP archive."""
        response = self._request("GET", "/api/v1/assets/export/")
        return response.content

    def import_dashboards(
        self,
        bundle: bytes,
        *,
        overwrite: bool = True,
        passwords: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Import a dashboard export ZIP archive."""
        return self._import_bundle(
            "/api/v1/dashboard/import/",
            bundle,
            overwrite=overwrite,
            passwords=passwords,
        )

    def import_charts(
        self,
        bundle: bytes,
        *,
        overwrite: bool = True,
        passwords: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Import a chart export ZIP archive."""
        return self._import_bundle(
            "/api/v1/chart/import/",
            bundle,
            overwrite=overwrite,
            passwords=passwords,
        )

    def import_datasets(
        self,
        bundle: bytes,
        *,
        overwrite: bool = True,
        passwords: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Import a dataset export ZIP archive."""
        return self._import_bundle(
            "/api/v1/dataset/import/",
            bundle,
            overwrite=overwrite,
            passwords=passwords,
        )

    def import_assets(
        self,
        bundle: bytes,
        *,
        overwrite: bool = True,
        passwords: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Import a full Superset assets ZIP archive."""
        return self._import_bundle(
            "/api/v1/assets/import/",
            bundle,
            overwrite=overwrite,
            passwords=passwords,
        )

    # ------------------------------------------------------------------
    # Lineage convenience helpers
    # ------------------------------------------------------------------

    def get_dataset_tables(
        self,
        dataset_or_id: Dataset | int,
        *,
        default_schema: str | None = None,
    ) -> list[TableReference]:
        """Extract upstream Postgres tables for a physical or virtual dataset."""
        if isinstance(dataset_or_id, Dataset):
            dataset = dataset_or_id
            if dataset.kind == "virtual" and not dataset.sql:
                dataset = self.get_dataset(dataset.id)
        else:
            dataset = self.get_dataset(int(dataset_or_id))
        return extract_dataset_tables(dataset, default_schema=default_schema)

    def get_chart_tables(
        self,
        chart_or_id: Chart | int,
        *,
        default_schema: str | None = None,
    ) -> list[TableReference]:
        """Extract upstream Postgres tables powering a chart."""
        chart = (
            chart_or_id
            if isinstance(chart_or_id, Chart)
            else self.get_chart(int(chart_or_id))
        )
        if chart.datasource_id is None:
            return []
        return self.get_dataset_tables(
            chart.datasource_id,
            default_schema=default_schema,
        )

    def get_dashboard_lineage(
        self,
        id_or_slug: int | str,
        *,
        default_schema: str | None = None,
    ) -> AssetLineage:
        """Build the full Dashboard -> Charts -> Datasets -> Postgres Tables lineage."""
        return build_dashboard_lineage(
            self,
            id_or_slug,
            default_schema=default_schema,
        )
