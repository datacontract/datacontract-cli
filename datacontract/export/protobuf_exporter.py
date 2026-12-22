import re
from typing import List, Optional

from open_data_contract_standard.model import OpenDataContractStandard, SchemaProperty

from datacontract.export.exporter import Exporter
from datacontract.model.exceptions import DataContractException
from datacontract.model.map_type import get_map_key, get_map_value
from datacontract.model.vector_type import is_double

OBJECT_TYPES: set = {"object", "record", "struct"}

# A valid proto package is a dot-separated sequence of identifiers.
_PROTO_PACKAGE_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*")
_PROTO_IDENTIFIER_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class ProtoBufExporter(Exporter):
    def export(self, data_contract, schema_name, server, sql_server_type, export_args) -> str:
        """Exports data contract to Protobuf format."""
        proto = to_protobuf(data_contract)
        return proto


def _get_config_value(prop: SchemaProperty, key: str) -> Optional[str]:
    """Get a custom property value from customProperties."""
    if prop.customProperties is None:
        return None
    for cp in prop.customProperties:
        if cp.property == key:
            return cp.value
    return None


def _get_logical_type_option(prop: SchemaProperty, key: str):
    """Get a logical type option value."""
    if prop.logicalTypeOptions is None:
        return None
    return prop.logicalTypeOptions.get(key)


def _get_proto_package_name(data_contract: OpenDataContractStandard) -> str:
    """
    Returns the Protobuf package name from the contract's customProperties
    ("protoPackageName"), falling back to "example".
    """
    if data_contract.customProperties is None:
        return "example"
    for cp in data_contract.customProperties:
        if cp.property == "protoPackageName" and cp.value:
            if not _PROTO_PACKAGE_PATTERN.fullmatch(cp.value):
                raise DataContractException(
                    type="protobuf-export",
                    name="invalid-proto-package-name",
                    reason=f"Invalid protoPackageName '{cp.value}'. "
                    "Must be a dot-separated sequence of identifiers, e.g. 'com.example.mydata'.",
                    engine="datacontract-cli",
                )
            return cp.value
    return "example"


def to_protobuf(data_contract: OpenDataContractStandard) -> str:
    """
    Generates a Protobuf file from the data contract specification.
    Scans all models for enum fields (even if the type is "string") by checking for a "values" property.
    """
    messages = ""
    enum_definitions = {}

    if data_contract.schema_ is None:
        return ""

    # Iterate over all models to generate messages and collect enum definitions.
    for schema_obj in data_contract.schema_:
        properties = schema_obj.properties or []
        for prop in properties:
            # If the field has enum values, collect them.
            if _is_enum_field(prop):
                where = f"property {prop.name!r} of schema {schema_obj.name!r}"
                enum_name = _get_enum_name(prop, where)
                enum_values = _get_enum_values(prop, where)
                if enum_values and enum_name not in enum_definitions:
                    enum_definitions[enum_name] = enum_values

        messages += to_protobuf_message(
            schema_obj.name, properties, schema_obj.description or "", f"schema {schema_obj.name!r}", 0
        )
        messages += "\n"

    # Build header with syntax and package declarations.
    header = 'syntax = "proto3";\n\n'
    package: str = _get_proto_package_name(data_contract)
    header += f"package {package};\n\n"

    # Append enum definitions before messages.
    for enum_name, enum_values in enum_definitions.items():
        header += f"// Enum for {enum_name}\n"
        header += f"enum {enum_name} {{\n"
        # Only iterate if enum_values is a dictionary.
        if isinstance(enum_values, dict):
            for enum_const, value in sorted(enum_values.items(), key=lambda item: item[1]):
                # Enum values are data, such as "in progress" or "1", so they are rewritten into identifiers.
                normalized_const = re.sub(r"[^A-Z0-9_]", "_", str(enum_const).upper())
                if not re.match(r"[A-Z_]", normalized_const):
                    normalized_const = "_" + normalized_const
                header += f"  {normalized_const} = {value};\n"
        else:
            header += f"  // Warning: Enum values for {enum_name} are not a dictionary\n"
        header += "}\n\n"

    return header + messages


