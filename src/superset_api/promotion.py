"""Cross-environment asset promotion (e.g. sys-dev -> prod) for Superset."""

from __future__ import annotations

import io
from typing import TYPE_CHECKING, Any, Sequence
import zipfile

import yaml

from .exceptions import AssetPromotionError
from .models import Database, DatabaseMapping, PromotionResult

if TYPE_CHECKING:
    from .client import SupersetClient

_ASSET_FOLDERS = ("databases", "datasets", "charts", "dashboards")


def _normalize_archive_path(filename: str) -> str:
    """Normalize a ZIP entry path to its Superset-relative segment if wrapped in a root dir."""
    parts = [p for p in filename.replace("\\", "/").split("/") if p]
    if not parts:
        return ""
    if parts[0] == "metadata.yaml" or parts[0] in _ASSET_FOLDERS:
        return "/".join(parts)
    if len(parts) >= 2 and (parts[1] == "metadata.yaml" or parts[1] in _ASSET_FOLDERS):
        return "/".join(parts[1:])
    return "/".join(parts)


def inspect_bundle(bundle_bytes: bytes) -> dict[str, Any]:
    """Inspect a Superset export ZIP archive and return parsed YAML metadata."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(bundle_bytes), "r")
    except zipfile.BadZipFile as exc:
        raise AssetPromotionError(f"Invalid Superset export ZIP archive: {exc}") from exc

    summary: dict[str, Any] = {
        "files": [],
        "metadata": None,
        "databases": [],
        "datasets": [],
        "charts": [],
        "dashboards": [],
    }

    with zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            summary["files"].append(info.filename)
            rel_path = _normalize_archive_path(info.filename)
            if not rel_path.endswith((".yaml", ".yml")):
                continue

            raw_text = zf.read(info.filename).decode("utf-8")
            parsed = yaml.safe_load(raw_text)
            if rel_path == "metadata.yaml":
                summary["metadata"] = parsed
                continue

            top = rel_path.split("/", 1)[0]
            if top in _ASSET_FOLDERS and isinstance(parsed, dict):
                entry = {"path": rel_path, **parsed}
                summary[top].append(entry)

    return summary


def _find_mapping(
    db_data: dict[str, Any],
    db_mappings: Sequence[DatabaseMapping] | None,
) -> DatabaseMapping | None:
    if not db_mappings:
        return None
    src_uuid = db_data.get("uuid")
    src_name = db_data.get("database_name")
    for mapping in db_mappings:
        if mapping.source_uuid and src_uuid and mapping.source_uuid == src_uuid:
            return mapping
        if mapping.source_name and src_name and mapping.source_name == src_name:
            return mapping
    return None


def _match_target_database(
    db_data: dict[str, Any],
    mapping: DatabaseMapping | None,
    target_dbs_by_name: dict[str, Database],
    target_dbs_by_uuid: dict[str, Database],
) -> Database | None:
    if mapping:
        if mapping.target_uuid and mapping.target_uuid in target_dbs_by_uuid:
            return target_dbs_by_uuid[mapping.target_uuid]
        if mapping.target_name:
            if mapping.target_name in target_dbs_by_name:
                return target_dbs_by_name[mapping.target_name]
            lowered = mapping.target_name.lower()
            for name, db in target_dbs_by_name.items():
                if name.lower() == lowered:
                    return db

    src_name = db_data.get("database_name")
    if src_name:
        if src_name in target_dbs_by_name:
            return target_dbs_by_name[src_name]
        lowered = str(src_name).lower()
        for name, db in target_dbs_by_name.items():
            if name.lower() == lowered:
                return db
    return None


def rewrite_bundle(
    bundle_bytes: bytes,
    *,
    db_mappings: Sequence[DatabaseMapping] | None = None,
    target_client: SupersetClient | None = None,
    auto_match_databases: bool = True,
    schema_map: dict[str, str] | None = None,
) -> tuple[bytes, dict[str, str], dict[str, str]]:
    """Rewrite database UUIDs, URIs, and dataset schemas inside a Superset export ZIP.

    Returns:
        A tuple of ``(rewritten_zip_bytes, remapped_databases, password_map)`` where:
        - ``remapped_databases`` maps ``source_uuid -> target_uuid`` for remapped DBs.
        - ``password_map`` maps ``"databases/<file>.yaml" -> password`` for Superset's
          import ``passwords`` form field.
    """
    try:
        src_zip = zipfile.ZipFile(io.BytesIO(bundle_bytes), "r")
    except zipfile.BadZipFile as exc:
        raise AssetPromotionError(f"Invalid Superset export ZIP archive: {exc}") from exc

    target_dbs_by_name: dict[str, Database] = {}
    target_dbs_by_uuid: dict[str, Database] = {}
    if target_client is not None and (auto_match_databases or db_mappings):
        for db in target_client.list_databases():
            target_dbs_by_name[db.database_name] = db
            if db.uuid:
                target_dbs_by_uuid[db.uuid] = db

    entries: list[tuple[zipfile.ZipInfo, bytes, str]] = []
    with src_zip:
        for info in src_zip.infolist():
            if info.is_dir():
                continue
            entries.append((info, src_zip.read(info.filename), _normalize_archive_path(info.filename)))

    uuid_remap: dict[str, str] = {}
    per_source_db_schema_map: dict[str, dict[str, str]] = {}
    password_map: dict[str, str] = {}
    rewritten_files: dict[str, bytes] = {}

    # Pass 1: rewrite databases/*.yaml and build UUID / schema remapping tables
    for info, raw_bytes, rel_path in entries:
        if not rel_path.startswith("databases/") or not rel_path.endswith((".yaml", ".yml")):
            continue

        db_data = yaml.safe_load(raw_bytes.decode("utf-8"))
        if not isinstance(db_data, dict):
            continue

        src_uuid = db_data.get("uuid")
        mapping = _find_mapping(db_data, db_mappings)
        matched_target = None
        if mapping is not None or auto_match_databases:
            matched_target = _match_target_database(
                db_data,
                mapping,
                target_dbs_by_name,
                target_dbs_by_uuid,
            )

        new_uuid = (
            (mapping.target_uuid if mapping else None)
            or (matched_target.uuid if matched_target else None)
            or src_uuid
        )
        new_name = (
            (mapping.target_name if mapping else None)
            or (matched_target.database_name if matched_target else None)
            or db_data.get("database_name")
        )

        if src_uuid and new_uuid:
            if new_uuid != src_uuid:
                uuid_remap[src_uuid] = new_uuid
            db_data["uuid"] = new_uuid

        if new_name:
            db_data["database_name"] = new_name

        if mapping and mapping.target_sqlalchemy_uri:
            db_data["sqlalchemy_uri"] = mapping.target_sqlalchemy_uri

        if mapping and mapping.target_password:
            password_map[rel_path] = mapping.target_password

        if mapping and mapping.schema_map:
            if src_uuid:
                per_source_db_schema_map[src_uuid] = mapping.schema_map
            if new_uuid:
                per_source_db_schema_map[new_uuid] = mapping.schema_map

        rewritten_files[info.filename] = yaml.safe_dump(
            db_data, sort_keys=False, allow_unicode=True
        ).encode("utf-8")

    # Pass 2: rewrite datasets/*.yaml with remapped database_uuid and schema_map
    for info, raw_bytes, rel_path in entries:
        if not rel_path.startswith("datasets/") or not rel_path.endswith((".yaml", ".yml")):
            continue

        ds_data = yaml.safe_load(raw_bytes.decode("utf-8"))
        if not isinstance(ds_data, dict):
            continue

        orig_db_uuid = ds_data.get("database_uuid")
        if orig_db_uuid and orig_db_uuid in uuid_remap:
            ds_data["database_uuid"] = uuid_remap[orig_db_uuid]

        active_schema_map = (
            per_source_db_schema_map.get(orig_db_uuid or "")
            or per_source_db_schema_map.get(ds_data.get("database_uuid") or "")
            or schema_map
        )
        if active_schema_map and ds_data.get("schema") in active_schema_map:
            ds_data["schema"] = active_schema_map[ds_data["schema"]]

        rewritten_files[info.filename] = yaml.safe_dump(
            ds_data, sort_keys=False, allow_unicode=True
        ).encode("utf-8")

    # Reassemble ZIP archive preserving original paths
    out_buf = io.BytesIO()
    with zipfile.ZipFile(out_buf, "w", compression=zipfile.ZIP_DEFLATED) as dst_zip:
        for info, raw_bytes, _ in entries:
            payload = rewritten_files.get(info.filename, raw_bytes)
            dst_zip.writestr(info.filename, payload)

    return out_buf.getvalue(), uuid_remap, password_map


def _promote_assets(
    asset_type: str,
    source_client: SupersetClient,
    target_client: SupersetClient,
    ids: Sequence[int],
    *,
    overwrite: bool = True,
    db_mappings: Sequence[DatabaseMapping] | None = None,
    auto_match_databases: bool = True,
    schema_map: dict[str, str] | None = None,
    passwords: dict[str, str] | None = None,
    dry_run: bool = False,
) -> PromotionResult:
    id_list = [int(i) for i in ids]
    if not id_list:
        raise AssetPromotionError(f"At least one {asset_type} ID is required for promotion.")

    if asset_type == "dashboard":
        raw_bundle = source_client.export_dashboards(id_list)
    elif asset_type == "chart":
        raw_bundle = source_client.export_charts(id_list)
    elif asset_type == "dataset":
        raw_bundle = source_client.export_datasets(id_list)
    else:
        raise AssetPromotionError(f"Unsupported asset_type: {asset_type}")

    rewritten_bundle, remapped_dbs, mapping_passwords = rewrite_bundle(
        raw_bundle,
        db_mappings=db_mappings,
        target_client=target_client,
        auto_match_databases=auto_match_databases,
        schema_map=schema_map,
    )

    merged_passwords: dict[str, str] = {**mapping_passwords, **(passwords or {})}
    inspected = inspect_bundle(rewritten_bundle)

    response: dict[str, Any] | None = None
    if not dry_run:
        pwd_arg = merged_passwords or None
        if asset_type == "dashboard":
            response = target_client.import_dashboards(
                rewritten_bundle, overwrite=overwrite, passwords=pwd_arg
            )
        elif asset_type == "chart":
            response = target_client.import_charts(
                rewritten_bundle, overwrite=overwrite, passwords=pwd_arg
            )
        elif asset_type == "dataset":
            response = target_client.import_datasets(
                rewritten_bundle, overwrite=overwrite, passwords=pwd_arg
            )

    return PromotionResult(
        asset_type=asset_type,
        asset_ids=id_list,
        source_url=source_client.base_url,
        target_url=target_client.base_url,
        dry_run=dry_run,
        files_in_bundle=inspected["files"],
        remapped_databases=remapped_dbs,
        response=response,
    )


def promote_dashboards(
    source_client: SupersetClient,
    target_client: SupersetClient,
    dashboard_ids: Sequence[int],
    *,
    overwrite: bool = True,
    db_mappings: Sequence[DatabaseMapping] | None = None,
    auto_match_databases: bool = True,
    schema_map: dict[str, str] | None = None,
    passwords: dict[str, str] | None = None,
    dry_run: bool = False,
) -> PromotionResult:
    """Promote one or more dashboards (plus charts/datasets) from source to target."""
    return _promote_assets(
        "dashboard",
        source_client,
        target_client,
        dashboard_ids,
        overwrite=overwrite,
        db_mappings=db_mappings,
        auto_match_databases=auto_match_databases,
        schema_map=schema_map,
        passwords=passwords,
        dry_run=dry_run,
    )


def promote_charts(
    source_client: SupersetClient,
    target_client: SupersetClient,
    chart_ids: Sequence[int],
    *,
    overwrite: bool = True,
    db_mappings: Sequence[DatabaseMapping] | None = None,
    auto_match_databases: bool = True,
    schema_map: dict[str, str] | None = None,
    passwords: dict[str, str] | None = None,
    dry_run: bool = False,
) -> PromotionResult:
    """Promote one or more charts (plus their datasets) from source to target."""
    return _promote_assets(
        "chart",
        source_client,
        target_client,
        chart_ids,
        overwrite=overwrite,
        db_mappings=db_mappings,
        auto_match_databases=auto_match_databases,
        schema_map=schema_map,
        passwords=passwords,
        dry_run=dry_run,
    )


def promote_datasets(
    source_client: SupersetClient,
    target_client: SupersetClient,
    dataset_ids: Sequence[int],
    *,
    overwrite: bool = True,
    db_mappings: Sequence[DatabaseMapping] | None = None,
    auto_match_databases: bool = True,
    schema_map: dict[str, str] | None = None,
    passwords: dict[str, str] | None = None,
    dry_run: bool = False,
) -> PromotionResult:
    """Promote one or more datasets from source to target."""
    return _promote_assets(
        "dataset",
        source_client,
        target_client,
        dataset_ids,
        overwrite=overwrite,
        db_mappings=db_mappings,
        auto_match_databases=auto_match_databases,
        schema_map=schema_map,
        passwords=passwords,
        dry_run=dry_run,
    )
