import json
from itertools import chain, count
from typing import Any, List, Optional, Union

from open_data_contract_standard.model import SchemaObject, SchemaProperty

from datacontract.export.exporter import Exporter, _check_schema_name_for_export
from datacontract.model.enum_values import get_enum_values
from datacontract.model.map_type import get_map_value
from datacontract.model.vector_type import is_double


class AvroExporter(Exporter):
    def export(self, data_contract, schema_name, server, sql_server_type, export_args) -> str:
        model_name, model_value = _check_schema_name_for_export(data_contract, schema_name, self.export_format)
        return to_avro_schema_json(model_name, model_value)


def to_avro_schema(model_name: str, model: SchemaObject) -> dict:
    namespace = _get_config_value(model, "namespace")
    schema = to_avro_record(model_name, model.properties or [], model.description, namespace)
    aliases = _get_config_value(model, "avroAliases")
    if aliases is not None:
        schema["aliases"] = [aliases] if isinstance(aliases, str) else aliases
    _make_names_unique(schema, "", namespace, set())
    return schema


def _make_names_unique(avro_type: Any, parent: str, namespace: Optional[str], taken: set) -> None:
    """Avro allows one definition per name, while ODCS properties may share theirs, such as an address in two objects.

    The first definition keeps its name. Each further one gets the name of the record around it as a prefix.
    """
    if isinstance(avro_type, list):
        for branch in avro_type:
            _make_names_unique(branch, parent, namespace, taken)
    elif isinstance(avro_type, dict) and avro_type.get("type") in ("record", "enum"):
        namespace = avro_type.get("namespace", namespace)
        name = avro_type["name"]
        prefixed = f"{parent}_{name}"
        candidates = chain([name, prefixed], (f"{prefixed}_{number}" for number in count(2)))
        name = next(candidate for candidate in candidates if (namespace, candidate) not in taken)
        taken.add((namespace, name))
        avro_type["name"] = name
        for field in avro_type.get("fields", []):
            _make_names_unique(field["type"], name, namespace, taken)
    elif isinstance(avro_type, dict):
        for element in ("items", "values"):
            _make_names_unique(avro_type.get(element), parent, namespace, taken)


def to_avro_schema_json(model_name: str, model: SchemaObject) -> str:
    schema = to_avro_schema(model_name, model)
    return json.dumps(schema, indent=2, sort_keys=False)


def to_avro_record(
    name: str, properties: List[SchemaProperty], description: Optional[str], namespace: Optional[str]
) -> dict:
    schema = {"type": "record", "name": name}
    if description is not None:
        schema["doc"] = description
    if namespace is not None:
        schema["namespace"] = namespace
    schema["fields"] = to_avro_fields(properties)
    return schema


def to_avro_fields(properties: List[SchemaProperty]) -> list:
    result = []
    for prop in properties:
        result.append(to_avro_field(prop))
    return result


def _get_config_value(obj: Union[SchemaObject, SchemaProperty], key: str) -> Optional[Any]:
    """Get a custom property value."""
    if obj.customProperties is None:
        return None
    for cp in obj.customProperties:
        if cp.property == key:
            return cp.value
    return None


def _get_logical_type_option(prop: SchemaProperty, key: str):
    """Get a logical type option value."""
    if prop.logicalTypeOptions is None:
        return None
    return prop.logicalTypeOptions.get(key)


def _parse_default_value(value: str):
    """Parse a default value string to its proper type (bool, int, float, or string)."""
    if value.lower() == "true":
        return True
    if value.lower() == "false":
        return False
    if value.lower() == "null":
        return None
    # Try parsing as int
    try:
        return int(value)
    except ValueError:
        pass
    # Try parsing as float
    try:
        return float(value)
    except ValueError:
        pass
    # Return as string
    return value


def to_avro_field(prop: SchemaProperty) -> dict:
    avro_field = {"name": prop.physicalName or prop.name}
    if prop.description is not None:
        avro_field["doc"] = prop.description
    is_required_avro = prop.required if prop.required is not None else True
    avro_type = to_avro_type(prop)
    avro_field["type"] = avro_type if is_required_avro else ["null", avro_type]

    # Handle enum types - both required and optional
    avro_config_type = _get_config_value(prop, "avroType")

    if avro_type == "enum" or (isinstance(avro_field["type"], list) and "enum" in avro_field["type"]):
        enum_def = _to_avro_enum(prop)
        if is_required_avro:
            avro_field["type"] = enum_def
        else:
            # Replace "enum" with the full enum definition in the union
            avro_field["type"] = ["null", enum_def]

    avro_default = _get_config_value(prop, "avroDefault")
    if avro_default is not None:
        if avro_config_type != "enum":
            # Parse the default value to its proper type
            avro_field["default"] = _parse_default_value(avro_default)

    aliases = _get_config_value(prop, "avroAliases")
    if aliases is not None:
        avro_field["aliases"] = [aliases] if isinstance(aliases, str) else aliases

    return avro_field


def _to_avro_enum(prop: SchemaProperty) -> dict:
    return {
        "type": "enum",
        "name": prop.businessName or prop.name,
        "symbols": get_enum_values(prop) or [],
    }