def _is_array_of_objects(prop: SchemaProperty) -> bool:
    """Check if property is an array of objects."""
    return (
        prop.logicalType
        and prop.logicalType.lower() == "array"
        and prop.items
        and prop.items.logicalType
        and prop.items.logicalType.lower() in OBJECT_TYPES
    )


def _is_enum_field(prop: SchemaProperty) -> bool:
    """
    Returns True if the field declares allowed values: an ODCS ``enum`` or a non-empty
    "enumValues" custom property (name -> number).
    """
    return any(entry.value is not None for entry in prop.enum or []) or bool(_get_config_value(prop, "enumValues"))


def _get_enum_name(prop: SchemaProperty, where: str) -> str:
    """
    Returns the enum name either from the field's "enum_name" or derived from the field name.
    Uses UpperCamelCase formatting.
    """
    enum_name = _get_config_value(prop, "enum_name")
    if enum_name:
        return _snake_to_upper_camel(enum_name, f"The enum_name {enum_name!r} of {where}")
    return _snake_to_upper_camel(prop.name, f"The name of {where}")


def _get_enum_values(prop: SchemaProperty, where: str) -> dict:
    """
    Returns the enum constants of the field as name -> number.

    The "enumValues" custom property carries the numbers a protobuf import found. An ODCS
    ``enum`` uses each entry's ``id`` when it is a number, and the position otherwise.
    """
    values = _get_config_value(prop, "enumValues")
    if values and isinstance(values, dict):
        for name, number in values.items():
            if isinstance(number, bool) or not re.fullmatch(r"-?[0-9]+", str(number)):
                raise DataContractException(
                    type="protobuf-export",
                    name="invalid-proto-enum-number",
                    reason=f"The number {number!r} of the enum value {name!r} of {where} cannot be written as a "
                    "Protobuf enum number.",
                    engine="datacontract-cli",
                )
        return {name: int(number) for name, number in values.items()}
    if prop.enum:
        result = {}
        for position, entry in enumerate(prop.enum):
            if entry.value is None:
                continue
            number = int(entry.id) if entry.id is not None and str(entry.id).lstrip("-").isdigit() else position
            result[str(entry.value)] = number
        return result
    return {}


def _snake_to_upper_camel(name: str, subject: str) -> str:
    """
    Convert snake_case to UpperCamelCase, and refuse a result that is not a Protobuf identifier.
    Preserves existing capitalization in parts.

    Examples:
      "fsa_room" -> "FsaRoom"
      "FsaRegister" -> "FsaRegister" (already in UpperCamelCase)
      "simple_obj" -> "SimpleObj"
    """
    # Leave a name as it is when already UpperCamelCase (first letter uppercase, no underscores)
    if name and not (name[0].isupper() and "_" not in name):
        # Capitalize each part while preserving internal capitalization
        name = "".join(part[0].upper() + part[1:] if part else "" for part in name.split("_"))
    return _proto_identifier(name, subject)


def _proto_identifier(name: str, subject: str) -> str:
    if not _PROTO_IDENTIFIER_PATTERN.fullmatch(name or ""):
        raise DataContractException(
            type="protobuf-export",
            name="invalid-proto-identifier",
            reason=f"{subject} cannot be written as a Protobuf identifier.",
            engine="datacontract-cli",
        )
    return name


def _get_type_name(prop: SchemaProperty, where: str) -> str:
    """
    Get appropriate message/enum type name in UpperCamelCase.
    Used for message declarations and field type references.
    """
    # For enums
    if _is_enum_field(prop):
        return _get_enum_name(prop, where)

    # For objects inside arrays
    if _is_array_of_objects(prop):
        # If explicit name is provided in items.name
        if hasattr(prop.items, "name") and prop.items.name:
            # Normalize items.name the same way as message declarations
            return _snake_to_upper_camel(prop.items.name, f"The items name {prop.items.name!r} of {where}")

    return _snake_to_upper_camel(prop.name, f"The name of {where}")


