import json
import re
from typing import List, Optional, Union

import yaml
from open_data_contract_standard.model import Description, OpenDataContractStandard, SchemaObject, SchemaProperty

from datacontract.export.exporter import Exporter, _check_schema_name_for_export
from datacontract.export.sql_type_converter import convert_to_sql_type
from datacontract.integration.dbt_test_mapping import (
    _check_quotable,
    _column_argument,
    _for_dbt_templates,
    _is_must_quote_name,
    field_to_data_tests,
)
from datacontract.model.exceptions import DataContractException

_DBT_BARE_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def _get_description_str(description: Union[str, Description, None]) -> Optional[str]:
    """Extract description string from either a string or Description object."""
    if description is None:
        return None
    if isinstance(description, str):
        return description.strip().replace("\n", " ")
    # Description object - use purpose field
    if hasattr(description, "purpose") and description.purpose:
        return description.purpose.strip().replace("\n", " ")
    return None


class DbtModelsExporter(Exporter):
    def export(self, data_contract, schema_name, server, sql_server_type, export_args) -> str:
        return to_dbt_models_yaml(data_contract, server)


class DbtSourceExporter(Exporter):
    def export(self, data_contract, schema_name, server, sql_server_type, export_args) -> str:
        return to_dbt_sources_yaml(data_contract, server)


class DbtStageExporter(Exporter):
    def export(self, data_contract, schema_name, server, sql_server_type, export_args) -> str:
        model_name, model_value = _check_schema_name_for_export(data_contract, schema_name, self.export_format)
        return to_dbt_staging_sql(
            data_contract,
            model_name,
            model_value,
        )


def _get_owner(data_contract: OpenDataContractStandard) -> Optional[str]:
    """Get owner from team."""
    if data_contract.team is None:
        return None
    return data_contract.team.name


def _get_server_by_name(data_contract: OpenDataContractStandard, name: str):
    """Get a server by name."""
    if data_contract.servers is None:
        return None
    return next((s for s in data_contract.servers if s.server == name), None)


def to_dbt_models_yaml(odcs: OpenDataContractStandard, server: str = None) -> str:
    odcs = _for_dbt_templates(odcs)
    dbt = {
        "version": 2,
        "models": [],
    }

    if odcs.schema_:
        # find out the dialect if possible
        found_server = _get_server_by_name(odcs, server) if server else None
        adapter_type = found_server.type if found_server is not None else server

        for schema_obj in odcs.schema_:
            dbt_model = _to_dbt_model(schema_obj.name, schema_obj, odcs, adapter_type=adapter_type)
            dbt["models"].append(dbt_model)
    return yaml.safe_dump(dbt, indent=2, sort_keys=False, allow_unicode=True)


def to_dbt_staging_sql(odcs: OpenDataContractStandard, model_name: str, model_value: SchemaObject) -> str:
    contract_id = json.dumps(odcs.id, ensure_ascii=False)
    source_model = json.dumps(model_name, ensure_ascii=False)
    columns = []
    if model_value.properties:
        for prop in model_value.properties:
            column = prop.name
            if not _DBT_BARE_IDENTIFIER.fullmatch(column):
                _check_quotable(column)
                column = f"{{{{ adapter.quote({json.dumps(column, ensure_ascii=False)}) }}}}"
            columns.append(column)
    return f"""
    select
        {", ".join(columns)}
    from {{{{ source({contract_id}, {source_model}) }}}}
"""


def to_dbt_sources_yaml(odcs: OpenDataContractStandard, server: str = None):
    names = [("contract id", odcs.id)] + [("schema name", schema_obj.name) for schema_obj in odcs.schema_ or []]
    for kind, name in names:
        if name and ("'" in name or "\\" in name):
            raise DataContractException(
                type="dbt",
                name="export dbt-sources",
                reason=f"The {kind} {name!r} has a ' or a \\, which dbt writes into the source() call of its "
                "tests as it is.",
                engine="datacontract-cli",
            )
    odcs = _for_dbt_templates(odcs)
    source = {"name": odcs.id}
    dbt = {
        "version": 2,
        "sources": [source],
    }
    owner = _get_owner(odcs)
    if owner is not None:
        source["meta"] = {"owner": owner}
    desc_str = _get_description_str(odcs.description)
    if desc_str is not None:
        source["description"] = desc_str

    found_server = _get_server_by_name(odcs, server) if server else None
    adapter_type = None
    if found_server is not None:
        adapter_type = found_server.type
        if adapter_type == "bigquery":
            source["database"] = found_server.project
            source["schema"] = found_server.dataset
        else:
            source["database"] = found_server.database
            source["schema"] = found_server.schema_

    source["tables"] = []
    if odcs.schema_:
        for schema_obj in odcs.schema_:
            dbt_model = _to_dbt_source_table(odcs, schema_obj.name, schema_obj, adapter_type)
            source["tables"].append(dbt_model)
    return yaml.dump(dbt, indent=2, sort_keys=False, allow_unicode=True)


