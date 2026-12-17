"""Typed data models for Superset assets, SQL table lineage, and promotion."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from typing import Any


def _extract_owners(raw_owners: Any) -> tuple[str, ...]:
    """Normalize Superset owner payloads (dicts, strings, or ints) to strings."""
    if not raw_owners:
        return ()
    owners: list[str] = []
    for owner in raw_owners:
        if isinstance(owner, dict):
            name = (
                owner.get("username")
                or f"{owner.get('first_name', '')} {owner.get('last_name', '')}".strip()
                or str(owner.get("id", ""))
            )
            if name:
                owners.append(name)
        elif owner is not None:
            owners.append(str(owner))
    return tuple(owners)


def _extract_id_list(items: Any) -> tuple[int, ...]:
    """Extract integer IDs from either a list of dicts or a list of ints."""
    if not items:
        return ()
    ids: list[int] = []
    for item in items:
        if isinstance(item, dict) and item.get("id") is not None:
            ids.append(int(item["id"]))
        elif isinstance(item, int):
            ids.append(item)
    return tuple(ids)


@dataclass
class Database:
    """Represents a Superset database connection."""

    id: int
    database_name: str
    backend: str | None = None
    uuid: str | None = None
    sqlalchemy_uri: str | None = None
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> Database:
        """Construct a Database from a Superset REST API payload."""
        return cls(
            id=int(data["id"]),
            database_name=str(data.get("database_name") or ""),
            backend=data.get("backend"),
            uuid=data.get("uuid"),
            sqlalchemy_uri=data.get("sqlalchemy_uri"),
            raw=dict(data),
        )


@dataclass
class Dataset:
    """Represents a Superset dataset (physical table/view or virtual SQL)."""

    id: int
    table_name: str
    schema: str | None = None
    database_id: int | None = None
    database_name: str | None = None
    sql: str | None = None
    kind: str | None = None
    uuid: str | None = None
    changed_on: str | None = None
    owners: tuple[str, ...] = ()
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def is_virtual(self) -> bool:
        """Return True if this dataset is backed by a virtual SQL query."""
        return bool(self.sql and self.sql.strip()) or self.kind == "virtual"

    @property
    def qualified_name(self) -> str:
        """Return schema-qualified dataset name when schema is present."""
        if self.schema:
            return f"{self.schema}.{self.table_name}"
        return self.table_name

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> Dataset:
        """Construct a Dataset from a Superset REST API payload."""
        db = data.get("database")
        db_id = data.get("database_id")
        db_name = data.get("database_name")
        if isinstance(db, dict):
            if db_id is None and db.get("id") is not None:
                db_id = int(db["id"])
            if db_name is None:
                db_name = db.get("database_name")
        elif isinstance(db, int) and db_id is None:
            db_id = db

        return cls(
            id=int(data["id"]),
            table_name=str(data.get("table_name") or data.get("datasource_name") or ""),
            schema=data.get("schema") or None,
            database_id=int(db_id) if db_id is not None else None,
            database_name=db_name,
            sql=data.get("sql") or None,
            kind=data.get("kind") or data.get("datasource_type"),
            uuid=data.get("uuid"),
            changed_on=data.get("changed_on_utc") or data.get("changed_on"),
            owners=_extract_owners(data.get("owners")),
            raw=dict(data),
        )


@dataclass
class Chart:
    """Represents a Superset chart (slice)."""

    id: int
    slice_name: str
    viz_type: str | None = None
    datasource_id: int | None = None
    datasource_type: str | None = None
    datasource_name: str | None = None
    dashboard_ids: tuple[int, ...] = ()
    uuid: str | None = None
    changed_on: str | None = None
    owners: tuple[str, ...] = ()
    params: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> Chart:
        """Construct a Chart from a Superset REST API payload."""
        raw_params = data.get("params")
        parsed_params: dict[str, Any] = {}
        if isinstance(raw_params, dict):
            parsed_params = raw_params
        elif isinstance(raw_params, str) and raw_params.strip():
            try:
                loaded = json.loads(raw_params)
                if isinstance(loaded, dict):
                    parsed_params = loaded
            except json.JSONDecodeError:
                parsed_params = {}

        datasource_id = data.get("datasource_id")
        if datasource_id is None and isinstance(parsed_params.get("datasource"), str):
            ds_token = parsed_params["datasource"].split("__", 1)[0]
            if ds_token.isdigit():
                datasource_id = int(ds_token)

        dashboard_ids = _extract_id_list(data.get("dashboards"))
        if not dashboard_ids and data.get("dashboard_ids"):
            dashboard_ids = _extract_id_list(data.get("dashboard_ids"))

        return cls(
            id=int(data["id"]),
            slice_name=str(data.get("slice_name") or ""),
            viz_type=data.get("viz_type") or parsed_params.get("viz_type"),
            datasource_id=int(datasource_id) if datasource_id is not None else None,
            datasource_type=data.get("datasource_type"),
            datasource_name=data.get("datasource_name_text") or data.get("datasource_name"),
            dashboard_ids=dashboard_ids,
            uuid=data.get("uuid"),
            changed_on=data.get("changed_on_utc") or data.get("changed_on"),
            owners=_extract_owners(data.get("owners")),
            params=parsed_params,
            raw=dict(data),
        )


@dataclass
class Dashboard:
    """Represents a Superset dashboard."""

    id: int
    dashboard_title: str
    slug: str | None = None
    published: bool = False
    url: str | None = None
    uuid: str | None = None
    changed_on: str | None = None
    owners: tuple[str, ...] = ()
    chart_ids: tuple[int, ...] = ()
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> Dashboard:
        """Construct a Dashboard from a Superset REST API payload."""
        chart_ids = _extract_id_list(data.get("charts"))
        if not chart_ids and data.get("chart_ids"):
            chart_ids = _extract_id_list(data.get("chart_ids"))

        return cls(
            id=int(data["id"]),
            dashboard_title=str(data.get("dashboard_title") or ""),
            slug=data.get("slug") or None,
            published=bool(data.get("published", False)),
            url=data.get("url") or None,
            uuid=data.get("uuid"),
            changed_on=data.get("changed_on_utc") or data.get("changed_on"),
            owners=_extract_owners(data.get("owners")),
            chart_ids=chart_ids,
            raw=dict(data),
        )


@dataclass(frozen=True)
class TableReference:
    """Represents a physical Postgres table referenced by a dataset or SQL query."""

    table: str
    schema: str | None = None
    catalog: str | None = None
    default_schema: str | None = None
    database_name: str | None = None

    @property
    def effective_schema(self) -> str | None:
        """Return explicit schema if present, otherwise fall back to default_schema."""
        return self.schema or self.default_schema

    @property
    def qualified_name(self) -> str:
        """Return dot-separated table name using available catalog/effective_schema."""
        parts = [p for p in (self.catalog, self.effective_schema, self.table) if p]
        return ".".join(parts)

    def dagster_asset_key_path(
        self,
        key_prefix: str | tuple[str, ...] | list[str] | None = None,
        *,
        include_database: bool = False,
    ) -> tuple[str, ...]:
        """Return a tuple suitable for ``dagster.AssetKey(path)``."""
        prefix_parts: list[str] = []
        if isinstance(key_prefix, str):
            if key_prefix:
                prefix_parts = [key_prefix]
        elif key_prefix:
            prefix_parts = [str(p) for p in key_prefix if str(p)]

        db_parts = [self.database_name] if (include_database and self.database_name) else []
        table_parts = [p for p in (self.catalog, self.effective_schema, self.table) if p]
        return tuple([*prefix_parts, *db_parts, *table_parts])


@dataclass
class AssetLineage:
    """Full lineage graph for a Superset dashboard down to Postgres source tables."""

    dashboard: Dashboard
    charts: list[Chart] = field(default_factory=list)
    datasets: list[Dataset] = field(default_factory=list)
    tables: list[TableReference] = field(default_factory=list)
    dataset_tables: dict[int, list[TableReference]] = field(default_factory=dict)

    def to_dagster_deps(
        self,
        key_prefix: str | tuple[str, ...] | list[str] | None = None,
        *,
        include_database: bool = False,
    ) -> list[tuple[str, ...]]:
        """Return deduplicated Dagster asset key tuples for all upstream tables."""
        seen: set[tuple[str, ...]] = set()
        deps: list[tuple[str, ...]] = []
        for ref in self.tables:
            path = ref.dagster_asset_key_path(
                key_prefix=key_prefix,
                include_database=include_database,
            )
            if path not in seen:
                seen.add(path)
                deps.append(path)
        return deps

    def to_dict(self) -> dict[str, Any]:
        """Serialize the lineage graph into plain JSON-friendly Python primitives."""
        return {
            "dashboard": {
                "id": self.dashboard.id,
                "title": self.dashboard.dashboard_title,
                "slug": self.dashboard.slug,
                "published": self.dashboard.published,
            },
            "charts": [
                {"id": c.id, "name": c.slice_name, "datasource_id": c.datasource_id}
                for c in self.charts
            ],
            "datasets": [
                {
                    "id": d.id,
                    "name": d.qualified_name,
                    "is_virtual": d.is_virtual,
                    "tables": [
                        t.qualified_name for t in self.dataset_tables.get(d.id, [])
                    ],
                }
                for d in self.datasets
            ],
            "tables": [
                {
                    "database_name": t.database_name,
                    "catalog": t.catalog,
                    "schema": t.schema,
                    "effective_schema": t.effective_schema,
                    "table": t.table,
                    "qualified_name": t.qualified_name,
                }
                for t in self.tables
            ],
        }


@dataclass
class DatabaseMapping:
    """Remapping configuration for promoting Superset assets across environments."""

    source_name: str | None = None
    source_uuid: str | None = None
    target_name: str | None = None
    target_uuid: str | None = None
    target_sqlalchemy_uri: str | None = None
    target_password: str | None = None
    schema_map: dict[str, str] | None = None


@dataclass
class PromotionResult:
    """Summary returned after promoting assets between Superset instances."""

    asset_type: str
    asset_ids: list[int]
    source_url: str
    target_url: str
    dry_run: bool
    files_in_bundle: list[str]
    remapped_databases: dict[str, str]
    response: dict[str, Any] | None = None
