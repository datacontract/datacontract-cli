"""Self-contained SodaCL check generator for the ``sodacl`` export format.

This module builds SodaCL YAML from an ODCS data contract. It is used **only**
by :class:`datacontract.export.sodacl_exporter.SodaExporter` and is fully
decoupled from the test/execution path (which uses the ibis engine and the
engine-neutral check IR in ``datacontract/engines/checks``). It depends only on
PyYAML and the ODCS model — it does not import or require ``soda-core``.
"""

import logging
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, time
from typing import List, Optional

import yaml
from open_data_contract_standard.model import (
    DataQuality,
    OpenDataContractStandard,
    SchemaObject,
    SchemaProperty,
    Server,
)

from datacontract.export.sql_type_converter import convert_to_sql_type
from datacontract.model.enum_values import get_enum_values
from datacontract.model.run import Check

logger = logging.getLogger(__name__)


@dataclass
class QuotingConfig:
    quote_field_name: bool = False
    quote_field_name_with_backticks: bool = False
    quote_model_name: bool = False
    quote_model_name_with_backticks: bool = False


def _escape_sql_string_values(values):
    """Escape single quotes in string values for use in SodaCL checks.

    SodaCL renders valid/invalid values directly into SQL IN clauses, so single
    quotes inside string values (e.g. "peter's") must be escaped as two single
    quotes (e.g. "peter''s") to produce valid SQL.
    """
    if values is None:
        return None
    return [v.replace("'", "''") if isinstance(v, str) else v for v in values]


def _quote_field_name(field_name: str, quoting_config: QuotingConfig) -> str:
    """Quote a field name according to the quoting configuration."""
    if field_name is None:
        return field_name
    if quoting_config.quote_field_name:
        return f'"{field_name}"'
    elif quoting_config.quote_field_name_with_backticks:
        return f"`{field_name}`"
    return field_name


def _quote_model_name(model_name: str, quoting_config: QuotingConfig) -> str:
    """Quote a model, schema, or other identifier according to the quoting configuration."""
    if quoting_config.quote_model_name:
        return f'"{model_name}"'
    elif quoting_config.quote_model_name_with_backticks:
        return f"`{model_name}`"
    return model_name


_BACKTICK_DIALECTS = {"databricks", "bigquery", "mysql", "impala", "dataframe", "kafka"}
_ANSI_QUOTING_DIALECTS = {
    "postgres",
    "redshift",
    "sqlserver",
    "mssql",
    "snowflake",
    "azure",
    "s3",
    "gcs",
    "local",
    "hana",
}

_BARE_IDENTIFIER_STRICT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_BARE_IDENTIFIER_PERMISSIVE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")

_DATABRICKS_UNSUPPORTED_TYPE_RE = re.compile(r"\bvarchar\b|\bmap\s*<", re.IGNORECASE)


def _has_unsupported_databricks_type(prop) -> bool:
    """Return True if physicalType contains varchar(n) or map at any nesting level,
    or if any nested property (recursively) has an unsupported type.

    soda-core-spark-df ≤3.5.6 cannot match these types correctly on PySpark 4.0+:
    - varchar(n): reported as a distinct VarcharType by PySpark 4.0+, not in SCHEMA_CHECK_TYPES_MAPPING
    - map: convert_to_databricks() returns None for maps nested inside structs
    Affected issues: #1245 (varchar), #1219 (map in struct)
    """
    if _DATABRICKS_UNSUPPORTED_TYPE_RE.search(prop.physicalType or ""):
        return True
    if prop.properties:
        return any(_has_unsupported_databricks_type(nested) for nested in prop.properties)
    return False


_PERMISSIVE_BARE_DIALECTS = {"postgres", "redshift", "snowflake", "oracle", "sqlserver", "mssql", "hana"}


def _quote_identifier_if_needed(identifier: str, server: Optional[Server]) -> str:
    """Quote an identifier only when the target dialect would reject it bare.

    Avoids unnecessary quoting, because quoting leads to case-sensitivity.
    """
    if identifier is None:
        return identifier
    server_type = server.type if server and server.type else None
    pattern = _BARE_IDENTIFIER_PERMISSIVE if server_type in _PERMISSIVE_BARE_DIALECTS else _BARE_IDENTIFIER_STRICT
    if pattern.match(identifier):
        return identifier
    if server_type in _BACKTICK_DIALECTS:
        return "`" + identifier.replace("`", "``") + "`"
    return '"' + identifier.replace('"', '""') + '"'


def _get_logical_type_option(prop: SchemaProperty, key: str):
    """Get a logical type option value."""
    if prop.logicalTypeOptions is None:
        return None
    return prop.logicalTypeOptions.get(key)


def _get_custom_property_value(prop: SchemaProperty, key: str) -> Optional[str]:
    """Get a custom property value."""
    if prop.customProperties is None:
        return None
    for cp in prop.customProperties:
        if cp.property == key:
            return cp.value
    return None


def _get_schema_custom_property_value(schema: SchemaObject, key: str) -> Optional[str]:
    """Get a custom property value from schema."""
    if schema.customProperties is None:
        return None
    for cp in schema.customProperties:
        if cp.property == key:
            return cp.value
    return None


def create_checks(data_contract: OpenDataContractStandard, server: Server, schema_name: str = "all") -> List[Check]:
    checks: List[Check] = []
    if data_contract.schema_ is None:
        return checks
    for schema_obj in data_contract.schema_:
        if schema_name != "all" and schema_obj.name != schema_name:
            continue
        schema_checks = to_schema_checks(schema_obj, server)
        checks.extend(schema_checks)
    checks.extend(to_servicelevel_checks(data_contract, server))
    return [check for check in checks if check is not None]


