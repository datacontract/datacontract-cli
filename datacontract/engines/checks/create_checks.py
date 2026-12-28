"""Build the engine-neutral check IR from an ODCS data contract.

This is the test-path counterpart to the SodaCL builder in
``datacontract/export/sodacl_check_builder.py``: same enumeration of schema,
quality and service-level checks, same stable ``key``/``type`` strings, but it
emits :class:`CheckSpec` objects (consumed by the ibis engine) instead of SodaCL
YAML. The two paths share no code so the export format stays fully isolated.
"""

from __future__ import annotations

import logging
import re
from typing import List, Mapping, Optional

import yaml
from open_data_contract_standard.model import (
    DataQuality,
    OpenDataContractStandard,
    SchemaObject,
    SchemaProperty,
    Server,
)
from sqlglot import Dialect, exp

from datacontract.config.variables import VariableError, contains_variables, resolve_variables
from datacontract.engines.checks.check_spec import (
    METADATA_METRICS,
    CheckSpec,
    Comparison,
    Hop,
    MetricType,
    Op,
    Threshold,
    path_text,
)
from datacontract.engines.checks.custom_quality_check import (
    COLUMN_PLACEHOLDERS,
    ENGINE,
    CustomQualityChecks,
    CustomQualityCheckUnusable,
    Instance,
    instantiate,
    placeholder_pattern,
    sql_literal,
)
from datacontract.engines.checks.dimensions import default_dimension
from datacontract.engines.checks.sql_guard import dialect_for_server_type, refusal_reason, sqlglot_dialect_by_name
from datacontract.engines.checks.type_normalize import normalize_type_name
from datacontract.engines.ibis.native_type import supports_native_type_introspection
from datacontract.export.duckdb_type_converter import convert_to_duckdb_csv_type
from datacontract.model.enum_values import get_enum_values
from datacontract.model.map_type import get_map_key, get_map_value
from datacontract.model.odcs import is_closed_schema, is_table_valued_function
from datacontract.model.server import get_server_type

logger = logging.getLogger(__name__)

_FILE_SERVER_TYPES = {"local", "s3", "gcs", "azure"}
_NESTED_CHECK_SERVER_TYPES = {
    "dataframe",
    "databricks",
    "dremio",
    "duckdb",
    "iceberg",
    "kafka",
    "trino",
    "athena",
    "snowflake",
} | _FILE_SERVER_TYPES


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _get_logical_type_option(prop: SchemaProperty, key: str):
    if prop.logicalTypeOptions is None:
        return None
    return prop.logicalTypeOptions.get(key)


def is_check_types(server: Optional[Server]) -> bool:
    """Type checks only make sense where the data source carries real types."""
    if server is None:
        return True
    return server.format not in ("json", "csv", "avro", "xml", "xlsx")


def to_schema_name(schema_object: SchemaObject, server_type: Optional[str]) -> str:
    # Kafka messages are loaded into a table named after the schema object (the logical
    # name), not after the topic the physicalName holds. Iceberg likewise scans
    # the physical table into an Arrow view registered under the logical name.
    if server_type in {"kafka", "iceberg"}:
        return schema_object.name
    if schema_object.physicalName:
        return schema_object.physicalName
    return schema_object.name


def quality_definition_yaml(quality: DataQuality) -> str:
    """The quality rule as YAML, as the CLI parsed it: ODCS keys the model does not
    know are dropped, and comments with them."""
    return yaml.safe_dump(quality.model_dump(exclude_none=True), sort_keys=False)


def _property_type(prop: SchemaProperty) -> str:
    return normalize_type_name(prop.physicalType or prop.logicalType or _implied_type(prop))


def _implied_type(prop: SchemaProperty) -> str | None:
    """The type a property that declares none implies by its ``properties``, ``items`` or ``map`` block."""
    if prop.logicalType or prop.physicalType:
        return None
    implied = [
        kind for kind, declared in (("object", prop.properties), ("array", prop.items), ("map", prop.map)) if declared
    ]
    return implied[0] if len(implied) == 1 else None


def _iter_property_paths(
    properties: list[SchemaProperty] | None,
    steps: tuple[str | Hop, ...] = (),
    tags: tuple[str, ...] = (),
):
    """Yield ``(field, path, property, nested, tags)`` for every property, descending into objects, array items and
    maps.

    ``field`` is the property's name as text, ``path`` the steps it is made of, and ``tags`` the ODCS tags of the
    property and of the properties it sits in.
    """
    for prop in properties or []:
        path = (*steps, prop.physicalName or prop.name)
        prop_tags = (*tags, *(prop.tags or []))
        yield path_text(path), path, prop, bool(steps), prop_tags
        yield from _iter_nested_paths(prop, path, prop_tags)


def _iter_nested_paths(prop: SchemaProperty, path: tuple[str | Hop, ...], tags: tuple[str, ...]):
    prop_type = _property_type(prop)
    if prop_type == "array" and prop.items is not None:
        # The executor turns the array hop into a predicate over the elements
        # instead of a column lookup.
        items = prop.items
        items_path = (*path, Hop.ITEMS)
        items_tags = (*tags, *(items.tags or []))
        if items.logicalType or items.physicalType or items.properties or _constrains_values(items):
            yield path_text(items_path), items_path, items, True, items_tags
        yield from _iter_nested_paths(items, items_path, items_tags)
    elif prop_type == "map":
        for hop, definition in ((Hop.KEY, get_map_key(prop)), (Hop.VALUE, get_map_value(prop))):
            if definition is not None:
                hop_path = (*path, hop)
                hop_tags = (*tags, *(definition.tags or []))
                yield path_text(hop_path), hop_path, definition, True, hop_tags
                yield from _iter_nested_paths(definition, hop_path, hop_tags)
    elif prop.properties and prop_type in ("object", None):
        yield from _iter_property_paths(prop.properties, path, tags)


def _constrains_values(prop: SchemaProperty) -> bool:
    return bool(prop.logicalTypeOptions or prop.enum or prop.required or prop.unique or prop.quality)


def nested_not_run_reason(server_type: Optional[str]) -> str:
    return f"Checks on nested properties are not supported on {server_type} servers."


_PERCENT_UNITS = {"percent", "percentage", "%"}


def is_percent_unit(quality: DataQuality) -> bool:
    """True when the quality threshold is expressed as a percentage of rows.

    ODCS carries this on ``quality.unit`` (e.g. ``unit: percent``). The default
    (rows / absolute count) returns False.
    """
    unit = getattr(quality, "unit", None)
    return unit is not None and str(unit).strip().lower() in _PERCENT_UNITS