def _to_avro_element_type(prop: SchemaProperty, default_name: str) -> Union[str, dict]:
    """The type of array items or map values, which need a name in Avro but often have none in ODCS."""
    if not prop.name:
        prop = prop.model_copy(update={"name": default_name})
    avro_type = to_avro_type(prop)
    return _to_avro_enum(prop) if avro_type == "enum" else avro_type


def _to_avro_map_type(prop: SchemaProperty) -> Union[str, dict]:
    """An Avro map (string keys).

    The ``values`` custom property, an Avro type or union such as ``["string", "long"]``
    that ODCS cannot express, wins over the property's ``map`` block.
    """
    values_type = _get_config_value(prop, "values")
    if values_type:
        if isinstance(values_type, str):
            # Parse JSON array if values is a string like '["string", "long"]'
            import json

            try:
                values_type = json.loads(values_type)
            except (json.JSONDecodeError, TypeError):
                pass
        return {"type": "map", "values": values_type}
    value = get_map_value(prop)
    if value is not None:
        return {"type": "map", "values": _to_avro_element_type(value, f"{prop.name}_value")}
    return "bytes"


def to_avro_type(prop: SchemaProperty) -> Union[str, dict]:
    avro_logical_type = _get_config_value(prop, "avroLogicalType")
    avro_type = _get_config_value(prop, "avroType")

    if avro_logical_type and avro_type:
        return {"type": avro_type, "logicalType": avro_logical_type}
    if avro_logical_type:
        if avro_logical_type in [
            "timestamp-millis",
            "timestamp-micros",
            "local-timestamp-millis",
            "local-timestamp-micros",
            "time-micros",
        ]:
            return {"type": "long", "logicalType": avro_logical_type}
        if avro_logical_type in ["time-millis", "date"]:
            return {"type": "int", "logicalType": avro_logical_type}
    if avro_type:
        return avro_type

    # Use physicalType for more specific type mappings, fall back to logicalType
    physical_type = prop.physicalType.lower() if prop.physicalType else None
    field_type = prop.logicalType

    # A property declared as an enum with allowed values becomes an Avro enum
    if physical_type == "enum" and get_enum_values(prop):
        return "enum"

    # Handle specific physical types that need special treatment
    if physical_type in ["float"]:
        return "float"
    elif physical_type in ["double"]:
        return "double"
    elif physical_type in ["long", "bigint"]:
        return "long"
    elif physical_type in ["decimal"]:
        typeVal = {"type": "bytes", "logicalType": "decimal"}
        # Read precision/scale from customProperties
        scale = _get_config_value(prop, "scale")
        precision = _get_config_value(prop, "precision")
        if scale is not None:
            typeVal["scale"] = int(scale)
        if precision is not None:
            typeVal["precision"] = int(precision)
        return typeVal
    elif physical_type in ["map"] or (field_type and field_type.lower() == "map"):
        return _to_avro_map_type(prop)
    elif physical_type in ["timestamp_ntz"]:
        return {"type": "long", "logicalType": "local-timestamp-millis"}

    if field_type is None:
        return "null"
    if field_type.lower() in ["string", "varchar", "text"]:
        return "string"
    elif field_type.lower() in ["number", "numeric"]:
        # https://avro.apache.org/docs/1.11.1/specification/#decimal
        return "bytes"
    elif field_type.lower() in ["decimal"]:
        typeVal = {"type": "bytes", "logicalType": "decimal"}
        # Read precision/scale from customProperties
        scale = _get_config_value(prop, "scale")
        precision = _get_config_value(prop, "precision")
        if scale is not None:
            typeVal["scale"] = int(scale)
        if precision is not None:
            typeVal["precision"] = int(precision)
        return typeVal
    elif field_type.lower() in ["float"]:
        return "float"
    elif field_type.lower() in ["double"]:
        return "double"
    elif field_type.lower() in ["integer", "int"]:
        return "int"
    elif field_type.lower() in ["long", "bigint"]:
        return "long"
    elif field_type.lower() in ["boolean"]:
        return "boolean"
    elif field_type.lower() in ["timestamp", "timestamp_tz"]:
        return {"type": "long", "logicalType": "timestamp-millis"}
    elif field_type.lower() in ["timestamp_ntz"]:
        return {"type": "long", "logicalType": "local-timestamp-millis"}
    elif field_type.lower() in ["date"]:
        return {"type": "int", "logicalType": "date"}
    elif field_type.lower() in ["time"]:
        return "long"
    elif field_type.lower() in ["object", "record", "struct"]:
        namespace = _get_config_value(prop, "namespace")
        return to_avro_record(prop.name, prop.properties or [], prop.description, namespace)
    elif field_type.lower() in ["binary"]:
        return "bytes"
    elif field_type.lower() in ["array"]:
        if prop.items:
            return {"type": "array", "items": _to_avro_element_type(prop.items, f"{prop.name}_item")}
        return {"type": "array", "items": "string"}
    elif field_type.lower() == "vector":
        return {"type": "array", "items": "double" if is_double(prop) else "float"}
    elif field_type.lower() in ["null"]:
        return "null"
    else:
        return "bytes"