def to_schema_checks(schema_object: SchemaObject, server: Server) -> List[Check]:
    checks: List[Check] = []
    server_type = server.type if server and server.type else None
    schema_name = to_schema_name(schema_object, server_type)
    properties = schema_object.properties or []

    check_types = is_check_types(server)

    type1 = server.type if server and server.type else None
    config = QuotingConfig(
        quote_field_name=type1 in _ANSI_QUOTING_DIALECTS,
        quote_field_name_with_backticks=type1 in _BACKTICK_DIALECTS,
        quote_model_name=type1 in _ANSI_QUOTING_DIALECTS,
        quote_model_name_with_backticks=type1 in _BACKTICK_DIALECTS,
    )
    quoting_config = config

    for prop in properties:
        # ODCS: physicalName is the actual column name in the system under
        # test. to_schema_name() already prefers schema_object.physicalName at
        # the table level — mirror that at the field level so checks target the
        # real column when the logical `name` differs from the physical one.
        property_name = prop.physicalName or prop.name

        checks.append(check_property_is_present(schema_name, property_name, quoting_config, server))
        if check_types and (prop.physicalType is not None or prop.logicalType is not None):
            if server_type == "databricks" and _has_unsupported_databricks_type(prop):
                logger.warning(
                    "Skipping schema type check for column '%s': physicalType '%s' "
                    "contains varchar(n) or map, which are not reliably matched by "
                    "soda-core-spark-df ≤3.5.6 on PySpark 4.0+. "
                    "See https://github.com/datacontract/datacontract-cli/issues/1245",
                    property_name,
                    prop.physicalType,
                )
            else:
                sql_type: str = convert_to_sql_type(prop, server_type)
                if sql_type is not None:
                    checks.append(check_property_type(schema_name, property_name, sql_type, quoting_config))
        if prop.required:
            checks.append(check_property_required(schema_name, property_name, quoting_config))
        if prop.unique:
            checks.append(check_property_unique(schema_name, property_name, quoting_config))

        min_length = _get_logical_type_option(prop, "minLength")
        if min_length is not None:
            checks.append(check_property_min_length(schema_name, property_name, min_length, quoting_config))

        max_length = _get_logical_type_option(prop, "maxLength")
        if max_length is not None:
            checks.append(check_property_max_length(schema_name, property_name, max_length, quoting_config))

        minimum = _get_logical_type_option(prop, "minimum")
        maximum = _get_logical_type_option(prop, "maximum")
        exclusive_minimum = _get_logical_type_option(prop, "exclusiveMinimum")
        exclusive_maximum = _get_logical_type_option(prop, "exclusiveMaximum")

        if prop.logicalType is not None and prop.logicalType.lower() in ("date", "timestamp", "time"):
            # (option value, check type, operator matching the *failing* rows)
            temporal_bounds = [
                (minimum, "field_minimum", "<"),
                (maximum, "field_maximum", ">"),
                (exclusive_minimum, "field_exclusive_minimum", "<="),
                (exclusive_maximum, "field_exclusive_maximum", ">="),
            ]
            parse_iso = time.fromisoformat if prop.logicalType.lower() == "time" else datetime.fromisoformat
            for value, check_type, fail_operator in temporal_bounds:
                if value is None:
                    continue
                # The bound ends up in a SQL literal, so only accept ISO 8601 ("Z" isn't parsed before Python 3.11)
                text = str(value)
                try:
                    parse_iso(text[:-1] + "+00:00" if text.endswith("Z") else text)
                except ValueError:
                    logger.warning(
                        f"Skipping {check_type} check for {schema_name}.{property_name}: "
                        f"{value!r} is not an ISO 8601 {prop.logicalType.lower()}"
                    )
                    continue
                checks.append(
                    check_property_temporal_bound(
                        schema_name, property_name, check_type, fail_operator, value, quoting_config
                    )
                )
        else:
            if minimum is not None:
                checks.append(check_property_minimum(schema_name, property_name, minimum, quoting_config))
            if maximum is not None:
                checks.append(check_property_maximum(schema_name, property_name, maximum, quoting_config))
            if exclusive_minimum is not None:
                checks.append(check_property_minimum(schema_name, property_name, exclusive_minimum, quoting_config))
                checks.append(check_property_not_equal(schema_name, property_name, exclusive_minimum, quoting_config))
            if exclusive_maximum is not None:
                checks.append(check_property_maximum(schema_name, property_name, exclusive_maximum, quoting_config))
                checks.append(check_property_not_equal(schema_name, property_name, exclusive_maximum, quoting_config))

        pattern = _get_logical_type_option(prop, "pattern")
        if pattern is not None:
            checks.append(check_property_regex(schema_name, property_name, pattern, quoting_config))

        enum_values = get_enum_values(prop, include_quality_rule=False)
        if enum_values:
            checks.append(check_property_enum(schema_name, property_name, enum_values, quoting_config))

        if prop.quality is not None and len(prop.quality) > 0:
            quality_list = check_quality_list(schema_name, property_name, prop.quality, quoting_config, server)
            if (quality_list is not None) and len(quality_list) > 0:
                checks.extend(quality_list)

    if schema_object.quality is not None and len(schema_object.quality) > 0:
        physical_names = {prop.name: prop.physicalName or prop.name for prop in properties}
        quality_list = check_quality_list(
            schema_name, None, schema_object.quality, quoting_config, server, physical_names
        )
        if (quality_list is not None) and len(quality_list) > 0:
            checks.extend(quality_list)

    return checks