def to_threshold(quality: DataQuality) -> Optional[Threshold]:
    comparisons = [
        Comparison(op, value)
        for op, value in (
            (Op.EQ, quality.mustBe),
            (Op.NE, quality.mustNotBe),
            (Op.GT, quality.mustBeGreaterThan),
            (Op.GE, quality.mustBeGreaterOrEqualTo),
            (Op.LT, quality.mustBeLessThan),
            (Op.LE, quality.mustBeLessOrEqualTo),
        )
        if value is not None
    ]
    if quality.mustBeBetween is not None:
        if len(quality.mustBeBetween) != 2:
            logger.warning(f"Quality check has invalid mustBeBetween (need 2 values): {quality.mustBeBetween}")
            return None
        comparisons.append(Comparison(Op.BETWEEN, quality.mustBeBetween[0], quality.mustBeBetween[1]))
    if quality.mustNotBeBetween is not None:
        if len(quality.mustNotBeBetween) != 2:
            logger.warning(f"Quality check has invalid mustNotBeBetween (need 2 values): {quality.mustNotBeBetween}")
            return None
        comparisons.append(Comparison(Op.NOT_BETWEEN, quality.mustNotBeBetween[0], quality.mustNotBeBetween[1]))
    return Threshold(comparisons) if comparisons else None


def prepare_query(
    query: Optional[str],
    model_name: str,
    field_path: tuple[str | Hop, ...],
    server: Optional[Server],
    instance: Optional[Instance] = None,
) -> Optional[str]:
    """Substitute placeholders in a user SQL query.

    Each dot-separated part of a model name, and each step of a nested property's
    path, is quoted only where the server's dialect cannot read it bare, so a plain
    name keeps the backend's case-insensitive resolution.
    Quotes the author wrote around a placeholder are dropped, except that backticks
    force the name to be quoted (e.g. a reserved word on Spark).
    For a custom quality check ``instance``, its arguments are substituted too.
    """
    if not query:
        return None

    dialect = sqlglot_dialect_by_name(dialect_for_server_type(get_server_type(server)))
    # the dialect's extra name characters, e.g. `$` in Snowflake's `amount$usd`
    name_chars = re.escape("".join(Dialect.get_or_raise(dialect).tokenizer_class.VAR_SINGLE_TOKENS))
    bare = re.compile(rf"[_a-zA-Z][\w{name_chars}]*")

    names = dict.fromkeys(("model", "table", "object"), model_name)
    names["schema"] = server.schema_ if server and server.schema_ else model_name
    for placeholder in ("dataset", "project", "catalog", "database"):
        names[placeholder] = (getattr(server, placeholder, None) if server else None) or model_name
    if field_path:
        names |= dict.fromkeys(COLUMN_PLACEHOLDERS, field_path)

    def identifier(name: str | tuple[str | Hop, ...], forced: bool) -> str:
        steps = name if isinstance(name, tuple) else name.split(".")
        parts = [
            exp.to_identifier(part, quoted=forced or not bare.fullmatch(part)).sql(dialect=dialect)
            for part in steps
            if isinstance(part, str)  # a map's key or value is no part of a name
        ]
        if dialect == "snowflake" and isinstance(name, tuple):
            # Snowflake reaches into a column's value with `:`; a dot would name a table's column
            return parts[0] + "".join(f":{part}" for part in parts[1:])
        if dialect == "dremio" and isinstance(name, tuple):
            # Without a table alias, Dremio reads `customer.email` as the column email of a table customer
            fields = [part for part in steps[1:] if isinstance(part, str)]
            return parts[0] + "".join(f"[{exp.Literal.string(field).sql(dialect=dialect)}]" for field in fields)
        return ".".join(parts)

    if instance is not None:
        return instance.render(dialect, names, identifier)

    # one pass, so a substituted name is not searched for placeholders again
    return placeholder_pattern(list(names)).sub(
        lambda match: identifier(names[match.group(1)], "`" in match.group(0)), query
    )


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------
def create_checks(
    data_contract: OpenDataContractStandard,
    server: Optional[Server],
    schema_name: str = "all",
    variables: Optional[Mapping[str, str]] = None,
    custom_quality_checks: Optional[CustomQualityChecks] = None,
) -> List[CheckSpec]:
    checks: List[CheckSpec] = []
    if data_contract.schema_ is None:
        return checks
    for schema_obj in data_contract.schema_:
        if schema_name != "all" and schema_obj.name != schema_name:
            continue
        if server is not None and server.type == "azure" and server.format == "metadata":
            # File-metadata checks are emitted by check_azure_blob_file
            continue
        checks.extend(_to_schema_checks(schema_obj, server, variables, custom_quality_checks))
        checks.extend(_relationship_checks(schema_obj, data_contract.schema_, server))
    checks.extend(_to_servicelevel_checks(data_contract, server))
    checks = [c for c in checks if c is not None]
    # Number repeated keys (two invalidValues rules on one field), as results are recorded by key
    occurrences: dict[str, int] = {}
    for check in checks:
        # Schema and service level checks cannot declare an ODCS dimension, so fill
        # in the one they measure. A rule that declared its own keeps it.
        if check.dimension is None:
            check.dimension = default_dimension(check.type)
        occurrences[check.key] = occurrences.get(check.key, 0) + 1
        if occurrences[check.key] > 1:
            check.key = f"{check.key}__{occurrences[check.key]}"
    return checks


