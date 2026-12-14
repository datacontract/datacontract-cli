import json

import avro.schema
from datacontract_specification.model import DataContractSpecification
from open_data_contract_standard.model import CustomProperty, EnumValue, MapDefinition, SchemaObject, SchemaProperty
from typer.testing import CliRunner

from datacontract.cli import app
from datacontract.export.avro_exporter import to_avro_schema_json
from datacontract.imports.dcs_importer import convert_dcs_to_odcs

# logging.basicConfig(level=logging.DEBUG, force=True)


def test_cli():
    runner = CliRunner()
    result = runner.invoke(app, ["export", "avro", "./fixtures/avro/export/datacontract.yaml"])
    assert result.exit_code == 0


def test_to_avro_schema():
    dcs = DataContractSpecification.from_file("fixtures/avro/export/datacontract.yaml")
    data_contract = convert_dcs_to_odcs(dcs)
    with open("fixtures/avro/export/orders_with_datefields.avsc") as file:
        expected_avro_schema = file.read()

    model = data_contract.schema_[0]
    result = to_avro_schema_json(model.name, model)

    assert json.loads(result) == json.loads(expected_avro_schema)


def test_to_avro_schema_with_logical_types():
    dcs = DataContractSpecification.from_file("fixtures/avro/export/datacontract_logicalType.yaml")
    data_contract = convert_dcs_to_odcs(dcs)
    with open("fixtures/avro/export/datacontract_logicalType.avsc") as file:
        expected_avro_schema = file.read()

    model = data_contract.schema_[0]
    result = to_avro_schema_json(model.name, model)

    assert json.loads(result) == json.loads(expected_avro_schema)


def test_to_avro_schema_with_required():
    dcs = DataContractSpecification.from_file("fixtures/avro/export/datacontract_test_required.yaml")
    data_contract = convert_dcs_to_odcs(dcs)
    with open("fixtures/avro/export/datacontract_test_required.avsc") as file:
        expected_avro_schema = file.read()

    model = data_contract.schema_[0]
    result = to_avro_schema_json(model.name, model)

    assert json.loads(result) == json.loads(expected_avro_schema)


def test_to_avro_schema_enum():
    dcs = DataContractSpecification.from_file("fixtures/avro/export/datacontract_enum.yaml")
    data_contract = convert_dcs_to_odcs(dcs)
    with open("fixtures/avro/export/datacontract_enum.avsc") as file:
        expected_avro_schema = file.read()

    model = data_contract.schema_[0]
    result = to_avro_schema_json(model.name, model)

    assert json.loads(result) == json.loads(expected_avro_schema)


def test_to_decimal_type():
    dcs = DataContractSpecification.from_file("fixtures/avro/export/datacontract_decimal.yaml")
    data_contract = convert_dcs_to_odcs(dcs)
    with open("fixtures/avro/export/datacontract_decimal.avsc") as file:
        expected_avro_schema = file.read()

    model = data_contract.schema_[0]
    result = to_avro_schema_json(model.name, model)

    assert json.loads(result) == json.loads(expected_avro_schema)


def test_to_field_namespace():
    dcs = DataContractSpecification.from_file("fixtures/avro/export/datacontract_test_field_namespace.yaml")
    data_contract = convert_dcs_to_odcs(dcs)
    with open("fixtures/avro/export/datacontract_test_field_namespace.avsc") as file:
        expected_avro_schema = file.read()

    model = data_contract.schema_[0]
    result = to_avro_schema_json(model.name, model)

    assert json.loads(result) == json.loads(expected_avro_schema)


def test_to_field_map():
    dcs = DataContractSpecification.from_file("fixtures/avro/export/datacontract_test_field_map.yaml")
    data_contract = convert_dcs_to_odcs(dcs)
    with open("fixtures/avro/export/datacontract_test_field_map.avsc") as file:
        expected_avro_schema = file.read()

    model = data_contract.schema_[0]
    result = to_avro_schema_json(model.name, model)

    assert json.loads(result) == json.loads(expected_avro_schema)