def checks_for(model_name: str, quoting_config: QuotingConfig, check_type: str) -> str:
    if quoting_config.quote_model_name:
        return f'checks for "{model_name}"'
    elif quoting_config.quote_model_name_with_backticks and check_type not in ["field_is_present", "field_type"]:
        return f"checks for `{model_name}`"
    return f"checks for {model_name}"


def is_check_types(server: Server) -> bool:
    if server is None:
        return True
    return server.format != "json" and server.format != "csv" and server.format != "avro"


def to_schema_name(schema_object: SchemaObject, server_type: str) -> str:
    # For Kafka, use name (not physicalName) since the Spark SQL view uses schema name
    # physicalName in Kafka represents the topic name, not the SQL view name
    if server_type == "kafka":
        return schema_object.name

    # Use physicalName if set (ODCS standard way to specify actual table name)
    if schema_object.physicalName:
        return schema_object.physicalName

    return schema_object.name


def check_property_is_present(
    model_name, field_name, quoting_config: QuotingConfig = QuotingConfig(), server: Server = None
) -> Check:
    check_type = "field_is_present"
    check_key = f"{model_name}__{field_name}__{check_type}"
    # DuckDB-backed file formats expose a sibling {model}__raw__ view (the actual model contains all columns from the contract and cannot be used to check for presence)
    uses_raw_view = (
        server is not None
        and server.type in ["local", "s3", "gcs", "azure"]
        and server.format in ["csv", "parquet", "json", "xml", "xlsx"]
    )
    target = f"{model_name}__raw__" if uses_raw_view else model_name
    sodacl_check_dict = {
        checks_for(target, quoting_config, check_type): [
            {
                "schema": {
                    "name": check_key,
                    "fail": {
                        "when required column missing": [field_name],
                    },
                }
            }
        ]
    }
    return Check(
        id=str(uuid.uuid4()),
        key=check_key,
        category="schema",
        type=check_type,
        name=f"Check that field '{field_name}' is present",
        model=model_name,
        field=field_name,
        engine="soda",
        language="sodacl",
        implementation=yaml.dump(sodacl_check_dict),
    )


def check_property_type(
    model_name: str, field_name: str, expected_type: str, quoting_config: QuotingConfig = QuotingConfig()
):
    if expected_type is None:
        logger.warning(f"Cannot build type check for {model_name}.{field_name}: expected_type is None.")
        return None
    check_type = "field_type"
    check_key = f"{model_name}__{field_name}__{check_type}"
    sodacl_check_dict = {
        checks_for(model_name, quoting_config, check_type): [
            {
                "schema": {
                    "name": check_key,
                    "fail": {
                        "when wrong column type": {
                            field_name: expected_type,
                        },
                    },
                }
            }
        ]
    }
    return Check(
        id=str(uuid.uuid4()),
        key=check_key,
        category="schema",
        type=check_type,
        name=f"Check that field {field_name} has type {expected_type}",
        model=model_name,
        field=field_name,
        engine="soda",
        language="sodacl",
        implementation=yaml.dump(sodacl_check_dict),
    )


def check_property_required(model_name: str, field_name: str, quoting_config: QuotingConfig = QuotingConfig()):
    field_name_for_soda = _quote_field_name(field_name, quoting_config)

    check_type = "field_required"
    check_key = f"{model_name}__{field_name}__{check_type}"
    sodacl_check_dict = {
        checks_for(model_name, quoting_config, check_type): [
            {
                f"missing_count({field_name_for_soda}) = 0": {
                    "name": check_key,
                },
            }
        ],
    }
    return Check(
        id=str(uuid.uuid4()),
        key=check_key,
        category="schema",
        type=check_type,
        name=f"Check that field {field_name} has no missing values",
        model=model_name,
        field=field_name,
        engine="soda",
        language="sodacl",
        implementation=yaml.dump(sodacl_check_dict),
    )


def check_property_unique(model_name: str, field_name: str, quoting_config: QuotingConfig = QuotingConfig()):
    field_name_for_soda = _quote_field_name(field_name, quoting_config)

    check_type = "field_unique"
    check_key = f"{model_name}__{field_name}__{check_type}"
    sodacl_check_dict = {
        checks_for(model_name, quoting_config, check_type): [
            {
                f"duplicate_count({field_name_for_soda}) = 0": {
                    "name": check_key,
                },
            }
        ],
    }
    return Check(
        id=str(uuid.uuid4()),
        key=check_key,
        category="schema",
        type=check_type,
        name=f"Check that unique field {field_name} has no duplicate values",
        model=model_name,
        field=field_name,
        engine="soda",
        language="sodacl",
        implementation=yaml.dump(sodacl_check_dict),
    )


def check_property_min_length(
    model_name: str, field_name: str, min_length: int, quoting_config: QuotingConfig = QuotingConfig()
):
    field_name_for_soda = _quote_field_name(field_name, quoting_config)

    check_type = "field_min_length"
    check_key = f"{model_name}__{field_name}__{check_type}"
    sodacl_check_dict = {
        checks_for(model_name, quoting_config, check_type): [
            {
                f"invalid_count({field_name_for_soda}) = 0": {
                    "name": check_key,
                    "valid min length": min_length,
                },
            }
        ]
    }
    return Check(
        id=str(uuid.uuid4()),
        key=check_key,
        category="schema",
        type=check_type,
        name=f"Check that field {field_name} has a min length of {min_length}",
        model=model_name,
        field=field_name,
        engine="soda",
        language="sodacl",
        implementation=yaml.dump(sodacl_check_dict),
    )