def _to_schema_checks(
    schema_object: SchemaObject,
    server: Optional[Server],
    variables: Optional[Mapping[str, str]] = None,
    custom_quality_checks: Optional[CustomQualityChecks] = None,
) -> List[CheckSpec]:
    checks: List[CheckSpec] = []
    server_type = get_server_type(server) if server is not None else None
    model = to_schema_name(schema_object, server_type)
    is_function = is_table_valued_function(schema_object)
    properties = schema_object.properties or []
    check_types = is_check_types(server)
    uses_raw_view = (
        server is not None
        and server_type in _FILE_SERVER_TYPES
        and server.format in ("csv", "parquet", "json", "xml", "xlsx")
    )

    # A primary key is both not-null and unique. A composite key is unique as a
    # tuple, not column by column, so its members are checked together after
    # the loop instead of individually.
    primary_key_props = sorted(
        (prop for prop in properties if prop.primaryKey),
        key=lambda prop: prop.primaryKeyPosition if prop.primaryKeyPosition is not None else 0,
    )
    primary_key_is_composite = len(primary_key_props) > 1

    # In a JSON, YAML or XML document, a property that is not required may be absent from every record,
    # unlike a column of a table. For XML, the types DuckDB infers for the raw view also drop the attributes
    # of nested elements with children. The required top-level properties are still checked for presence.
    xml = server is not None and server.format == "xml"
    documents = server is not None and server.format in ("json", "xml")
    xlsx = server is not None and server.format == "xlsx"
    if xml:
        # A record element that matches nothing would pass every other check
        checks.append(
            CheckSpec(
                key=f"{model}__records_found",
                category="schema",
                type="records_found",
                name=f"Check that the documents have {model} elements",
                model=model,
                field=None,
                metric=MetricType.ROW_COUNT,
                threshold=Threshold([Comparison(Op.GT, 0)]),
            )
        )

    for field, path, prop, nested, prop_tags in _iter_property_paths(properties):
        first_check = len(checks)
        # ODCS physicalName is the real column; mirror to_schema_name at field level.

        # An array's or map's own presence covers that of its items, key and value
        if not isinstance(path[-1], Hop) and (not documents or (prop.required and not nested)):
            checks.append(
                CheckSpec(
                    key=f"{model}__{field}__field_is_present",
                    category="schema",
                    type="field_is_present",
                    name=f"Check that field '{field}' is present",
                    model=model,
                    field=field,
                    metric=MetricType.FIELD_PRESENT,
                    uses_raw_view=uses_raw_view,
                )
            )

        # A cell of the wrong type reads as NULL, so the checks of its column would miss it
        if xlsx and not nested and convert_to_duckdb_csv_type(prop) != "VARCHAR":
            type_errors = exp.to_identifier(f"{model}__type_errors__", quoted=True).sql(dialect="duckdb")
            checks.append(
                CheckSpec(
                    key=f"{model}__{field}__field_type",
                    category="schema",
                    type="field_type",
                    name=f"Check that field {field} has type {prop.logicalType or prop.physicalType}",
                    model=model,
                    field=field,
                    metric=MetricType.CUSTOM_SQL,
                    query=f"SELECT count(*) FROM {type_errors} WHERE field = {sql_literal(field, 'duckdb')}",
                    threshold=Threshold([Comparison(Op.EQ, 0)]),
                )
            )

        prop_type = _property_type(prop)
        implied_type = _implied_type(prop)
        own_type = prop
        if prop_type == "array":
            own_type = prop.model_copy(update={"items": None})
        elif prop_type == "map":
            # the key and value may also sit in the pre-3.2.0 custom properties or properties
            own_type = prop.model_copy(update={"map": None, "properties": None, "customProperties": None})
        elif prop.properties and prop_type in ("object", None):
            own_type = prop.model_copy(update={"properties": None})

        # A declared physicalType is checked against the column's real native
        # type in the platform catalog and takes precedence over logicalType,
        # but only on backends that expose a meaningful native type. Elsewhere
        # (file sources, etc.) fall through to the logicalType category check.
        if check_types and prop.physicalType is not None and supports_native_type_introspection(server_type):
            checks.append(
                CheckSpec(
                    key=f"{model}__{field}__field_physical_type",
                    category="schema",
                    type="field_physical_type",
                    name=f"Check that field {field} has physical type {prop.physicalType}",
                    model=model,
                    field=field,
                    metric=MetricType.FIELD_PHYSICAL_TYPE,
                    expected_category=prop.physicalType,
                    expected_type_label=prop.physicalType,
                    expected_physical_type=prop.physicalType,
                    expected_schema_property=own_type,
                )
            )
        elif check_types and (prop.logicalType is not None or implied_type):
            label = prop.logicalType or implied_type or ""
            checks.append(
                CheckSpec(
                    key=f"{model}__{field}__field_type",
                    category="schema",
                    type="field_type",
                    name=f"Check that field {field} has type {label}",
                    model=model,
                    field=field,
                    metric=MetricType.FIELD_TYPE,
                    expected_category=label,
                    expected_type_label=label,
                    expected_schema_property=own_type.model_copy(update={"logicalType": label}),
                    implied_type=implied_type is not None,
                    uses_raw_view=uses_raw_view,
                )
            )

        # A map key is never null, so a required key holds by definition
        if prop.required and path[-1] is not Hop.KEY:
            checks.append(
                _missing_count_check(
                    model,
                    field,
                    "field_required",
                    Threshold([Comparison(Op.EQ, 0)]),
                    name=f"Check that field {field} has no missing values",
                    category="schema",
                )
            )
        if prop.unique:
            checks.append(
                _duplicate_count_check(
                    model,
                    field,
                    "field_unique",
                    Threshold([Comparison(Op.EQ, 0)]),
                    name=f"Check that unique field {field} has no duplicate values",
                    category="schema",
                )
            )
        if prop.primaryKey:
            # Skip whatever `required` and `unique` have already emitted, so a
            # property declaring both does not produce two identical checks.
            if not prop.required:
                checks.append(
                    _missing_count_check(
                        model,
                        field,
                        "field_primary_key_required",
                        Threshold([Comparison(Op.EQ, 0)]),
                        name=f"Check that primary key field {field} has no missing values",
                        category="schema",
                    )
                )
            if not primary_key_is_composite and not prop.unique:
                checks.append(
                    _duplicate_count_check(
                        model,
                        field,
                        "field_primary_key_unique",
                        Threshold([Comparison(Op.EQ, 0)]),
                        name=f"Check that primary key field {field} has no duplicate values",
                        category="schema",
                    )
                )

        min_length = _get_logical_type_option(prop, "minLength")
        if min_length is not None:
            checks.append(
                _invalid_count_check(
                    model,
                    field,
                    "field_min_length",
                    name=f"Check that field {field} has a min length of {min_length}",
                    valid_min_length=min_length,
                )
            )

        max_length = _get_logical_type_option(prop, "maxLength")
        if max_length is not None:
            checks.append(
                _invalid_count_check(
                    model,
                    field,
                    "field_max_length",
                    name=f"Check that field {field} has a max length of {max_length}",
                    valid_max_length=max_length,
                )
            )

        minimum = _get_logical_type_option(prop, "minimum")
        if minimum is not None:
            checks.append(
                _invalid_count_check(
                    model,
                    field,
                    "field_minimum",
                    name=f"Check that field {field} has a minimum of {minimum}",
                    valid_min=minimum,
                )
            )

        maximum = _get_logical_type_option(prop, "maximum")
        if maximum is not None:
            checks.append(
                _invalid_count_check(
                    model,
                    field,
                    "field_maximum",
                    name=f"Check that field {field} has a maximum of {maximum}",
                    valid_max=maximum,
                )
            )

        # The checks of an exclusive bound get keys of their own, so they do not collide with
        # minimum and maximum, or with each other when both bounds are set.
        exclusive_minimum = _get_logical_type_option(prop, "exclusiveMinimum")
        if exclusive_minimum is not None:
            checks.append(
                _invalid_count_check(
                    model,
                    field,
                    "field_minimum",
                    name=f"Check that field {field} has a minimum of {exclusive_minimum}",
                    key=f"{model}__{field}__field_exclusive_minimum",
                    valid_min=exclusive_minimum,
                )
            )
            checks.append(
                _invalid_count_check(
                    model,
                    field,
                    "field_not_equal",
                    name=f"Check that field {field} is not equal to {exclusive_minimum}",
                    key=f"{model}__{field}__field_not_equal_exclusive_minimum",
                    invalid_values=[exclusive_minimum],
                )
            )

        exclusive_maximum = _get_logical_type_option(prop, "exclusiveMaximum")
        if exclusive_maximum is not None:
            checks.append(
                _invalid_count_check(
                    model,
                    field,
                    "field_maximum",
                    name=f"Check that field {field} has a maximum of {exclusive_maximum}",
                    key=f"{model}__{field}__field_exclusive_maximum",
                    valid_max=exclusive_maximum,
                )
            )
            checks.append(
                _invalid_count_check(
                    model,
                    field,
                    "field_not_equal",
                    name=f"Check that field {field} is not equal to {exclusive_maximum}",
                    key=f"{model}__{field}__field_not_equal_exclusive_maximum",
                    invalid_values=[exclusive_maximum],
                )
            )

        # Array constraints. ODCS allows these only on an array property, and
        # they measure the elements of one row's array, not the rows.
        min_items = _get_logical_type_option(prop, "minItems")
        if min_items is not None:
            checks.append(
                _invalid_count_check(
                    model,
                    field,
                    "field_min_items",
                    name=f"Check that field {field} has at least {min_items} items",
                    valid_min_items=min_items,
                )
            )

        max_items = _get_logical_type_option(prop, "maxItems")
        if max_items is not None:
            checks.append(
                _invalid_count_check(
                    model,
                    field,
                    "field_max_items",
                    name=f"Check that field {field} has at most {max_items} items",
                    valid_max_items=max_items,
                )
            )

        if _get_logical_type_option(prop, "uniqueItems") is True:
            checks.append(
                _invalid_count_check(
                    model,
                    field,
                    "field_unique_items",
                    name=f"Check that field {field} has no duplicate items",
                    valid_unique_items=True,
                )
            )

        pattern = _get_logical_type_option(prop, "pattern")
        if pattern is not None:
            checks.append(
                _invalid_count_check(
                    model,
                    field,
                    "field_regex",
                    name=f"Check that field {field} matches regex pattern {pattern}",
                    valid_regex=pattern,
                )
            )

        enum_values = get_enum_values(prop, include_quality_rule=False)
        if enum_values is not None:
            checks.append(
                _invalid_count_check(
                    model,
                    field,
                    "field_enum",
                    name=f"Check that field {field} only contains enum values {enum_values}",
                    valid_values=list(enum_values),
                )
            )

        if prop.quality:
            checks.extend(
                _quality_checks(model, field, prop.quality, server, variables, custom_quality_checks, path, is_function)
            )

        # A check the server cannot run is reported, not dropped.
        for check in checks[first_check:]:
            check.path = path
            check.value_type = prop_type
            check.scope_tags = list(prop_tags)
            if check.preset_result == "warning":
                # An unrunnable rule keeps its own, more specific reason.
                continue
            if check.metric in METADATA_METRICS:
                if not uses_raw_view or check.metric == MetricType.FIELD_PRESENT:
                    # Presence and types are read from the schema, which every server reports.
                    continue
                if check.metric == MetricType.FIELD_TYPE and server.format == "parquet":
                    # A Parquet file carries its own types, which the raw view keeps.
                    continue
                # The file is cast into the contract's types, so a type check would compare the contract with itself.
                reason = f"Checking types in {server.format} files is not supported yet."
            elif Hop.KEY in path or Hop.VALUE in path:
                reason = "Checks on the key or value of a map are not supported yet."
            elif any(a is b is Hop.ITEMS for a, b in zip(path, path[1:])):
                reason = "Checks on the items of an array's items are not supported yet."
            elif nested and server_type not in _NESTED_CHECK_SERVER_TYPES:
                reason = nested_not_run_reason(server_type)
            else:
                continue
            check.metric = MetricType.UNSUPPORTED
            check.preset_result = "warning"
            check.preset_reason = reason

    if is_closed_schema(schema_object):
        check = CheckSpec(
            key=f"{model}__no_additional_fields",
            category="schema",
            type="model_no_additional_fields",
            name=f"Check that {model} has no fields the contract does not declare",
            model=model,
            metric=MetricType.FIELD_NAMES,
            columns=[prop.physicalName or prop.name for prop in properties],
            uses_raw_view=uses_raw_view,
        )
        if server_type == "kafka":
            # Messages are decoded into the contract's columns, so the fields it does not declare are gone.
            check.metric = MetricType.UNSUPPORTED
            check.preset_result = "warning"
            check.preset_reason = "Checking for fields the contract does not declare is not supported on kafka servers."
        checks.append(check)

    if primary_key_is_composite:
        primary_key_fields = [prop.physicalName or prop.name for prop in primary_key_props]
        checks.append(
            CheckSpec(
                key=f"{model}__primary_key_unique",
                category="schema",
                type="primary_key_unique",
                name=f"Check that primary key ({', '.join(primary_key_fields)}) has no duplicate values",
                model=model,
                field=None,
                metric=MetricType.DUPLICATE_COUNT,
                threshold=Threshold([Comparison(Op.EQ, 0)]),
                columns=primary_key_fields,
            )
        )

    if schema_object.quality:
        checks.extend(
            _quality_checks(
                model, None, schema_object.quality, server, variables, custom_quality_checks, is_function=is_function
            )
        )

    for check in checks:
        check.scope_tags = [*(schema_object.tags or []), *(check.scope_tags or [])] or None
    return checks