def _should_create_nested_message(prop: SchemaProperty) -> bool:
    """
    Check if we need to create a nested message for this property.
    Returns True for objects and arrays of objects.
    """
    if not prop.logicalType:
        return False

    lower_type = prop.logicalType.lower()

    # Regular object
    if lower_type in OBJECT_TYPES:
        return True

    # Array of objects
    if _is_array_of_objects(prop):
        return True

    return False


def _get_nested_properties(prop: SchemaProperty) -> Optional[List[SchemaProperty]]:
    """
    Get properties for nested message.
    Returns None if no nested properties.
    """
    if prop.logicalType and prop.logicalType.lower() in OBJECT_TYPES:
        return prop.properties or []

    if _is_array_of_objects(prop):
        return prop.items.properties or []

    return None


def _get_nested_description(prop: SchemaProperty) -> str:
    """
    Get description for nested message.
    """
    if prop.logicalType and prop.logicalType.lower() in OBJECT_TYPES:
        return prop.description or ""

    if _is_array_of_objects(prop):
        return prop.items.description or ""

    return ""


def _get_primitive_type(prop: SchemaProperty) -> str:
    """
    Get Protobuf type for primitive fields.
    Handles recursive type resolution for arrays of primitives.
    """
    field_type = prop.logicalType or ""
    lower_type = field_type.lower()

    if lower_type in ["string", "varchar", "text"]:
        return "string"
    if lower_type in ["timestamp", "timestamp_tz", "timestamp_ntz", "date", "time"]:
        return "string"
    if lower_type in ["number", "decimal", "numeric"]:
        return "double"
    if lower_type in ["float", "double"]:
        return lower_type
    if lower_type in ["integer", "int"]:
        return "int32"
    if lower_type in ["long", "bigint"]:
        return "int64"
    if lower_type in ["boolean"]:
        return "bool"
    if lower_type in ["bytes"]:
        return "bytes"

    # Recursive handling for arrays of primitives
    if lower_type == "array" and prop.items:
        return _get_primitive_type(prop.items)

    return "string"  # Fallback for unrecognized types


def _get_field_type(prop: SchemaProperty, where: str) -> str:
    """
    Get Protobuf type for field (string, int32, repeated TypeName, etc).
    Combines repeated keyword with type name for arrays.
    """
    field_type = prop.logicalType or ""
    lower_type = field_type.lower()

    # Handle arrays
    if lower_type == "array":
        if prop.items:
            items_type = prop.items.logicalType or ""
            items_lower_type = items_type.lower()

            # If array contains objects
            if items_lower_type in OBJECT_TYPES:
                type_name = _get_type_name(prop, where)  # e.g., FsaRoom
                return f"repeated {type_name}"
            else:
                # For primitive types
                primitive_type = _get_primitive_type(prop.items)
                return f"repeated {primitive_type}"
        else:
            return "repeated string"  # Default array type

    # A vector is a repeated float
    if lower_type == "vector":
        return "repeated double" if is_double(prop) else "repeated float"

    # Handle maps: protobuf keys are scalar; an object value becomes a nested message
    if lower_type == "map":
        key, value = get_map_key(prop), get_map_value(prop)
        key_type = _get_primitive_type(key) if key is not None else "string"
        if value is not None and value.logicalType and value.logicalType.lower() in OBJECT_TYPES:
            value_type = _get_type_name(prop, where)
        else:
            value_type = _get_primitive_type(value) if value is not None else "string"
        return f"map<{key_type}, {value_type}>"

    # Handle regular objects
    if lower_type in OBJECT_TYPES:
        type_name = _get_type_name(prop, where)  # e.g., SimpleObj
        return type_name

    # Handle enums
    if _is_enum_field(prop):
        return _get_enum_name(prop, where)

    # Handle primitive types
    return _get_primitive_type(prop)


