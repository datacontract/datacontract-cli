import os.path

import pyarrow
from open_data_contract_standard.model import OpenDataContractStandard
from pyarrow import parquet

from datacontract.imports.importer import Importer
from datacontract.imports.odcs_helper import (
    create_odcs,
    create_property,
    create_schema_object,
)
from datacontract.model.exceptions import DataContractException


class ParquetImporter(Importer):
    def import_source(self, source: str, import_args: dict) -> OpenDataContractStandard:
        return import_parquet(source)


def import_parquet(source: str) -> OpenDataContractStandard:
    """Import a Parquet file and create an ODCS data contract."""
    # use filename as schema name, remove .parquet suffix, avoid breaking the yaml output by replacing dots
    schema_name = os.path.basename(source).removesuffix(".parquet").replace(".", "_")

    properties = []

    arrow_schema = parquet.read_schema(source)
    for field_name in arrow_schema.names:
        parquet_field = arrow_schema.field(field_name)
        properties.append(map_pyarrow_field_to_property(parquet_field, field_name))

    odcs = create_odcs()
    schema_obj = create_schema_object(
        name=schema_name,
        physical_type="parquet",
        properties=properties,
    )
    odcs.schema_ = [schema_obj]

    return odcs


def map_pyarrow_field_to_property(pyarrow_field: pyarrow.Field, field_name: str):
    """Map a PyArrow field to an ODCS SchemaProperty."""
    prop = _build_property(pyarrow_field, field_name)
    if not pyarrow_field.nullable:
        prop.required = True
    return prop


def _build_property(pyarrow_field: pyarrow.Field, field_name: str):
    if pyarrow.types.is_boolean(pyarrow_field.type):
        return create_property(name=field_name, logical_type="boolean", physical_type="BOOLEAN")
    if pyarrow.types.is_int32(pyarrow_field.type):
        return create_property(name=field_name, logical_type="integer", physical_type="INT32")
    if pyarrow.types.is_int64(pyarrow_field.type):
        return create_property(name=field_name, logical_type="integer", physical_type="INT64")
    if pyarrow.types.is_integer(pyarrow_field.type):
        return create_property(name=field_name, logical_type="integer", physical_type=str(pyarrow_field.type))
    if pyarrow.types.is_float32(pyarrow_field.type):
        return create_property(name=field_name, logical_type="number", physical_type="FLOAT")
    if pyarrow.types.is_float64(pyarrow_field.type):
        return create_property(name=field_name, logical_type="number", physical_type="DOUBLE")
    if pyarrow.types.is_decimal(pyarrow_field.type):
        return create_property(
            name=field_name,
            logical_type="number",
            physical_type="DECIMAL",
            precision=pyarrow_field.type.precision,
            scale=pyarrow_field.type.scale,
        )
    if pyarrow.types.is_timestamp(pyarrow_field.type):
        return create_property(name=field_name, logical_type="timestamp", physical_type="TIMESTAMP")
    if pyarrow.types.is_date(pyarrow_field.type):
        return create_property(name=field_name, logical_type="date", physical_type="DATE")
    if pyarrow.types.is_null(pyarrow_field.type):
        return create_property(name=field_name, logical_type="string", physical_type="NULL")
    if pyarrow.types.is_binary(pyarrow_field.type):
        return create_property(name=field_name, logical_type="array", physical_type="BINARY")
    if pyarrow.types.is_string(pyarrow_field.type):
        return create_property(name=field_name, logical_type="string", physical_type="STRING")
    if pyarrow.types.is_map(pyarrow_field.type):
        return create_property(
            name=field_name,
            logical_type="map",
            physical_type="MAP",
            map_key=map_pyarrow_field_to_property(pyarrow.field("key", pyarrow_field.type.key_type), "key"),
            map_value=map_pyarrow_field_to_property(pyarrow.field("value", pyarrow_field.type.item_type), "value"),
        )
    if pyarrow.types.is_dictionary(pyarrow_field.type):
        return create_property(name=field_name, logical_type="object", physical_type="MAP")
    if pyarrow.types.is_struct(pyarrow_field.type):
        nested_properties = [
            map_pyarrow_field_to_property(child_field, child_field.name) for child_field in pyarrow_field.type
        ]
        return create_property(
            name=field_name,
            logical_type="object",
            physical_type="STRUCT",
            properties=nested_properties or None,
        )
    if pyarrow.types.is_list(pyarrow_field.type):
        return create_property(
            name=field_name,
            logical_type="array",
            physical_type="LIST",
            items=map_pyarrow_field_to_property(pyarrow_field.type.value_field, "items"),
        )
    if pyarrow.types.is_large_string(pyarrow_field.type):
        return create_property(name=field_name, logical_type="string", physical_type="LARGE_STRING")
    if pyarrow.types.is_large_binary(pyarrow_field.type):
        return create_property(name=field_name, logical_type="bytes", physical_type="LARGE_BINARY")
    if pyarrow.types.is_large_list(pyarrow_field.type):
        return create_property(
            name=field_name,
            logical_type="array",
            physical_type="LARGE_LIST",
            items=map_pyarrow_field_to_property(pyarrow_field.type.value_field, "items"),
        )
    if pyarrow.types.is_float16(pyarrow_field.type):
        return create_property(name=field_name, logical_type="number", physical_type="HALF_FLOAT")
    if pyarrow.types.is_time(pyarrow_field.type):
        return create_property(name=field_name, logical_type="time", physical_type="TIME")
    if pyarrow.types.is_duration(pyarrow_field.type):
        return create_property(name=field_name, logical_type="string", physical_type="DURATION")
    if pyarrow.types.is_fixed_size_binary(pyarrow_field.type):
        return create_property(
            name=field_name,
            logical_type="bytes",
            physical_type=f"FIXED_SIZE_BINARY({pyarrow_field.type.byte_width})",
        )
    if pyarrow.types.is_fixed_size_list(pyarrow_field.type):
        if pyarrow.types.is_floating(pyarrow_field.type.value_type):
            return create_property(
                name=field_name,
                logical_type="vector",
                physical_type=f"FIXED_SIZE_LIST<{pyarrow_field.type.value_type}, {pyarrow_field.type.list_size}>",
                dimensions=pyarrow_field.type.list_size,
                element_type="float64" if pyarrow.types.is_float64(pyarrow_field.type.value_type) else "float32",
            )
        return create_property(
            name=field_name,
            logical_type="array",
            physical_type="FIXED_SIZE_LIST",
            items=map_pyarrow_field_to_property(pyarrow_field.type.value_field, "items"),
        )

    raise DataContractException(
        type="schema",
        name="Parse parquet schema",
        reason=f"{pyarrow_field.type} currently not supported.",
        engine="datacontract-cli",
    )