def _relationship_checks(
    schema_object: SchemaObject, schemas: List[SchemaObject], server: Optional[Server]
) -> List[CheckSpec]:
    """A foreign key holds when every non-null key in this model exists in the referenced model."""
    server_type = get_server_type(server) if server is not None else None
    model = to_schema_name(schema_object, server_type)
    properties = schema_object.properties or []
    declared = [(prop.name, rel) for prop in properties for rel in prop.relationships or []]
    declared += [(None, rel) for rel in schema_object.relationships or []]

    checks: List[CheckSpec] = []
    for source, rel in declared:
        if (rel.type or "foreignKey") != "foreignKey":
            continue
        sources = [source] if source is not None else rel.from_ if isinstance(rel.from_, list) else [rel.from_]
        targets = rel.to if isinstance(rel.to, list) else [rel.to]
        # `from` may repeat this schema's name; any other prefix is kept, so it matches no property.
        source_names = [str(s).removeprefix(f"{schema_object.name}.") for s in sources if s]
        parts = [str(t).rsplit(".", 1) for t in targets if t]
        target_schema = next((s for s in schemas if parts and len(parts[0]) == 2 and s.name == parts[0][0]), None)

        def physical(props, name):
            prop = next((p for p in props or [] if p.name == name), None)
            return None if prop is None else prop.physicalName or prop.name

        columns = [physical(properties, name) for name in source_names]
        scope_tags = [
            *(schema_object.tags or []),
            *(tag for prop in properties if prop.name in source_names for tag in prop.tags or []),
        ] or None
        referenced = [
            physical(target_schema.properties, part[-1])
            if target_schema is not None and part[0] == target_schema.name
            else None
            for part in parts
        ]
        label = ", ".join(source_names) or "?"
        if not columns or None in columns + referenced or len(referenced) != len(columns):
            target_label = ", ".join(str(t) for t in targets)
            if not columns or len(parts) != len(columns):
                cause = "its from and to lists differ in length"
            elif None in columns:
                cause = f"{schema_object.name} has no property {source_names[columns.index(None)]}"
            elif any(len(part) == 1 for part in parts):
                cause = f"{next(part[0] for part in parts if len(part) == 1)} is not a schema.property reference"
            elif target_schema is None:
                cause = f"the contract has no schema {parts[0][0]}"
            elif any(part[0] != target_schema.name for part in parts):
                cause = "a composite key must reference a single schema"
            else:
                cause = f"{target_schema.name} has no property {parts[referenced.index(None)][-1]}"
            checks.append(
                CheckSpec(
                    key=f"{model}__{'__'.join(source_names)}__{'__'.join('__'.join(p) for p in parts)}"
                    "__field_relationships",
                    category="schema",
                    type="field_relationships",
                    name=f"Check that {label} has no values missing from {target_label}",
                    model=model,
                    field=source_names[0] if len(source_names) == 1 else None,
                    metric=MetricType.UNSUPPORTED,
                    preset_result="warning",
                    preset_reason=f"The relationship from {label} to {target_label} is not checked: {cause}.",
                    scope_tags=scope_tags,
                )
            )
            continue

        referenced_model = to_schema_name(target_schema, server_type)
        if len(columns) == 1:
            name = f"Check that field {columns[0]} has no values missing from {referenced_model}.{referenced[0]}"
        else:
            name = (
                f"Check that ({', '.join(columns)}) has no values missing from "
                f"{referenced_model} ({', '.join(referenced)})"
            )
        checks.append(
            CheckSpec(
                key=f"{model}__{'__'.join(columns)}__{referenced_model}__{'__'.join(referenced)}__field_relationships",
                category="schema",
                type="field_relationships",
                name=name,
                model=model,
                field=columns[0] if len(columns) == 1 else None,
                metric=MetricType.MISSING_REFERENCE_COUNT,
                threshold=Threshold([Comparison(Op.EQ, 0)]),
                columns=columns,
                referenced_model=referenced_model,
                referenced_columns=referenced,
                scope_tags=scope_tags,
            )
        )
    return checks