def check_property_max_length(
    model_name: str, field_name: str, max_length: int, quoting_config: QuotingConfig = QuotingConfig()
):
    field_name_for_soda = _quote_field_name(field_name, quoting_config)

    check_type = "field_max_length"
    check_key = f"{model_name}__{field_name}__{check_type}"
    sodacl_check_dict = {
        checks_for(model_name, quoting_config, check_type): [
            {
                f"invalid_count({field_name_for_soda}) = 0": {
                    "name": check_key,
                    "valid max length": max_length,
                },
            }
        ],
    }
    return Check(
        id=str(uuid.uuid4()),
        key=check_key,
        category="schema",
        type=check_type,
        name=f"Check that field {field_name} has a max length of {max_length}",
        model=model_name,
        field=field_name,
        engine="soda",
        language="sodacl",
        implementation=yaml.dump(sodacl_check_dict),
    )


def check_property_minimum(
    model_name: str, field_name: str, minimum: int, quoting_config: QuotingConfig = QuotingConfig()
):
    field_name_for_soda = _quote_field_name(field_name, quoting_config)

    check_type = "field_minimum"
    check_key = f"{model_name}__{field_name}__{check_type}"
    sodacl_check_dict = {
        checks_for(model_name, quoting_config, check_type): [
            {
                f"invalid_count({field_name_for_soda}) = 0": {
                    "name": check_key,
                    "valid min": minimum,
                },
            }
        ],
    }
    return Check(
        id=str(uuid.uuid4()),
        key=check_key,
        category="schema",
        type=check_type,
        name=f"Check that field {field_name} has a minimum of {minimum}",
        model=model_name,
        field=field_name,
        engine="soda",
        language="sodacl",
        implementation=yaml.dump(sodacl_check_dict),
    )


def check_property_maximum(
    model_name: str, field_name: str, maximum: int, quoting_config: QuotingConfig = QuotingConfig()
):
    field_name_for_soda = _quote_field_name(field_name, quoting_config)

    check_type = "field_maximum"
    check_key = f"{model_name}__{field_name}__{check_type}"
    sodacl_check_dict = {
        checks_for(model_name, quoting_config, check_type): [
            {
                f"invalid_count({field_name_for_soda}) = 0": {
                    "name": check_key,
                    "valid max": maximum,
                },
            }
        ],
    }
    return Check(
        id=str(uuid.uuid4()),
        key=check_key,
        category="schema",
        type=check_type,
        name=f"Check that field {field_name} has a maximum of {maximum}",
        model=model_name,
        field=field_name,
        engine="soda",
        language="sodacl",
        implementation=yaml.dump(sodacl_check_dict),
    )


def check_property_temporal_bound(
    model_name: str,
    field_name: str,
    check_type: str,
    fail_operator: str,
    value,
    quoting_config: QuotingConfig = QuotingConfig(),
):
    """Failed-rows bound check, since soda-core casts ``valid min``/``valid max`` to float."""
    field_name_for_soda = _quote_field_name(field_name, quoting_config)

    check_key = f"{model_name}__{field_name}__{check_type}"
    sodacl_check_dict = {
        checks_for(model_name, quoting_config, check_type): [
            {
                "failed rows": {
                    "name": check_key,
                    "fail condition": f"{field_name_for_soda} {fail_operator} '{value}'",
                },
            }
        ],
    }
    return Check(
        id=str(uuid.uuid4()),
        key=check_key,
        category="schema",
        type=check_type,
        name=f"Check that no value of field {field_name} is {fail_operator} {value}",
        model=model_name,
        field=field_name,
        engine="soda",
        language="sodacl",
        implementation=yaml.dump(sodacl_check_dict),
    )


def check_property_not_equal(
    model_name: str, field_name: str, value: int, quoting_config: QuotingConfig = QuotingConfig()
):
    field_name_for_soda = _quote_field_name(field_name, quoting_config)

    check_type = "field_not_equal"
    check_key = f"{model_name}__{field_name}__{check_type}"
    sodacl_check_dict = {
        checks_for(model_name, quoting_config, check_type): [
            {
                f"invalid_count({field_name_for_soda}) = 0": {
                    "name": check_key,
                    "invalid values": _escape_sql_string_values([value]),
                },
            }
        ],
    }
    return Check(
        id=str(uuid.uuid4()),
        key=check_key,
        category="schema",
        type=check_type,
        name=f"Check that field {field_name} is not equal to {value}",
        model=model_name,
        field=field_name,
        engine="soda",
        language="sodacl",
        implementation=yaml.dump(sodacl_check_dict),
    )


def check_property_enum(model_name: str, field_name: str, enum: list, quoting_config: QuotingConfig = QuotingConfig()):
    field_name_for_soda = _quote_field_name(field_name, quoting_config)

    check_type = "field_enum"
    check_key = f"{model_name}__{field_name}__{check_type}"
    sodacl_check_dict = {
        checks_for(model_name, quoting_config, check_type): [
            {
                f"invalid_count({field_name_for_soda}) = 0": {
                    "name": check_key,
                    "valid values": _escape_sql_string_values(enum),
                },
            }
        ],
    }
    return Check(
        id=str(uuid.uuid4()),
        key=check_key,
        category="schema",
        type=check_type,
        name=f"Check that field {field_name} only contains enum values {enum}",
        model=model_name,
        field=field_name,
        engine="soda",
        language="sodacl",
        implementation=yaml.dump(sodacl_check_dict),
    )


