import re

from open_data_contract_standard.model import OpenDataContractStandard, SchemaObject

TABLE_VALUED_FUNCTION = "table_valued_function"
BIGQUERY_TABLE_VALUED_FUNCTION = "TABLE_VALUED_FUNCTION"  # how BigQuery names it
ARGUMENTS_PROPERTY = "arguments"


def is_table_valued_function(schema_object: SchemaObject) -> bool:
    return (schema_object.physicalType or "").lower() == TABLE_VALUED_FUNCTION


def collect_ids(data_contract: OpenDataContractStandard) -> dict[str, str]:
    """Map schema/property ids to names, to resolve fully qualified references (`schema/<id>/properties/<id>`)."""
    ids = {}
    for schema in data_contract.schema_ or []:
        if schema.id:
            ids[schema.id] = schema.name or schema.physicalName
        for prop in schema.properties or []:
            if prop.id:
                ids[prop.id] = prop.name
    return ids


def parse_reference(ref: str, ids: dict[str, str]) -> tuple[str, str] | None:
    """Split a shorthand (`table.column`) or fully qualified (`schema/<id>/properties/<id>`) reference."""
    if re.match(r"^(#?/)?schema/", ref):
        segments = ref.split("#")[-1].strip("/").split("/")
        if len(segments) < 4:
            return None
        return ids.get(segments[1], segments[1]), ids.get(segments[-1], segments[-1])
    model, _, field = ref.partition(".")
    return (model, field) if field else None


def foreign_keys(data_contract: OpenDataContractStandard) -> list[tuple[str, list[str], str, list[str]]]:
    """The contract's foreign keys as (from_model, from_fields, to_model, to_fields), by schema and property name."""
    ids = collect_ids(data_contract)
    # ODCS 3.2: relationships are declared on a property (implicit `from`) or on the schema (explicit `from`)
    relationships = []
    for schema in data_contract.schema_ or []:
        schema_name = schema.name or schema.physicalName
        for rel in schema.relationships or []:
            relationships.append(_resolve(rel, schema_name, None, ids))
        for prop in schema.properties or []:
            for rel in prop.relationships or []:
                relationships.append(_resolve(rel, schema_name, prop.name, ids))
    return [r for r in relationships if r]


def is_key(schema: SchemaObject, fields: list[str]) -> bool:
    """Whether the fields are the schema's primary key or a unique property, as a foreign key must reference."""
    properties = schema.properties or []
    primary_key = {prop.name for prop in properties if prop.primaryKey}
    unique = {prop.name for prop in properties if prop.unique}
    return set(fields) == primary_key or (len(fields) == 1 and fields[0] in unique)


def _resolve(rel, schema_name: str, prop_name: str | None, ids: dict[str, str]):
    """Normalize a relationship to (from_model, from_fields, to_model, to_fields); None if unusable."""
    if (rel.type or "foreignKey") != "foreignKey":
        return None
    sources = rel.from_
    targets = rel.to
    if not (prop_name or sources) or not targets:
        return None
    sources = [sources] if isinstance(sources, str) else sources
    targets = [targets] if isinstance(targets, str) else targets
    # a relationship declared on a property starts at that property: use its names as they are, not a parsed reference
    froms = [(schema_name, prop_name)] if prop_name else [parse_reference(ref, ids) for ref in sources]
    tos = [parse_reference(ref, ids) for ref in targets]
    if None in froms or None in tos:
        return None
    return froms[0][0], [f for _, f in froms], tos[0][0], [f for _, f in tos]


def table_function_arguments(schema_object: SchemaObject) -> list[dict]:
    """The arguments of a table function, in call order (`name`, `physicalType`, optional `value`)."""
    for custom_property in schema_object.customProperties or []:
        if custom_property.property == ARGUMENTS_PROPERTY:
            return custom_property.value
    return []


def is_open_data_contract_standard(odcs: dict) -> bool:
    """
    Check if the given dictionary is an OpenDataContractStandard.

    Args:
        odcs (dict): The dictionary to check.

    Returns:
        bool: True if the dictionary is an OpenDataContractStandard, False otherwise.
    """
    return odcs.get("kind") == "DataContract" and odcs.get("apiVersion", "").startswith("v3")


def is_open_data_product_standard(odcs: dict) -> bool:
    """
    Check if the given dictionary is an open data product standard.

    Args:
        odcs (dict): The dictionary to check.

    Returns:
        bool: True if the dictionary is an open data product standard, False otherwise.
    """
    return odcs.get("kind") == "DataProduct" and odcs.get("apiVersion", "").startswith("v1")


def is_closed_schema(schema_object: SchemaObject) -> bool:
    """Whether the schema lists every top-level field of its data: the custom property `additionalProperties: false`."""
    value = next((c.value for c in schema_object.customProperties or [] if c.property == "additionalProperties"), None)
    return value is False or str(value).strip().lower() == "false"