# ---------------------------------------------------------------------------
# metric-check builders (preserve legacy keys / types)
# ---------------------------------------------------------------------------
def _missing_count_check(
    model,
    field,
    check_type,
    threshold,
    name,
    category="quality",
    missing_values=None,
    threshold_is_percent=False,
    severity=None,
    dimension=None,
) -> CheckSpec:
    return CheckSpec(
        key=f"{model}__{field}__{check_type}",
        category=category,
        type=check_type,
        name=name,
        model=model,
        field=field,
        metric=MetricType.MISSING_COUNT,
        threshold=threshold,
        threshold_is_percent=threshold_is_percent,
        severity=severity,
        dimension=dimension,
        missing_values=missing_values,
    )


def _duplicate_count_check(
    model, field, check_type, threshold, name, category="quality", severity=None, dimension=None
) -> CheckSpec:
    return CheckSpec(
        key=f"{model}__{field}__{check_type}",
        category=category,
        type=check_type,
        name=name,
        model=model,
        field=field,
        metric=MetricType.DUPLICATE_COUNT,
        threshold=threshold,
        severity=severity,
        dimension=dimension,
        columns=[field],
    )


def _invalid_count_check(
    model,
    field,
    check_type,
    name,
    threshold=None,
    category="schema",
    threshold_is_percent=False,
    severity=None,
    dimension=None,
    key=None,
    **kwargs,
) -> CheckSpec:
    return CheckSpec(
        key=key or f"{model}__{field}__{check_type}",
        category=category,
        type=check_type,
        name=name,
        model=model,
        field=field,
        metric=MetricType.INVALID_COUNT,
        threshold=threshold or Threshold([Comparison(Op.EQ, 0)]),
        threshold_is_percent=threshold_is_percent,
        severity=severity,
        dimension=dimension,
        **kwargs,
    )


def _row_count_check(model, threshold: Threshold, severity=None, dimension=None) -> CheckSpec:
    return CheckSpec(
        key=f"{model}__row_count",
        category="quality",
        type="row_count",
        name=f"Check that model {model} has {threshold.describe('row_count')}",
        model=model,
        field=None,
        metric=MetricType.ROW_COUNT,
        threshold=threshold,
        severity=severity,
        dimension=dimension,
    )


# ---------------------------------------------------------------------------
# quality list
# ---------------------------------------------------------------------------
def _quality_checks(
    model: str,
    field: Optional[str],
    quality_list: List[DataQuality],
    server: Optional[Server],
    variables: Optional[Mapping[str, str]] = None,
    custom_quality_checks: Optional[CustomQualityChecks] = None,
    path: tuple[str | Hop, ...] = (),
    is_function: bool = False,
) -> List[CheckSpec]:
    checks: List[CheckSpec] = []
    for count, quality in enumerate(quality_list):
        rule_checks = _quality_rule_checks(
            model, field, quality, count, server, variables, custom_quality_checks, path, is_function
        )
        # Every check keeps a link back to the rule that declared it, so that
        # `test --quality-id` / `test --tag` can select it.
        for check in rule_checks:
            check.quality_id = quality.id
            check.tags = list(quality.tags) if quality.tags else None
            check.quality_definition = quality_definition_yaml(quality)
        checks.extend(rule_checks)
    return checks