def check_property_regex(
    model_name: str, field_name: str, pattern: str, quoting_config: QuotingConfig = QuotingConfig()
):
    field_name_for_soda = _quote_field_name(field_name, quoting_config)

    check_type = "field_regex"
    check_key = f"{model_name}__{field_name}__{check_type}"
    sodacl_check_dict = {
        checks_for(model_name, quoting_config, check_type): [
            {
                f"invalid_count({field_name_for_soda}) = 0": {
                    "name": check_key,
                    "valid regex": pattern,
                },
            }
        ],
    }
    return Check(
        id=str(uuid.uuid4()),
        key=check_key,
        category="schema",
        type=check_type,
        name=f"Check that field {field_name} matches regex pattern {pattern}",
        model=model_name,
        field=field_name,
        engine="soda",
        language="sodacl",
        implementation=yaml.dump(sodacl_check_dict),
    )


def check_row_count(model_name: str, threshold: str, quoting_config: QuotingConfig = QuotingConfig()):
    check_type = "row_count"
    check_key = f"{model_name}__{check_type}"
    sodacl_check_dict = {
        checks_for(model_name, quoting_config, check_type): [
            {
                f"row_count {threshold}": {"name": check_key},
            }
        ],
    }
    return Check(
        id=str(uuid.uuid4()),
        key=check_key,
        category="quality",
        type=check_type,
        name=f"Check that model {model_name} has row_count {threshold}",
        model=model_name,
        field=None,
        engine="soda",
        language="sodacl",
        implementation=yaml.dump(sodacl_check_dict),
    )


def check_model_duplicate_values(
    model_name: str, cols: list[str], threshold: str, quoting_config: QuotingConfig = QuotingConfig()
):
    check_type = "model_duplicate_values"
    check_key = f"{model_name}__{check_type}"
    col_joined = ", ".join(_quote_field_name(col, quoting_config) for col in cols)
    sodacl_check_dict = {
        checks_for(model_name, quoting_config, check_type): [
            {
                f"duplicate_count({col_joined}) {threshold}": {"name": check_key},
            }
        ],
    }
    return Check(
        id=str(uuid.uuid4()),
        key=check_key,
        category="quality",
        type=check_type,
        name=f"Check that model {model_name} has duplicate_count {threshold} for columns {col_joined}",
        model=model_name,
        field=None,
        engine="soda",
        language="sodacl",
        implementation=yaml.dump(sodacl_check_dict),
    )


def check_property_duplicate_values(
    model_name: str, field_name: str, threshold: str, quoting_config: QuotingConfig = QuotingConfig()
):
    field_name_for_soda = _quote_field_name(field_name, quoting_config)

    check_type = "field_duplicate_values"
    check_key = f"{model_name}__{field_name}__{check_type}"
    sodacl_check_dict = {
        checks_for(model_name, quoting_config, check_type): [
            {
                f"duplicate_count({field_name_for_soda}) {threshold}": {
                    "name": check_key,
                },
            }
        ],
    }
    return Check(
        id=str(uuid.uuid4()),
        key=check_key,
        category="quality",
        type=check_type,
        name=f"Check that field {field_name} has duplicate_count {threshold}",
        model=model_name,
        field=field_name,
        engine="soda",
        language="sodacl",
        implementation=yaml.dump(sodacl_check_dict),
    )


def check_property_null_values(
    model_name: str, field_name: str, threshold: str, quoting_config: QuotingConfig = QuotingConfig()
):
    field_name_for_soda = _quote_field_name(field_name, quoting_config)

    check_type = "field_null_values"
    check_key = f"{model_name}__{field_name}__{check_type}"
    sodacl_check_dict = {
        checks_for(model_name, quoting_config, check_type): [
            {
                f"missing_count({field_name_for_soda}) {threshold}": {
                    "name": check_key,
                },
            }
        ],
    }
    return Check(
        id=str(uuid.uuid4()),
        key=check_key,
        category="quality",
        type=check_type,
        name=f"Check that field {field_name} has missing_count {threshold}",
        model=model_name,
        field=field_name,
        engine="soda",
        language="sodacl",
        implementation=yaml.dump(sodacl_check_dict),
    )


def check_property_invalid_values(
    model_name: str,
    field_name: str,
    threshold: str,
    valid_values: list = None,
    quoting_config: QuotingConfig = QuotingConfig(),
):
    field_name_for_soda = _quote_field_name(field_name, quoting_config)

    check_type = "field_invalid_values"
    check_key = f"{model_name}__{field_name}__{check_type}"

    sodacl_check_config = {
        "name": check_key,
    }

    if valid_values is not None:
        sodacl_check_config["valid values"] = _escape_sql_string_values(valid_values)

    sodacl_check_dict = {
        checks_for(model_name, quoting_config, check_type): [
            {
                f"invalid_count({field_name_for_soda}) {threshold}": sodacl_check_config,
            }
        ],
    }
    return Check(
        id=str(uuid.uuid4()),
        key=check_key,
        category="quality",
        type=check_type,
        name=f"Check that field {field_name} has invalid_count {threshold}",
        model=model_name,
        field=field_name,
        engine="soda",
        language="sodacl",
        implementation=yaml.dump(sodacl_check_dict),
    )