def _to_dbt_source_table(
    odcs: OpenDataContractStandard, model_key: str, model_value: SchemaObject, adapter_type: Optional[str]
) -> dict:
    dbt_model = {
        "name": model_key,
    }

    if model_value.description is not None:
        dbt_model["description"] = model_value.description.strip().replace("\n", " ")
    primary_key = _primary_key(model_value)
    if len(primary_key) > 1:
        dbt_model["data_tests"] = _composite_key_tests(primary_key)
    columns = _to_columns(odcs, model_value.properties or [], False, adapter_type, primary_key)
    if columns:
        dbt_model["columns"] = columns
    return dbt_model


def _to_dbt_model(
    schema_name: str, schema_object: SchemaObject, odcs: OpenDataContractStandard, adapter_type: Optional[str]
) -> dict:
    dbt_model = {
        "name": schema_name,
    }
    model_type = _to_dbt_model_type(schema_object.physicalType)

    dbt_model["config"] = {"meta": {"data_contract": odcs.id}}

    if model_type:
        dbt_model["config"]["materialized"] = model_type

    owner = _get_owner(odcs)
    if owner is not None:
        dbt_model["config"]["meta"]["owner"] = owner

    if _supports_constraints(model_type):
        dbt_model["config"]["contract"] = {"enforced": True}
    if schema_object.description is not None:
        dbt_model["description"] = schema_object.description.strip().replace("\n", " ")

    primary_key = _primary_key(schema_object)
    if len(primary_key) > 1:
        dbt_model["data_tests"] = _composite_key_tests(primary_key)

    columns = _to_columns(
        odcs, schema_object.properties or [], _supports_constraints(model_type), adapter_type, primary_key
    )
    if columns:
        dbt_model["columns"] = columns

    return dbt_model


def _primary_key(schema_object: SchemaObject) -> List[str]:
    return [prop.name for prop in schema_object.properties or [] if prop.primaryKey]


def _composite_key_tests(primary_key: List[str]) -> list:
    return [
        {
            "dbt_utils.unique_combination_of_columns": {
                "arguments": {"combination_of_columns": [_column_argument(c) for c in primary_key]}
            }
        }
    ]


def _to_dbt_model_type(model_type: Optional[str]):
    # https://docs.getdbt.com/docs/build/materializations
    # Allowed values: table, view, incremental, ephemeral, materialized view
    # Custom values also possible
    if model_type is None:
        return None
    if model_type.lower() == "table":
        return "table"
    if model_type.lower() == "view":
        return "view"
    return "table"


def _supports_constraints(model_type: Optional[str]) -> bool:
    return model_type == "table" or model_type == "incremental"


def _to_columns(
    odcs: OpenDataContractStandard,
    properties: List[SchemaProperty],
    supports_constraints: bool,
    adapter_type: Optional[str],
    primary_key_columns: Optional[list] = None,
) -> list:
    columns = []
    primary_key_columns = primary_key_columns or []
    is_single_pk = len(primary_key_columns) == 1
    for prop in properties:
        is_primary_key = prop.name in primary_key_columns
        # Only pass is_primary_key for unique constraint if it's a single-column PK
        # Composite PKs use unique_combination_of_columns at model level instead
        column = _to_column(odcs, prop, supports_constraints, adapter_type, is_primary_key, is_single_pk)
        columns.append(column)
    return columns


def _to_column(
    data_contract: OpenDataContractStandard,
    prop: SchemaProperty,
    supports_constraints: bool,
    adapter_type: Optional[str],
    is_primary_key: bool = False,
    is_single_pk: bool = False,
) -> dict:
    column = {"name": prop.name}
    # dbt writes a column name into its generic tests as it is, unless the column is quoted.
    if _is_must_quote_name(prop.name):
        column["quote"] = True
    adapter_type = adapter_type or "snowflake"
    dbt_type = convert_to_sql_type(prop, adapter_type)

    column["data_tests"] = []
    if dbt_type is not None:
        column["data_type"] = dbt_type
    if prop.description is not None:
        column["description"] = prop.description.strip().replace("\n", " ")

    # not_null / unique go into `constraints` on materializations that support them;
    # otherwise the helper below emits them as data_tests.
    if supports_constraints:
        if prop.required or is_primary_key:
            column.setdefault("constraints", []).append({"type": "not_null"})
        if prop.unique or (is_primary_key and is_single_pk):
            column.setdefault("constraints", []).append({"type": "unique"})

    # Under `config`, not top-level: dbt Fusion rejects a column's top-level `meta` and `tags`.
    meta = next((cp.value for cp in prop.customProperties or [] if cp.property == "meta"), None)
    meta = dict(meta) if isinstance(meta, dict) else {}
    if prop.classification is not None:
        meta["classification"] = prop.classification
    if meta:
        column.setdefault("config", {})["meta"] = meta
    if prop.tags:
        column.setdefault("config", {})["tags"] = list(prop.tags)

    column["data_tests"].extend(
        field_to_data_tests(
            prop,
            is_primary_key=is_primary_key,
            is_single_pk=is_single_pk,
            supports_constraints=supports_constraints,
            source_name=data_contract.id,
        )
    )

    if not column["data_tests"]:
        column.pop("data_tests")

    # TODO: all constraints
    return column
