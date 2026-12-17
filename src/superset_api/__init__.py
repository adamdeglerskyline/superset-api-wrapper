"""superset_api: Ergonomic Apache Superset REST API wrapper, Postgres SQL lineage parser, and asset promotion."""

from .client import SupersetClient
from .exceptions import (
    AssetPromotionError,
    SQLParseError,
    SupersetAPIError,
    SupersetAuthError,
    SupersetError,
    SupersetNotFoundError,
)
from .lineage import (
    build_dashboard_lineage,
    build_workspace_lineage,
    extract_dataset_tables,
    to_dagster_lineage_map,
)
from .models import (
    AssetLineage,
    Chart,
    Dashboard,
    Database,
    DatabaseMapping,
    Dataset,
    PromotionResult,
    TableReference,
)
from .promotion import (
    inspect_bundle,
    promote_charts,
    promote_dashboards,
    promote_datasets,
    rewrite_bundle,
)
from .sql_parser import extract_tables

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "AssetLineage",
    "AssetPromotionError",
    "Chart",
    "Dashboard",
    "Database",
    "DatabaseMapping",
    "Dataset",
    "PromotionResult",
    "SQLParseError",
    "SupersetAPIError",
    "SupersetAuthError",
    "SupersetClient",
    "SupersetError",
    "SupersetNotFoundError",
    "TableReference",
    "build_dashboard_lineage",
    "build_workspace_lineage",
    "extract_dataset_tables",
    "extract_tables",
    "inspect_bundle",
    "promote_charts",
    "promote_dashboards",
    "promote_datasets",
    "rewrite_bundle",
    "to_dagster_lineage_map",
]