def to_protobuf_message(
    model_name: str, properties: List[SchemaProperty], description: str, where: str, indent_level: int = 0
) -> str:
    """
    Generates a Protobuf message definition from the model's fields.
    Handles nested messages for complex types recursively.
    `where` names the schema or property the message is made of, as the contract writes it.
    """
    result = _comment(description, indent_level)

    # Message name always in UpperCamelCase
    message_name = _snake_to_upper_camel(model_name, f"The name of {where}")
    result += f"{indent(indent_level)}message {message_name} {{\n"

    # Phase 1: Create all nested messages
    for prop in properties:
        if _should_create_nested_message(prop):
            prop_where = f"property {prop.name!r} of {where}"
            type_name = _get_type_name(prop, prop_where)  # UpperCamelCase
            nested_props = _get_nested_properties(prop)
            nested_desc = _get_nested_description(prop)

            if nested_props is not None:
                nested_message = to_protobuf_message(type_name, nested_props, nested_desc, prop_where, indent_level + 1)
                result += nested_message + "\n"

    # Phase 2: Create all fields
    pinned_numbers = _get_pinned_field_numbers(model_name, properties)
    taken = set(pinned_numbers.values())
    number = 0
    for prop in properties:
        if prop.name in pinned_numbers:
            field_number = pinned_numbers[prop.name]
        else:
            number += 1
            while number in taken:
                number += 1
            field_number = number
        prop_where = f"property {prop.name!r} of {where}"
        field_name = _proto_identifier(prop.name, f"The name of {prop_where}")  # snake_case (preserve as in YAML)
        field_decl = _get_field_declaration(prop, prop_where)

        result += _comment(prop.description or "", indent_level + 1)
        result += f"{indent(indent_level + 1)}{field_decl} {field_name} = {field_number};\n"

    result += f"{indent(indent_level)}}}\n"
    return result


def _get_pinned_field_numbers(model_name: str, properties: List[SchemaProperty]) -> dict:
    """
    Returns the field numbers set with the "protoFieldNumber" custom property as name -> number.
    Fields without the property are numbered by position around the pinned numbers.
    """
    pinned = {}
    for prop in properties:
        value = _get_config_value(prop, "protoFieldNumber")
        if value is None:
            continue
        if isinstance(value, bool) or not str(value).strip().isdigit() or int(value) < 1:
            raise DataContractException(
                type="protobuf-export",
                name="invalid-proto-field-number",
                reason=f"Invalid protoFieldNumber '{value}' on field '{prop.name}' of '{model_name}'. "
                "Must be a positive integer.",
                engine="datacontract-cli",
            )
        if int(value) in pinned.values():
            raise DataContractException(
                type="protobuf-export",
                name="duplicate-proto-field-number",
                reason=f"protoFieldNumber {value} is used by more than one field of '{model_name}'.",
                engine="datacontract-cli",
            )
        pinned[prop.name] = int(value)
    return pinned


def indent(indent_level: int) -> str:
    """Generate indentation string for Protobuf formatting."""
    return "  " * indent_level


def _comment(text: str, indent_level: int) -> str:
    """The text as // comments, one per line, so that no line of it is read as a declaration."""
    # protoc also ends a line comment at NUL, which splitlines() does not split at.
    return "".join(f"{indent(indent_level)}// {line}\n" for line in text.replace("\0", "\n").splitlines())


def _get_field_declaration(prop: SchemaProperty, where: str) -> str:
    """
    Returns field declaration with optional keyword if needed.
    """
    field_type = _get_field_type(prop, where)  # includes "repeated" if needed

    logical_type = (prop.logicalType or "").lower()
    is_array = logical_type == "array"

    # Add 'optional' only for non-required, non-array
    if hasattr(prop, "required") and prop.required is False and not is_array:
        return f"optional {field_type}"
    return field_type