# The levels each library metric means something at, named as a contract author writes them.
_METRIC_LEVELS = {
    "rowCount": ("schema",),
    "duplicateValues": ("schema", "property"),
    "nullValues": ("property",),
    "missingValues": ("property",),
    "invalidValues": ("property",),
}

# A percent threshold needs a row-count denominator, which only these metrics have.
_PERCENT_METRICS = ("nullValues", "missingValues", "invalidValues")


def unrunnable_reason(quality: DataQuality, field: Optional[str]) -> Optional[str]:
    """Why a library quality rule cannot run as written, or None; decided from the rule alone, for `lint` and `test`."""
    metric = quality.metric
    # A reference is decided by `test`, once it resolves.
    if metric is None or contains_variables(metric):
        return None
    if metric not in _METRIC_LEVELS:
        return f"Metric {metric} is not supported. Supported metrics are {', '.join(_METRIC_LEVELS)}."
    level = "property" if field is not None else "schema"
    allowed = _METRIC_LEVELS[metric]
    if level not in allowed:
        return (
            f"Metric {metric} is only supported at {' or '.join(allowed)} level, "
            f"but this rule is declared at {level} level."
        )
    if is_percent_unit(quality) and metric not in _PERCENT_METRICS:
        return "'unit:percent' has to be combined with 'nullValues', 'missingValues' or 'invalidValues'."
    if metric == "invalidValues":
        args = quality.arguments or {}
        if args.get("validValues") is None and args.get("pattern") is None:
            return "Metric invalidValues needs a validValues or a pattern argument."
    return None


def unexecuted_check_name(model: str, field: Optional[str]) -> str:
    return f"Quality rule on {model}.{field} cannot be tested" if field else f"Quality rule on {model} cannot be tested"


def _unexecuted_check(
    check_key: str,
    check_type: str,
    model: str,
    field: Optional[str],
    quality: DataQuality,
    reason: str,
    result: str = "warning",
    name: Optional[str] = None,
    dimension: Optional[str] = None,
    warnings: Optional[List[str]] = None,
) -> List[CheckSpec]:
    """A rule the engine cannot run, reported rather than dropped."""
    return [
        CheckSpec(
            key=check_key,
            category="quality",
            type=check_type,
            name=name or quality.description or unexecuted_check_name(model, field),
            model=model,
            field=field,
            metric=MetricType.UNSUPPORTED,
            dimension=dimension or quality.dimension,
            severity=quality.severity,
            preset_result=result,
            preset_reason=reason,
            warnings=warnings,
        )
    ]


def _array_item_reason(path: tuple[str | Hop, ...]) -> str:
    array = path_text(path[: path.index(Hop.ITEMS)])
    return (
        f"'{path_text(path)}' is an array item, not a column, so it cannot be substituted into a query. "
        f"Declare the rule on '{array}' instead and match the elements with array "
        f"functions, for example size(filter(...)) > 0."
    )


def _quality_rule_checks(
    model: str,
    field: Optional[str],
    quality: DataQuality,
    count: int,
    server: Optional[Server],
    variables: Optional[Mapping[str, str]] = None,
    custom_quality_checks: Optional[CustomQualityChecks] = None,
    path: tuple[str | Hop, ...] = (),
    is_function: bool = False,
) -> List[CheckSpec]:
    """The checks of a single ODCS quality rule (``count`` is its index in the list)."""
    untrusted_contract = custom_quality_checks is not None and custom_quality_checks.untrusted_contract
    if quality.type == "custom" and quality.engine == "soda" and quality.implementation:
        return [
            CheckSpec(
                key=f"{model}__quality_custom_{count}",
                category="quality",
                type="quality_custom_soda",
                name=quality.description or "Custom SodaCL Check",
                model=model,
                field=field,
                metric=MetricType.UNSUPPORTED,
                dimension=quality.dimension,
                preset_result="warning",
                preset_reason=(
                    "Raw SodaCL custom checks (quality.type: custom, engine: soda) are no longer "
                    "supported since soda-core was removed. Migrate this check to quality.type: sql."
                ),
            )
        ]
    if quality.type == "custom" and quality.engine == ENGINE:
        if field is None:
            check_key = f"{model}__quality_custom_check_{count}"
            check_type = "model_quality_custom"
        else:
            check_key = f"{model}__{field}__quality_custom_check_{count}"
            check_type = "field_quality_custom"
        if Hop.ITEMS in path:
            return _unexecuted_check(check_key, check_type, model, field, quality, _array_item_reason(path), "error")
        dialect = dialect_for_server_type(get_server_type(server))
        try:
            instance = instantiate(quality, model, field, dialect, custom_quality_checks)
            query = prepare_query(instance.query, model, path, server, instance)
        except CustomQualityCheckUnusable as e:
            return _unexecuted_check(
                check_key, check_type, model, field, quality, e.reason, "error", e.name, e.dimension, e.warnings
            )
        rule = instance.quality
        refusal = refusal_reason(query, dialect, untrusted_contract)
        if refusal is not None:
            return _unexecuted_check(
                check_key,
                check_type,
                model,
                field,
                rule,
                refusal,
                "error",
                instance.name,
                rule.dimension,
                instance.warnings,
            )
        return [
            CheckSpec(
                key=check_key,
                category="quality",
                type=check_type,
                name=instance.name,
                model=model,
                field=field,
                metric=MetricType.CUSTOM_SQL,
                threshold=to_threshold(rule),
                query=query,
                severity=rule.severity,
                dimension=rule.dimension,
                diagnostics=instance.diagnostics,
                custom_quality_check=instance.call,
                warnings=instance.warnings,
            )
        ]
    if quality.type == "sql":
        if field is None:
            check_key = f"{model}__quality_sql_{count}"
            check_type = "model_quality_sql"
        else:
            check_key = f"{model}__{field}__quality_sql_{count}"
            check_type = "field_quality_sql"
        if Hop.ITEMS in path:
            return [
                CheckSpec(
                    key=check_key,
                    category="quality",
                    type=check_type,
                    name=quality.description or "Quality Check",
                    model=model,
                    field=field,
                    metric=MetricType.UNSUPPORTED,
                    dimension=quality.dimension,
                    severity=quality.severity,
                    preset_result="warning",
                    preset_reason=_array_item_reason(path),
                )
            ]
        if is_function and placeholder_pattern(("model", "table", "object")).search(quality.query or ""):
            reason = "The query reads the model, which for a table function is its name, not the rows it returns."
            return _unexecuted_check(check_key, check_type, model, field, quality, reason)
        threshold = to_threshold(quality)
        query = prepare_query(quality.query, model, path, server)
        if query is None:
            return _unexecuted_check(check_key, check_type, model, field, quality, "The rule has no query.")
        if threshold is None:
            return _unexecuted_check(check_key, check_type, model, field, quality, "The rule has no valid comparator.")

        def not_executed(reason: str) -> List[CheckSpec]:
            return _unexecuted_check(check_key, check_type, model, field, quality, reason, result="failed")

        # ``${VAR}`` references (ODCS v3.2.0) resolve from the environment now that
        # the query is about to be used; the CLI's own ``${model}``-style placeholders
        # were substituted first, so they are not mistaken for variables. The
        # contract keeps the references.
        try:
            query = resolve_variables(query, source=f"the query of quality check '{check_key}'", variables=variables)
        except VariableError as e:
            return not_executed(str(e))
        # The query is read as the dialect of the server it runs against, so
        # dialect-specific syntax is not mistaken for something that is not a query.
        refusal = refusal_reason(query, dialect_for_server_type(get_server_type(server)), untrusted_contract)
        if refusal is not None:
            return not_executed(refusal)
        return [
            CheckSpec(
                key=check_key,
                category="quality",
                type=check_type,
                name=quality.description or "Quality Check",
                model=model,
                field=field,
                metric=MetricType.CUSTOM_SQL,
                threshold=threshold,
                query=query,
                severity=quality.severity,
                dimension=quality.dimension,
            )
        ]
    if quality.metric is not None:
        if field is None:
            check_key = f"{model}__quality_library_{count}"
            check_type = "model_quality_library"
        else:
            check_key = f"{model}__{field}__quality_library_{count}"
            check_type = "field_quality_library"
        reason = unrunnable_reason(quality, field)
        if reason is not None:
            return _unexecuted_check(check_key, check_type, model, field, quality, reason)
        threshold = to_threshold(quality)
        if threshold is None:
            return _unexecuted_check(check_key, check_type, model, field, quality, "The rule has no valid comparator.")
        return _quality_metric_check(model, field, quality, threshold)
    return []