def check_property_missing_values(
    model_name: str,
    field_name: str,
    threshold: str,
    missing_values: list = None,
    quoting_config: QuotingConfig = QuotingConfig(),
):
    field_name_for_soda = _quote_field_name(field_name, quoting_config)

    check_type = "field_missing_values"
    check_key = f"{model_name}__{field_name}__{check_type}"

    sodacl_check_config = {
        "name": check_key,
    }

    if missing_values is not None:
        filtered_missing_values = [v for v in missing_values if v is not None]
        if filtered_missing_values:
            sodacl_check_config["missing values"] = _escape_sql_string_values(filtered_missing_values)

    sodacl_check_dict = {
        checks_for(model_name, quoting_config, check_type): [
            {
                f"missing_count({field_name_for_soda}) {threshold}": sodacl_check_config,
            }
        ],
    }
    return Check(
        id=str(uuid.uuid4()),
        key=check_key,
        category="quality",
        type=check_type,
        name=f"Check that field {field_name} has missing_count {threshold}",
        model=model_name,
        field=field_name,
        engine="soda",
        language="sodacl",
        implementation=yaml.dump(sodacl_check_dict),
    )


def check_quality_list(
    schema_name,
    property_name,
    quality_list: List[DataQuality],
    quoting_config: QuotingConfig = QuotingConfig(),
    server: Server = None,
    physical_names: Optional[dict[str, str]] = None,
) -> List[Check]:
    checks: List[Check] = []

    count = 0
    for quality in quality_list:
        if quality.type == "custom" and quality.engine == "soda" and quality.implementation:
            # Custom SodaCL quality check with raw implementation
            check_key = f"{schema_name}__quality_custom_{count}"
            check_type = "quality_custom_soda"
            checks.append(
                Check(
                    id=str(uuid.uuid4()),
                    key=check_key,
                    category="quality",
                    type=check_type,
                    name=quality.description if quality.description is not None else "Custom SodaCL Check",
                    model=schema_name,
                    field=property_name,
                    engine="soda",
                    language="sodacl",
                    implementation=quality.implementation,
                )
            )
        elif quality.type == "sql":
            if property_name is None:
                check_key = f"{schema_name}__quality_sql_{count}"
                check_type = "model_quality_sql"
            else:
                check_key = f"{schema_name}__{property_name}__quality_sql_{count}"
                check_type = "field_quality_sql"
            thresholds = to_sodacl_thresholds(quality)
            query = prepare_query(quality, schema_name, property_name, quoting_config, server)
            if query is None:
                logger.warning(f"Quality check {check_key} has no query")
                continue
            if not thresholds:
                logger.warning(f"Quality check {check_key} has no valid threshold")
                continue

            if quoting_config.quote_model_name:
                model_name_for_soda = f'"{schema_name}"'
            else:
                model_name_for_soda = schema_name
            sodacl_check_dict = {
                f"checks for {model_name_for_soda}": [
                    {
                        f"{check_key} {threshold}": {
                            f"{check_key} query": query,
                            "name": check_key,
                        },
                    }
                    for threshold in thresholds
                ]
            }
            checks.append(
                Check(
                    id=str(uuid.uuid4()),
                    key=check_key,
                    category="quality",
                    type=check_type,
                    name=quality.description if quality.description is not None else "Quality Check",
                    model=schema_name,
                    field=property_name,
                    engine="soda",
                    language="sodacl",
                    implementation=yaml.dump(sodacl_check_dict),
                )
            )
        elif quality.metric is not None:
            thresholds = to_sodacl_thresholds(quality)

            if not thresholds:
                logger.warning(f"Quality metric {quality.metric} has no valid threshold")
                continue

            for threshold in thresholds:
                if quality.metric == "rowCount":
                    checks.append(check_row_count(schema_name, threshold, quoting_config))
                elif quality.metric == "duplicateValues":
                    if property_name is None:
                        columns = [(physical_names or {}).get(c, c) for c in quality.arguments.get("properties")]
                        checks.append(check_model_duplicate_values(schema_name, columns, threshold, quoting_config))
                    else:
                        checks.append(
                            check_property_duplicate_values(schema_name, property_name, threshold, quoting_config)
                        )
                elif quality.metric == "nullValues":
                    if property_name is not None:
                        checks.append(check_property_null_values(schema_name, property_name, threshold, quoting_config))
                    else:
                        logger.warning("Quality check nullValues is only supported at field level")
                elif quality.metric == "invalidValues":
                    if property_name is not None:
                        valid_values = quality.arguments.get("validValues") if quality.arguments else None
                        valid_values = [value for value in valid_values or [] if value is not None] or None
                        checks.append(
                            check_property_invalid_values(
                                schema_name, property_name, threshold, valid_values, quoting_config
                            )
                        )
                    else:
                        logger.warning("Quality check invalidValues is only supported at field level")
                elif quality.metric == "missingValues":
                    if property_name is not None:
                        missing_values = quality.arguments.get("missingValues") if quality.arguments else None
                        checks.append(
                            check_property_missing_values(
                                schema_name, property_name, threshold, missing_values, quoting_config
                            )
                        )
                    else:
                        logger.warning("Quality check missingValues is only supported at field level")
                else:
                    logger.warning(f"Quality check {quality.metric} is not yet supported")

        count += 1

    return checks