def test_to_avro_schema_uses_physical_name():
    schema = SchemaObject(
        name="equipment",
        properties=[
            SchemaProperty(name="Equipment Name", physicalName="name", logicalType="string", required=True),
            SchemaProperty(name="location", logicalType="string", required=False),
        ],
    )

    result = json.loads(to_avro_schema_json("equipment", schema))

    # physicalName wins over the logical name; falls back to name when unset
    field_names = [field["name"] for field in result["fields"]]
    assert field_names == ["name", "location"]


def test_to_field_float():
    dcs = DataContractSpecification.from_file("fixtures/avro/export/datacontract_test_field_float.yaml")
    data_contract = convert_dcs_to_odcs(dcs)
    with open("fixtures/avro/export/datacontract_test_field_float.avsc") as file:
        expected_avro_schema = file.read()

    model = data_contract.schema_[0]
    result = to_avro_schema_json(model.name, model)

    assert json.loads(result) == json.loads(expected_avro_schema)


def _export_valid_avro(*properties: SchemaProperty) -> dict:
    """Export the properties as record `orders`, check it with the Avro library and return the field types."""
    result = to_avro_schema_json("orders", SchemaObject(name="orders", properties=list(properties)))
    avro.schema.parse(result)
    return {field["name"]: field["type"] for field in json.loads(result)["fields"]}


def _object(name: str | None, *names: str) -> SchemaProperty:
    properties = [SchemaProperty(name=n, logicalType="string", required=True) for n in names]
    return SchemaProperty(name=name, logicalType="object", required=True, properties=properties)


def _record(name: str, *names: str) -> dict:
    return {"type": "record", "name": name, "fields": [{"name": n, "type": "string"} for n in names]}


def test_to_avro_schema_array_items_without_name():
    status = SchemaProperty(logicalType="string", physicalType="enum", enum=[EnumValue(value="NEW")])

    types = _export_valid_avro(
        SchemaProperty(name="lines", logicalType="array", required=True, items=_object(None, "sku")),
        SchemaProperty(name="states", logicalType="array", required=True, items=status),
    )

    assert types["lines"] == {"type": "array", "items": _record("lines_item", "sku")}
    assert types["states"] == {
        "type": "array",
        "items": {"type": "enum", "name": "states_item", "symbols": ["NEW"]},
    }


def test_to_avro_schema_same_name_in_two_objects():
    customer, supplier = _object("customer"), _object("supplier")
    customer.properties = [_object("address", "street")]
    supplier.properties = [_object("address", "street", "city")]

    types = _export_valid_avro(customer, supplier)

    assert types["customer"]["fields"] == [{"name": "address", "type": _record("address", "street")}]
    assert types["supplier"]["fields"] == [{"name": "address", "type": _record("supplier_address", "street", "city")}]


def test_to_avro_schema_same_name_again_and_again():
    nested = _object("orders", "id")
    nested.properties.append(_object("orders", "code"))
    nested.required = False
    other_namespace = _object("orders", "id")
    other_namespace.customProperties = [CustomProperty(property="namespace", value="com.example")]
    latest = MapDefinition(key=SchemaProperty(logicalType="string"), value=_object("orders", "note"))

    types = _export_valid_avro(
        nested,
        SchemaProperty(name="history", logicalType="array", required=True, items=_object("orders", "note")),
        SchemaProperty(name="latest", logicalType="map", required=True, map=latest),
        SchemaProperty(name="external", logicalType="array", required=True, items=other_namespace),
    )

    assert types["orders"][1]["name"] == "orders_orders"
    assert types["orders"][1]["fields"][1]["type"]["name"] == "orders_orders_orders"
    assert types["history"]["items"]["name"] == "orders_orders_2"
    assert types["latest"]["values"]["name"] == "orders_orders_3"
    # The name is still free in another namespace
    assert types["external"]["items"]["name"] == "orders"