def _quality_metric_check(model, field, quality: DataQuality, threshold: Threshold) -> List[CheckSpec]:
    metric = quality.metric
    severity = quality.severity
    dimension = quality.dimension
    is_percent = is_percent_unit(quality)
    unit = "%" if is_percent else ""

    if metric == "rowCount":
        return [_row_count_check(model, threshold, severity=severity, dimension=dimension)]
    if metric == "duplicateValues":
        if field is None:
            cols = quality.arguments.get("properties") if quality.arguments else None
            col_joined = ", ".join(cols or [])
            return [
                CheckSpec(
                    # The columns tell the duplicate checks of one schema apart
                    key=f"{model}__{'__'.join(cols)}__model_duplicate_values"
                    if cols
                    else f"{model}__model_duplicate_values",
                    category="quality",
                    type="model_duplicate_values",
                    name=f"Check that model {model} has {threshold.describe('duplicate_count')} for columns {col_joined}",
                    model=model,
                    field=None,
                    metric=MetricType.DUPLICATE_COUNT,
                    threshold=threshold,
                    columns=cols,
                    severity=severity,
                    dimension=dimension,
                )
            ]
        return [
            _duplicate_count_check(
                model,
                field,
                "field_duplicate_values",
                threshold,
                name=f"Check that field {field} has {threshold.describe('duplicate_count')}",
                severity=severity,
                dimension=dimension,
            )
        ]
    if metric == "nullValues":
        return [
            _missing_count_check(
                model,
                field,
                "field_null_values",
                threshold,
                name=f"Check that field {field} has {threshold.describe('missing_count', unit)}",
                threshold_is_percent=is_percent,
                severity=severity,
                dimension=dimension,
            )
        ]
    if metric == "invalidValues":
        args = quality.arguments or {}
        valid_values = args.get("validValues")
        if valid_values is not None:
            valid_values = [value for value in valid_values if value is not None]
        pattern = args.get("pattern")
        return [
            _invalid_count_check(
                model,
                field,
                "field_invalid_values",
                name=f"Check that field {field} has {threshold.describe('invalid_count', unit)}",
                threshold=threshold,
                category="quality",
                valid_values=valid_values,
                valid_regex=pattern,
                threshold_is_percent=is_percent,
                severity=severity,
                dimension=dimension,
            )
        ]
    if metric == "missingValues":
        missing_values = quality.arguments.get("missingValues") if quality.arguments else None
        if missing_values is not None:
            missing_values = [v for v in missing_values if v is not None]
        return [
            _missing_count_check(
                model,
                field,
                "field_missing_values",
                threshold,
                name=f"Check that field {field} has {threshold.describe('missing_count', unit)}",
                missing_values=missing_values or None,
                threshold_is_percent=is_percent,
                severity=severity,
                dimension=dimension,
            )
        ]
    return []  # unreachable: unrunnable_reason rejects every other metric


# ---------------------------------------------------------------------------
# service levels (freshness / retention)
# ---------------------------------------------------------------------------
def _get_schema_by_name(data_contract: OpenDataContractStandard, name: str) -> Optional[SchemaObject]:
    if data_contract.schema_ is None:
        return None
    return next((s for s in data_contract.schema_ if s.name == name), None)


def _to_servicelevel_checks(data_contract: OpenDataContractStandard, server: Optional[Server]) -> List[CheckSpec]:
    checks: List[CheckSpec] = []
    if data_contract.slaProperties is None:
        return checks
    server_type = get_server_type(server) if server is not None else None
    for sla in data_contract.slaProperties:
        if sla.property == "freshness":
            check = _freshness_check(data_contract, sla, server)
        elif sla.property == "retention":
            check = _retention_check(data_contract, sla, server)
        else:
            continue
        if check is None:
            continue
        # A struct field the server cannot read is reported, not dropped; an unreadable value keeps its failure.
        if len(check.path) > 1 and server_type not in _NESTED_CHECK_SERVER_TYPES and check.preset_result is None:
            check.metric = MetricType.UNSUPPORTED
            check.preset_result = "warning"
            check.preset_reason = nested_not_run_reason(server_type)
        checks.append(check)
    return checks