def prepare_query(
    quality: DataQuality,
    model_name: str,
    field_name: str = None,
    quoting_config: QuotingConfig = QuotingConfig(),
    server: Server = None,
) -> str | None:
    if quality.query is None:
        return None
    if quality.query == "":
        return None

    query = quality.query

    field_name_for_soda = _quote_field_name(field_name, quoting_config)

    model_name_for_soda = _quote_model_name(model_name, quoting_config)

    query = re.sub(r'["\']?\$?\{model}["\']?', model_name_for_soda, query)
    query = re.sub(r'["\']?\$?\{table}["\']?', model_name_for_soda, query)
    query = re.sub(r'["\']?\$?\{object}["\']?', model_name_for_soda, query)

    if server and server.schema_:
        query = re.sub(r'["\']?\$?\{schema}["\']?', _quote_model_name(server.schema_, quoting_config), query)
    else:
        query = re.sub(r'["\']?\$?\{schema}["\']?', model_name_for_soda, query)

    for placeholder in ("dataset", "project", "catalog", "database"):
        value = getattr(server, placeholder, None) if server else None
        replacement = _quote_model_name(value, quoting_config) if value else model_name_for_soda
        query = re.sub(rf'["\']?\$?\{{{placeholder}}}["\']?', replacement, query)

    if field_name is not None:
        query = re.sub(r'["\']?\$?\{field}["\']?', field_name_for_soda, query)
        query = re.sub(r'["\']?\$?\{column}["\']?', field_name_for_soda, query)
        query = re.sub(r'["\']?\$?\{property}["\']?', field_name_for_soda, query)

    return query


def to_sodacl_thresholds(quality: DataQuality) -> List[str]:
    """One SodaCL threshold per operator, as a SodaCL check takes only one."""
    thresholds = [
        f"{symbol} {value}"
        for symbol, value in (
            ("=", quality.mustBe),
            ("!=", quality.mustNotBe),
            (">", quality.mustBeGreaterThan),
            (">=", quality.mustBeGreaterOrEqualTo),
            ("<", quality.mustBeLessThan),
            ("<=", quality.mustBeLessOrEqualTo),
        )
        if value is not None
    ]
    if quality.mustBeBetween is not None:
        if len(quality.mustBeBetween) != 2:
            logger.warning(
                f"Quality check has invalid mustBeBetween, must have exactly 2 integers in an array: {quality.mustBeBetween}"
            )
            return []
        thresholds.append(f"between {quality.mustBeBetween[0]} and {quality.mustBeBetween[1]}")
    if quality.mustNotBeBetween is not None:
        if len(quality.mustNotBeBetween) != 2:
            logger.warning(
                f"Quality check has invalid mustNotBeBetween, must have exactly 2 integers in an array: {quality.mustNotBeBetween}"
            )
            return []
        thresholds.append(f"not between {quality.mustNotBeBetween[0]} and {quality.mustNotBeBetween[1]}")
    return thresholds


def _get_schema_by_name(data_contract: OpenDataContractStandard, name: str) -> Optional[SchemaObject]:
    """Get a schema object by name from the data contract."""
    if data_contract.schema_ is None:
        return None
    return next((s for s in data_contract.schema_ if s.name == name), None)


def _resolve_physical_names(schema_object: SchemaObject, field_name: str, server: Optional[Server]) -> tuple[str, str]:
    """The (dataset, column) a servicelevel check must scan, in warehouse terms."""
    server_type = server.type if server and server.type else None
    prop = next((p for p in schema_object.properties or [] if p.name == field_name), None)
    if prop is not None and prop.physicalName:
        field_name = prop.physicalName
    return to_schema_name(schema_object, server_type), field_name


def to_servicelevel_checks(data_contract: OpenDataContractStandard, server: Optional[Server] = None) -> List[Check]:
    checks: List[Check] = []
    if data_contract.slaProperties is None:
        return checks

    for sla in data_contract.slaProperties:
        if sla.property == "freshness":
            check = to_sla_freshness_check(data_contract, sla, server)
            if check is not None:
                checks.append(check)
        elif sla.property == "retention":
            check = to_servicelevel_retention_check(data_contract, sla, server)
            if check is not None:
                checks.append(check)

    return checks


def to_sla_freshness_check(
    data_contract: OpenDataContractStandard, sla, server: Optional[Server] = None
) -> Check | None:
    """Create a freshness check from an ODCS latency SLA property."""
    if sla.element is None:
        logger.info("slaProperties.latency.element is not defined, skipping freshness check")
        return None

    if sla.value is None:
        logger.info("slaProperties.latency.value is not defined, skipping freshness check")
        return None

    # Parse element to get model and field (e.g., "my_table.field_three")
    element = sla.element
    if "." not in element:
        logger.info("slaProperties.latency.element is not fully qualified (model.field), skipping freshness check")
        return None

    if element.count(".") > 1:
        logger.info("slaProperties.latency.element contains multiple dots, which is currently not supported")
        return None

    model_name = element.split(".")[0]
    field_name = element.split(".")[1]

    # Verify the model exists
    schema = _get_schema_by_name(data_contract, model_name)
    if schema is None:
        logger.info(f"Model {model_name} not found in schema, skipping freshness check")
        return None
    model_name, field_name = _resolve_physical_names(schema, field_name, server)

    # Build threshold from value and unit
    unit = sla.unit.lower() if sla.unit else "d"
    value = sla.value

    # Normalize unit to soda format (d, h, m)
    if unit in ["d", "day", "days"]:
        threshold = f"{value}d"
    elif unit in ["h", "hr", "hour", "hours"]:
        threshold = f"{value}h"
    elif unit in ["m", "min", "minute", "minutes"]:
        threshold = f"{value}m"
    else:
        logger.info(f"Unsupported unit {unit} for freshness check, must be days, hours, or minutes")
        return None

    check_type = "servicelevel_freshness"
    check_key = f"{model_name}__{field_name}__{check_type}"
    quoted_field = _quote_identifier_if_needed(field_name, server)
    sodacl_check_dict = {
        f"checks for {model_name}": [
            {
                f"freshness({quoted_field}) < {threshold}": {
                    "name": check_key,
                },
            }
        ],
    }
    return Check(
        id=str(uuid.uuid4()),
        key=check_key,
        category="servicelevel",
        type=check_type,
        name=f"Freshness of {model_name}.{field_name} < {threshold}",
        model=model_name,
        field=field_name,
        engine="soda",
        language="sodacl",
        implementation=yaml.dump(sodacl_check_dict),
    )


