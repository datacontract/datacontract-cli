"""Merge an existing ODCS/DCS data contract with a fresh import from a source."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from open_data_contract_standard.model import (
    CustomProperty,
    MapDefinition,
    OpenDataContractStandard,
    Relationship,
    SchemaObject,
    SchemaProperty,
    Server,
)

from datacontract.config import Config
from datacontract.lint import resolve
from datacontract.model.exceptions import DataContractException
from datacontract.model.odcs import TABLE_VALUED_FUNCTION
from datacontract.model.run import ResultEnum
from datacontract.model.server import get_server_type

logger = logging.getLogger(__name__)

# Formats whose importer accepts a list of tables/models via a single kwarg.
_TABLE_LIST_KWARG: dict[str, str] = {
    "postgres": "postgres_table",
    "redshift": "redshift_table",
    "trino": "trino_table",
    "oracle": "oracle_table",
    "sqlserver": "sqlserver_table",
    "mysql": "mysql_table",
    "clickhouse": "clickhouse_table",
    "hive": "hive_table",
    "dremio": "dremio_table",
    "athena": "athena_table",
    "glue": "glue_table",
    "dbt": "dbt_model",
    "dbml": "dbml_table",
    "odata": "odata_resource",
}

# Formats whose table names are matched case-sensitively.
_CASE_SENSITIVE_FORMATS = {"clickhouse"}

# Technical customProperties owned by the source importer (updated on merge).
_TECHNICAL_PROPERTY_CUSTOM_KEYS = frozenset(
    {
        "precision",
        "scale",
        "icebergFieldId",
        "ordinalPosition",
        "default",
        "characterSet",
        "collation",
        "protoFieldNumber",
    }
)
_TECHNICAL_SCHEMA_CUSTOM_KEYS = frozenset({"arguments", "namespace"})

_SERVER_TYPES_FOR_FORMAT: dict[str, tuple[str, ...]] = {
    "unity": ("databricks",),
    "adls": ("azure",),
    "gcs": ("gcs", "s3"),
    "odata": ("api",),
}


@dataclass
class MergePlan:
    """Normalized inputs and tracking metadata for a `--merge` import."""

    existing: OpenDataContractStandard
    source: Optional[str]
    kwargs: dict[str, Any]
    table_selective: bool
    existing_tables: list[str]
    requested_tables: list[str]
    case_sensitive: bool = False


def load_merge_contract(
    merge: str | Path | OpenDataContractStandard,
    config: Config | None = None,
) -> OpenDataContractStandard:
    """Load the base data contract to merge with (supports ODCS, legacy DCS, files, HTTP/S, S3)."""
    if isinstance(merge, OpenDataContractStandard):
        return merge
    return resolve.resolve_data_contract(data_contract_location=str(merge), config=config)


def prepare_merge_import(
    format: str,
    source: Optional[str],
    kwargs: dict[str, Any],
    merge: str | Path | OpenDataContractStandard,
    config: Config | None = None,
) -> MergePlan:
    """Resolve the existing contract, fill connection defaults from `servers`, and combine table selections."""
    existing = load_merge_contract(merge, config=config)
    updated_kwargs = dict(kwargs)
    server = _find_matching_server(existing, format)
    source = _apply_server_defaults(format, source, updated_kwargs, server)

    case_sensitive = format in _CASE_SENSITIVE_FORMATS
    existing_schemas = existing.schema_ or []

    if format in _TABLE_LIST_KWARG:
        kwarg_name = _TABLE_LIST_KWARG[format]
        existing_tables = [
            (s.name if format == "dbt" else (s.physicalName or s.name))
            for s in existing_schemas
            if (s.name if format == "dbt" else (s.physicalName or s.name))
        ]
        requested_tables = list(updated_kwargs.get(kwarg_name) or [])
        combined = _dedupe_tables(existing_tables + requested_tables, case_sensitive=case_sensitive)
        if combined:
            updated_kwargs[kwarg_name] = combined
        updated_kwargs["merge_optional_tables"] = _optional_table_set(
            existing_tables, requested_tables, case_sensitive=case_sensitive
        )
        return MergePlan(
            existing=existing,
            source=source,
            kwargs=updated_kwargs,
            table_selective=True,
            existing_tables=existing_tables,
            requested_tables=requested_tables,
            case_sensitive=case_sensitive,
        )

    if format == "bigquery" and source is None:
        existing_regular = [
            s.physicalName or s.name
            for s in existing_schemas
            if (s.physicalName or s.name) and (s.physicalType or "").lower() != TABLE_VALUED_FUNCTION
        ]
        existing_tvfs = [
            s.physicalName or s.name
            for s in existing_schemas
            if (s.physicalName or s.name) and (s.physicalType or "").lower() == TABLE_VALUED_FUNCTION
        ]
        requested_regular = list(updated_kwargs.get("bigquery_table") or [])
        requested_tvfs = list(updated_kwargs.get("bigquery_table_valued_function") or [])
        include_tvfs = bool(updated_kwargs.get("bigquery_include_table_valued_functions"))

        # When neither regular tables nor TVFs exist or are requested, let BigQuery import the full dataset.
        if existing_regular or requested_regular or existing_tvfs or requested_tvfs:
            combined_regular = _dedupe_tables(existing_regular + requested_regular, case_sensitive=False)
            combined_tvfs = _dedupe_tables(existing_tvfs + requested_tvfs, case_sensitive=False)
            updated_kwargs["bigquery_table"] = combined_regular
            if combined_tvfs or include_tvfs:
                updated_kwargs["bigquery_table_valued_function"] = combined_tvfs
            updated_kwargs["merge_optional_tables"] = _optional_table_set(
                existing_regular, requested_regular, case_sensitive=False
            )
            updated_kwargs["merge_optional_tvfs"] = _optional_table_set(
                existing_tvfs, requested_tvfs, case_sensitive=False
            )

        return MergePlan(
            existing=existing,
            source=source,
            kwargs=updated_kwargs,
            table_selective=True,
            existing_tables=existing_regular + existing_tvfs,
            requested_tables=requested_regular + requested_tvfs,
        )

    if format in ("databricks", "unity") and source is None:
        requested_tables = list(updated_kwargs.get("unity_table_full_name") or [])
        prefix = _unity_prefix(server, requested_tables)
        existing_tables = [
            _qualify_unity_table(s.physicalName or s.name, prefix)
            for s in existing_schemas
            if (s.physicalName or s.name)
        ]
        combined = _dedupe_tables(existing_tables + requested_tables, case_sensitive=False)
        if combined:
            updated_kwargs["unity_table_full_name"] = combined
        updated_kwargs["merge_optional_tables"] = _optional_table_set(
            existing_tables, requested_tables, case_sensitive=False
        )
        return MergePlan(
            existing=existing,
            source=source,
            kwargs=updated_kwargs,
            table_selective=True,
            existing_tables=existing_tables,
            requested_tables=requested_tables,
            case_sensitive=case_sensitive,
        )

    if format == "spark" and updated_kwargs.get("dataframe") is None:
        existing_tables = [s.physicalName or s.name for s in existing_schemas if (s.physicalName or s.name)]
        requested_tables = [t.strip() for t in source.split(",") if t.strip()] if source else []
        combined = _dedupe_tables(existing_tables + requested_tables, case_sensitive=False)
        if combined:
            source = ",".join(combined)
        updated_kwargs["merge_optional_tables"] = _optional_table_set(
            existing_tables, requested_tables, case_sensitive=False
        )
        return MergePlan(
            existing=existing,
            source=source,
            kwargs=updated_kwargs,
            table_selective=True,
            existing_tables=existing_tables,
            requested_tables=requested_tables,
            case_sensitive=case_sensitive,
        )

    return MergePlan(
        existing=existing,
        source=source,
        kwargs=updated_kwargs,
        table_selective=False,
        existing_tables=[],
        requested_tables=[],
    )


def merge_data_contracts(plan: MergePlan, imported: OpenDataContractStandard) -> OpenDataContractStandard:
    """Merge `imported` structure into `plan.existing` while preserving author-owned metadata."""
    imported_schemas = list(imported.schema_ or [])

    if plan.table_selective and plan.requested_tables:
        _verify_requested_tables_present(
            plan.requested_tables,
            imported_schemas,
            case_sensitive=plan.case_sensitive,
        )

    merged = plan.existing.model_copy(deep=True)
    if not merged.servers and imported.servers:
        merged.servers = list(imported.servers)

    existing_schemas = list(merged.schema_ or [])
    matched_imported_indices: set[int] = set()
    result_schemas: list[SchemaObject] = []

    for old_schema in existing_schemas:
        match_idx = _find_matching_schema_index(
            old_schema,
            imported_schemas,
            matched_imported_indices,
            case_sensitive=plan.case_sensitive,
        )
        if match_idx is not None:
            matched_imported_indices.add(match_idx)
            result_schemas.append(_merge_schema_object(old_schema, imported_schemas[match_idx]))
        elif plan.table_selective:
            table_label = old_schema.physicalName or old_schema.name
            logger.warning(
                "Table '%s' from the existing contract was not found in the source and has been removed.",
                table_label,
            )
        else:
            result_schemas.append(old_schema)

    for idx, new_schema in enumerate(imported_schemas):
        if idx not in matched_imported_indices:
            result_schemas.append(new_schema)

    merged.schema_ = result_schemas
    return merged


def _find_matching_server(existing: OpenDataContractStandard, format: str) -> Optional[Server]:
    expected_types = _SERVER_TYPES_FOR_FORMAT.get(format, (format,))
    servers = existing.servers or []
    for server in servers:
        if get_server_type(server) in expected_types:
            return server
    return None


def _to_int_port(port: Any) -> Optional[int]:
    if port is None:
        return None
    try:
        return int(port)
    except (TypeError, ValueError):
        return None


def _set_if_none(target: dict[str, Any], key: str, value: Any) -> None:
    if target.get(key) is None and value is not None:
        target[key] = value


def _apply_server_defaults(
    format: str,
    source: Optional[str],
    kwargs: dict[str, Any],
    server: Optional[Server],
) -> Optional[str]:
    if server is None:
        return source

    if format in ("postgres", "redshift", "sqlserver"):
        if source is None:
            source = server.host
        _set_if_none(kwargs, "port", _to_int_port(server.port))
        _set_if_none(kwargs, "database", server.database)
        _set_if_none(kwargs, "schema", server.schema_)
    elif format in ("mysql", "clickhouse", "hive"):
        if source is None:
            source = server.host
        _set_if_none(kwargs, "port", _to_int_port(server.port))
        _set_if_none(kwargs, "database", server.database)
    elif format == "oracle":
        if source is None:
            source = server.host
        _set_if_none(kwargs, "port", _to_int_port(server.port))
        _set_if_none(kwargs, "service_name", server.serviceName)
        _set_if_none(kwargs, "schema", server.schema_)
    elif format == "trino":
        if source is None:
            source = server.host
        _set_if_none(kwargs, "port", _to_int_port(server.port))
        _set_if_none(kwargs, "catalog", server.catalog)
        _set_if_none(kwargs, "schema", server.schema_)
    elif format == "dremio":
        if source is None:
            source = server.host
        _set_if_none(kwargs, "port", _to_int_port(server.port))
        _set_if_none(kwargs, "schema", server.schema_)
    elif format == "athena":
        _set_if_none(kwargs, "schema", server.schema_)
        _set_if_none(kwargs, "staging_dir", server.stagingDir)
        _set_if_none(kwargs, "region", server.regionName)
        _set_if_none(kwargs, "catalog", server.catalog)
    elif format == "glue":
        if source is None:
            source = server.database
    elif format == "bigquery" and source is None:
        _set_if_none(kwargs, "bigquery_project", server.project)
        _set_if_none(kwargs, "bigquery_dataset", server.dataset)
    elif format == "snowflake":
        if source is None:
            source = server.account
        _set_if_none(kwargs, "database", server.database)
        _set_if_none(kwargs, "schema", server.schema_)
    elif format == "iceberg" and source is None:
        _set_if_none(kwargs, "iceberg_catalog_url", server.catalogUrl)
        _set_if_none(kwargs, "iceberg_catalog", server.catalog)
        _set_if_none(kwargs, "iceberg_namespace", server.namespace)
        _set_if_none(kwargs, "iceberg_warehouse", server.warehouse)
    elif format in ("s3", "gcs", "adls"):
        if source is None:
            source = server.location
        _set_if_none(kwargs, "file_format", server.format)
        _set_if_none(kwargs, "delimiter", server.delimiter)
        _set_if_none(kwargs, "endpoint_url", server.endpointUrl)
    elif format == "odata":
        if source is None:
            source = server.location

    return source


def _dedupe_tables(tables: list[str], *, case_sensitive: bool) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for table in tables:
        key = table if case_sensitive else table.casefold()
        if key not in seen:
            seen.add(key)
            result.append(table)
    return result


def _optional_table_set(existing_tables: list[str], requested_tables: list[str], *, case_sensitive: bool) -> set[str]:
    req_keys = {t if case_sensitive else t.casefold() for t in requested_tables}
    return {
        (t if case_sensitive else t.casefold())
        for t in existing_tables
        if (t if case_sensitive else t.casefold()) not in req_keys
    }


def _unity_prefix(server: Optional[Server], requested_tables: list[str]) -> Optional[str]:
    if server is not None and server.catalog and server.schema_:
        return f"{server.catalog}.{server.schema_}"
    for table in requested_tables:
        parts = table.split(".")
        if len(parts) == 3:
            return f"{parts[0]}.{parts[1]}"
    return None


def _qualify_unity_table(name: str, prefix: Optional[str]) -> str:
    if name.count(".") >= 2 or not prefix:
        return name
    return f"{prefix}.{name}"


def _verify_requested_tables_present(
    requested_tables: list[str],
    imported_schemas: list[SchemaObject],
    *,
    case_sensitive: bool = False,
) -> None:
    def _norm(value: str) -> str:
        return value if case_sensitive else value.casefold()

    imported_keys: set[str] = set()
    for schema in imported_schemas:
        for candidate in (schema.physicalName, schema.name):
            if candidate:
                imported_keys.add(_norm(candidate))
                imported_keys.add(_norm(candidate.split(".")[-1]))

    missing = [
        table
        for table in requested_tables
        if _norm(table) not in imported_keys and _norm(table.split(".")[-1]) not in imported_keys
    ]
    if missing:
        raise DataContractException(
            type="schema",
            result=ResultEnum.failed,
            name="table not found",
            reason=f"Requested table(s) not found in source: {', '.join(missing)}",
            engine="datacontract-cli",
        )


def _find_matching_schema_index(
    old_schema: SchemaObject,
    imported_schemas: list[SchemaObject],
    already_matched: set[int],
    *,
    case_sensitive: bool = False,
) -> Optional[int]:
    old_physical = old_schema.physicalName or old_schema.name
    old_name = old_schema.name

    for idx, candidate in enumerate(imported_schemas):
        if idx not in already_matched and (candidate.physicalName or candidate.name) == old_physical:
            return idx
    for idx, candidate in enumerate(imported_schemas):
        if idx not in already_matched and old_name and candidate.name == old_name:
            return idx
    if case_sensitive:
        return None
    if old_physical:
        old_phys_cf = old_physical.casefold()
        for idx, candidate in enumerate(imported_schemas):
            cand_phys = candidate.physicalName or candidate.name
            if idx not in already_matched and cand_phys and cand_phys.casefold() == old_phys_cf:
                return idx
    if old_name:
        old_name_cf = old_name.casefold()
        for idx, candidate in enumerate(imported_schemas):
            if idx not in already_matched and candidate.name and candidate.name.casefold() == old_name_cf:
                return idx
    return None


def _merge_schema_object(existing: SchemaObject, imported: SchemaObject) -> SchemaObject:
    merged = existing.model_copy(deep=True)
    merged.physicalName = imported.physicalName or existing.physicalName
    merged.physicalType = imported.physicalType or existing.physicalType
    merged.logicalType = imported.logicalType or existing.logicalType
    merged.properties = _merge_properties(existing.properties, imported.properties)

    # Preserve author-owned schema metadata when present; fall back to source if unset.
    for field in (
        "id",
        "name",
        "businessName",
        "description",
        "dataGranularityDescription",
        "deprecated",
        "synonyms",
        "context",
        "authoritativeDefinitions",
        "quality",
        "tags",
        "relationships",
    ):
        if getattr(merged, field) is None:
            setattr(merged, field, getattr(imported, field))

    merged.customProperties = _merge_custom_properties(
        existing.customProperties,
        imported.customProperties,
        _TECHNICAL_SCHEMA_CUSTOM_KEYS,
    )
    return merged


def _merge_properties(
    existing_props: Optional[list[SchemaProperty]],
    imported_props: Optional[list[SchemaProperty]],
) -> Optional[list[SchemaProperty]]:
    if imported_props is None:
        return None
    if not existing_props:
        return list(imported_props)

    matched_old: set[int] = set()
    result: list[SchemaProperty] = []
    for new_prop in imported_props:
        old_idx = _find_matching_property_index(new_prop, existing_props, matched_old)
        if old_idx is not None:
            matched_old.add(old_idx)
            result.append(_merge_property(existing_props[old_idx], new_prop))
        else:
            result.append(new_prop)
    return result


def _find_matching_property_index(
    new_prop: SchemaProperty,
    existing_props: list[SchemaProperty],
    already_matched: set[int],
) -> Optional[int]:
    new_physical = new_prop.physicalName or new_prop.name
    new_name = new_prop.name

    for idx, candidate in enumerate(existing_props):
        if idx not in already_matched and (candidate.physicalName or candidate.name) == new_physical:
            return idx
    for idx, candidate in enumerate(existing_props):
        if idx not in already_matched and new_name and candidate.name == new_name:
            return idx
    if new_physical:
        new_phys_cf = new_physical.casefold()
        for idx, candidate in enumerate(existing_props):
            cand_phys = candidate.physicalName or candidate.name
            if idx not in already_matched and cand_phys and cand_phys.casefold() == new_phys_cf:
                return idx
    if new_name:
        new_name_cf = new_name.casefold()
        for idx, candidate in enumerate(existing_props):
            if idx not in already_matched and candidate.name and candidate.name.casefold() == new_name_cf:
                return idx
    return None


def _merge_property(existing: SchemaProperty, imported: SchemaProperty) -> SchemaProperty:
    merged = existing.model_copy(deep=True)
    logical_type_changed = existing.logicalType != imported.logicalType

    # Structural fields come from the source.
    merged.physicalName = imported.physicalName or existing.physicalName
    merged.physicalType = imported.physicalType
    merged.logicalType = imported.logicalType
    merged.required = imported.required
    merged.primaryKey = imported.primaryKey
    merged.primaryKeyPosition = imported.primaryKeyPosition

    # Preserve unique / partitioning flags if the source importer did not emit them.
    merged.unique = imported.unique if imported.unique is not None else existing.unique
    merged.partitioned = imported.partitioned if imported.partitioned is not None else existing.partitioned
    merged.partitionKeyPosition = (
        imported.partitionKeyPosition if imported.partitionKeyPosition is not None else existing.partitionKeyPosition
    )

    if logical_type_changed:
        merged.logicalTypeOptions = imported.logicalTypeOptions
    elif existing.logicalTypeOptions or imported.logicalTypeOptions:
        merged.logicalTypeOptions = {
            **(existing.logicalTypeOptions or {}),
            **(imported.logicalTypeOptions or {}),
        }

    # Nested structures are merged recursively.
    merged.properties = _merge_properties(existing.properties, imported.properties)
    if existing.items is not None and imported.items is not None:
        merged.items = _merge_property(existing.items, imported.items)
    else:
        merged.items = imported.items

    if existing.map is not None and imported.map is not None:
        merged.map = MapDefinition(
            key=_merge_property(existing.map.key, imported.map.key)
            if existing.map.key and imported.map.key
            else imported.map.key,
            value=(
                _merge_property(existing.map.value, imported.map.value)
                if existing.map.value and imported.map.value
                else imported.map.value
            ),
        )
    else:
        merged.map = imported.map

    # Preserve author-owned property metadata when present; fall back to source if unset.
    for field in (
        "id",
        "name",
        "businessName",
        "description",
        "deprecated",
        "synonyms",
        "semanticType",
        "classification",
        "criticalDataElement",
        "encryptedName",
        "transformSourceObjects",
        "transformLogic",
        "transformDescription",
        "examples",
        "enum",
        "tags",
        "quality",
        "authoritativeDefinitions",
    ):
        if getattr(merged, field) is None:
            setattr(merged, field, getattr(imported, field))

    merged.relationships = _merge_relationships(existing.relationships, imported.relationships)
    merged.customProperties = _merge_custom_properties(
        existing.customProperties,
        imported.customProperties,
        _TECHNICAL_PROPERTY_CUSTOM_KEYS,
    )
    return merged


def _merge_relationships(
    existing: Optional[list[Relationship]],
    imported: Optional[list[Relationship]],
) -> Optional[list[Relationship]]:
    if not existing and not imported:
        return None
    result = list(existing or [])
    seen = {(r.type, r.to) for r in result}
    for rel in imported or []:
        key = (rel.type, rel.to)
        if key not in seen:
            seen.add(key)
            result.append(rel)
    return result


def _merge_custom_properties(
    existing: Optional[list[CustomProperty]],
    imported: Optional[list[CustomProperty]],
    technical_keys: frozenset[str],
) -> Optional[list[CustomProperty]]:
    if not existing and not imported:
        return None
    imported_by_key = {cp.property: cp for cp in (imported or [])}
    result: list[CustomProperty] = []
    seen: set[str] = set()

    for cp in existing or []:
        seen.add(cp.property)
        if cp.property in technical_keys:
            if cp.property in imported_by_key:
                result.append(imported_by_key[cp.property])
        else:
            result.append(cp)

    for cp in imported or []:
        if cp.property not in seen:
            seen.add(cp.property)
            result.append(cp)

    return result or None