def sla_element_path(
    data_contract: OpenDataContractStandard, element: Optional[str]
) -> Optional[tuple[SchemaObject, tuple[str, ...], Optional[SchemaProperty]]]:
    """The schema object an sla element names, the physical steps to its property, and that property.

    The element is the ODCS shorthand ``object.property``, and ``object.struct.property`` for a field in a struct.
    """
    # Commas separate several elements, which no single check can read
    if element is None or "," in element:
        return None
    model, _, rest = element.partition(".")
    schema_object = _get_schema_by_name(data_contract, model)
    names = rest.split(".")
    if schema_object is None or "" in names:
        return None
    steps, properties, prop = [], schema_object.properties, None
    while names:
        # A property's name may hold a dot itself, so the longest name declared at this level is one step
        for length in range(len(names), 0, -1):
            prop = next((p for p in properties or [] if p.name == ".".join(names[:length])), None)
            if prop is not None:
                break
        steps.append((prop.physicalName or prop.name) if prop is not None else names[0])
        properties = prop.properties if prop is not None else None
        names = names[length:]
    return schema_object, tuple(steps), prop


def _resolve_sla_element(
    data_contract: OpenDataContractStandard, element: Optional[str], server: Optional[Server]
) -> Optional[tuple[str, tuple[str, ...]]]:
    """The model and path a contract-language sla element points at, in warehouse terms."""
    resolved = sla_element_path(data_contract, element)
    if resolved is None:
        logger.info(f"sla element {element!r} names no single property of the contract, skipping")
        return None
    schema_object, path, _ = resolved
    server_type = server.type if server and server.type else None
    return to_schema_name(schema_object, server_type), path


def _freshness_check(
    data_contract: OpenDataContractStandard, sla, server: Optional[Server] = None
) -> Optional[CheckSpec]:
    if sla.element is None or sla.value is None:
        return None
    resolved = _resolve_sla_element(data_contract, sla.element, server)
    if resolved is None:
        return None
    model, path = resolved
    field = path_text(path)

    unit = (sla.unit or "d").lower() or "d"
    seconds = freshness_value_to_seconds(sla.value, unit)
    if seconds is None:
        # A freshness the CLI cannot interpret is a contract error, reported as a failed
        # check. It must not raise: checks are created for the whole contract before any
        # of them runs, so an exception here is caught as a run-level error and takes
        # every other check of the contract down with it.
        return CheckSpec(
            key=f"{model}__{field}__servicelevel_freshness",
            category="servicelevel",
            type="servicelevel_freshness",
            name=f"Freshness of {model}.{field}",
            model=model,
            field=field,
            metric=MetricType.UNSUPPORTED,
            quality_id=sla.id,
            preset_result="failed",
            preset_reason=(
                f"Cannot evaluate the freshness service level: value {sla.value!r} with unit "
                f"{sla.unit!r} is neither a number with a supported unit (d, h, m) nor an "
                f"ISO-8601 duration."
            ),
        )

    threshold = f"{sla.value}{unit[0]}" if isinstance(sla.value, (int, float)) else f"{seconds}s"
    return CheckSpec(
        key=f"{model}__{field}__servicelevel_freshness",
        category="servicelevel",
        type="servicelevel_freshness",
        name=f"Freshness of {model}.{field} < {threshold}",
        model=model,
        field=field,
        path=path,
        metric=MetricType.FRESHNESS,
        quality_id=sla.id,
        seconds=seconds,
    )


_FRESHNESS_UNITS = (
    (("d", "day", "days"), 86400),
    (("h", "hr", "hour", "hours"), 3600),
    (("m", "min", "minute", "minutes"), 60),
)


def freshness_value_to_seconds(value, unit: Optional[str]) -> Optional[int]:
    """The freshness threshold in seconds, or ``None`` when it cannot be interpreted.

    Accepts the same value forms as retention: a number qualified by ``unit``, or an
    ISO-8601 duration string (``P1DT12H``), which carries its own units.
    """
    if value is None:
        return None
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped.lstrip("-").isdigit():
            return _parse_iso8601_to_seconds(stripped)
        value = int(stripped)
    if not isinstance(value, (int, float)):
        return None
    u = (unit or "d").lower()
    for names, factor in _FRESHNESS_UNITS:
        if u in names:
            return int(value) * factor
    logger.info(f"Unsupported freshness unit {u}")
    return None


def _retention_check(
    data_contract: OpenDataContractStandard, sla, server: Optional[Server] = None
) -> Optional[CheckSpec]:
    if sla.element is None or sla.value is None:
        return None
    resolved = _resolve_sla_element(data_contract, sla.element, server)
    if resolved is None:
        return None
    model, path = resolved
    field = path_text(path)
    seconds = _retention_value_to_seconds(sla.value, sla.unit)
    if seconds is None:
        return None
    return CheckSpec(
        key=f"{model}__{field}__servicelevel_retention",
        category="servicelevel",
        type="servicelevel_retention",
        name=f"Retention of {model}.{field} < {seconds}s",
        model=model,
        field=field,
        path=path,
        metric=MetricType.RETENTION,
        quality_id=sla.id,
        seconds=seconds,
    )


def _retention_value_to_seconds(value, unit: Optional[str]) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        n = int(value)
        u = (unit or "d").lower()
        if u in ("y", "yr", "year", "years"):
            return n * 365 * 86400
        if u in ("m", "mo", "month", "months"):
            return n * 30 * 86400
        if u in ("d", "day", "days"):
            return n * 86400
        if u in ("h", "hr", "hour", "hours"):
            return n * 3600
        if u in ("min", "minute", "minutes"):
            return n * 60
        if u in ("s", "sec", "second", "seconds"):
            return n
        logger.info(f"Unsupported retention unit: {unit}")
        return None
    if isinstance(value, str):
        return _parse_iso8601_to_seconds(value)
    return None


# P followed by number-unit combinations (e.g. P1Y2M3W4DT5H6M7S), every component optional, but at least one required
_ISO8601_DURATION = re.compile(
    r"P(?=\d|T\d)"
    r"(?:(\d+(?:\.\d+)?)Y)?"
    r"(?:(\d+(?:\.\d+)?)M)?"
    r"(?:(\d+(?:\.\d+)?)W)?"
    r"(?:(\d+(?:\.\d+)?)D)?"
    r"(?:T(?=\d)"
    r"(?:(\d+(?:\.\d+)?)H)?"
    r"(?:(\d+(?:\.\d+)?)M)?"
    r"(?:(\d+(?:\.\d+)?)S)?)?"
)
_COMPONENT_SECONDS = (365 * 86400, 30 * 86400, 7 * 86400, 86400, 3600, 60, 1)


def _parse_iso8601_to_seconds(duration: str) -> Optional[int]:
    if not duration:
        return None
    match = _ISO8601_DURATION.fullmatch(duration.upper())
    if match is None:
        logger.info(f"Unsupported retention period: {duration}")
        return None
    return round(sum(float(amount) * seconds for amount, seconds in zip(match.groups(), _COMPONENT_SECONDS) if amount))