def to_servicelevel_retention_check(
    data_contract: OpenDataContractStandard, sla, server: Optional[Server] = None
) -> Check | None:
    """Create a retention check from an ODCS retention SLA property."""
    if sla.element is None:
        logger.info("slaProperties.retention.element is not defined, skipping retention check")
        return None

    if sla.value is None:
        logger.info("slaProperties.retention.value is not defined, skipping retention check")
        return None

    # Parse element to get model and field (e.g., "orders.processed_timestamp")
    element = sla.element
    if "." not in element:
        logger.info("slaProperties.retention.element is not fully qualified (model.field), skipping retention check")
        return None

    if element.count(".") > 1:
        logger.info("slaProperties.retention.element contains multiple dots, which is currently not supported")
        return None

    model_name = element.split(".")[0]
    field_name = element.split(".")[1]

    # Verify the model exists
    schema = _get_schema_by_name(data_contract, model_name)
    if schema is None:
        logger.info(f"Model {model_name} not found in schema, skipping retention check")
        return None
    model_name, field_name = _resolve_physical_names(schema, field_name, server)

    # Convert retention value to seconds
    # Supports both numeric value + unit (ODCS style: value=3, unit=y)
    # and ISO 8601 duration strings (e.g., "P1Y")
    seconds = _retention_value_to_seconds(sla.value, sla.unit)
    if seconds is None:
        logger.info(f"Could not parse retention period (value={sla.value}, unit={sla.unit}), skipping retention check")
        return None

    check_type = "servicelevel_retention"
    check_key = f"{model_name}__{field_name}__{check_type}"
    quoted_field = _quote_identifier_if_needed(field_name, server)
    sodacl_check_dict = {
        f"checks for {model_name}": [
            {
                f"{model_name}_servicelevel_retention < {seconds}": {
                    "name": check_key,
                    f"{model_name}_servicelevel_retention expression": f"TIMESTAMPDIFF(SECOND, MIN({quoted_field}), CURRENT_TIMESTAMP)",
                },
            }
        ],
    }
    return Check(
        id=str(uuid.uuid4()),
        key=check_key,
        category="servicelevel",
        type=check_type,
        name=f"Retention of {model_name}.{field_name} < {seconds}s",
        model=model_name,
        field=field_name,
        engine="soda",
        language="sodacl",
        implementation=yaml.dump(sodacl_check_dict),
    )


def _retention_value_to_seconds(value, unit: str | None) -> int | None:
    """Convert a retention value to seconds.

    Supports:
    - Numeric value with unit (ODCS style): value=3, unit="y"
    - ISO 8601 duration string: value="P1Y"
    """
    if value is None:
        return None

    # If value is numeric, use the unit to convert to seconds
    if isinstance(value, (int, float)):
        numeric_value = int(value)
        unit_lower = unit.lower() if unit else "d"
        if unit_lower in ("y", "yr", "year", "years"):
            return numeric_value * 365 * 24 * 60 * 60
        elif unit_lower in ("m", "mo", "month", "months"):
            return numeric_value * 30 * 24 * 60 * 60
        elif unit_lower in ("d", "day", "days"):
            return numeric_value * 24 * 60 * 60
        elif unit_lower in ("h", "hr", "hour", "hours"):
            return numeric_value * 60 * 60
        elif unit_lower in ("min", "minute", "minutes"):
            return numeric_value * 60
        elif unit_lower in ("s", "sec", "second", "seconds"):
            return numeric_value
        else:
            logger.info(f"Unsupported retention unit: {unit}")
            return None

    # If value is a string, try ISO 8601 parsing
    if isinstance(value, str):
        return _parse_iso8601_to_seconds(value)

    return None


def _parse_iso8601_to_seconds(duration: str) -> int | None:
    """Parse ISO 8601 duration to seconds."""
    if not duration:
        return None

    duration = duration.upper()

    # Simple patterns: P1Y, P1M, P1D, PT1H, PT1M, PT1S
    # For simplicity, we support only single unit durations
    import re

    # Year
    match = re.match(r"P(\d+)Y", duration)
    if match:
        return int(match.group(1)) * 365 * 24 * 60 * 60

    # Month (approximate as 30 days)
    match = re.match(r"P(\d+)M", duration)
    if match:
        return int(match.group(1)) * 30 * 24 * 60 * 60

    # Day
    match = re.match(r"P(\d+)D", duration)
    if match:
        return int(match.group(1)) * 24 * 60 * 60

    # Hour
    match = re.match(r"PT(\d+)H", duration)
    if match:
        return int(match.group(1)) * 60 * 60

    # Minute
    match = re.match(r"PT(\d+)M", duration)
    if match:
        return int(match.group(1)) * 60

    # Second
    match = re.match(r"PT(\d+)S", duration)
    if match:
        return int(match.group(1))

    return None
