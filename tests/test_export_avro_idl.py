import re
from textwrap import dedent

import pytest
import yaml
from open_data_contract_standard.model import Description, OpenDataContractStandard, SchemaObject, SchemaProperty
from typer.testing import CliRunner

from datacontract.cli import app
from datacontract.export.avro_idl_exporter import (
    AvroIDLProtocol,
    AvroModelType,
    AvroPrimitiveField,
    AvroPrimitiveType,
    _contract_to_avro_idl_ir,
    to_avro_idl,
)
from datacontract.lint.resolve import resolve_data_contract_from_location
from datacontract.model.exceptions import DataContractException


def test_ir():
    contract = resolve_data_contract_from_location("fixtures/lint/valid_datacontract_ref.yaml", inline_references=True)
    expected = AvroIDLProtocol(
        name="OrdersLatest",
        description="Successful customer orders in the webshop.\n"
        "All orders since 2020-01-01.\n"
        "Orders with their line items are in their current state (no history included).\n",
        model_types=[
            AvroModelType(
                "orders",
                "One record per order. Includes cancelled and deleted orders.",
                [
                    AvroPrimitiveField(
                        "order_id",
                        True,
                        "An internal ID that identifies an order in the online shop.",
                        type=AvroPrimitiveType.string,
                    )
                ],
            ),
        ],
    )
    assert _contract_to_avro_idl_ir(contract) == expected


def test_avro_idl_str():
    contract = resolve_data_contract_from_location("fixtures/lint/valid_datacontract_ref.yaml", inline_references=True)
    expected = dedent(
        """
          /** Successful customer orders in the webshop.
          All orders since 2020-01-01.
          Orders with their line items are in their current state (no history included).
           */
          protocol OrdersLatest {
              /** One record per order. Includes cancelled and deleted orders. */
              record orders {
                  /** An internal ID that identifies an order in the online shop. */
                  string order_id;
              }
          }
        """
    ).strip()
    assert to_avro_idl(contract).strip() == expected


def test_avro_idl_cli_export():
    runner = CliRunner()
    result = runner.invoke(app, ["export", "avro-idl", "./fixtures/lint/valid_datacontract_ref.yaml"])
    if result.exit_code:
        print(result.output)
    assert result.exit_code == 0


def test_avro_idl_complex_type():
    odcs_yaml = """
apiVersion: v3.1.0
kind: DataContract
schema:
  - name: test_model
    description: Test model
    properties:
      - name: test_field
        logicalType: object
        required: true
        description: Complex field
        properties:
          - name: nested_field_1
            description: Primitive field
            logicalType: string
"""
    contract = OpenDataContractStandard(**yaml.safe_load(odcs_yaml))
    expected = dedent("""
    protocol Unnamed {
        /** Test model */
        record test_model {
            /** Complex field */
            record test_field_type {
                /** Primitive field */
                string? nested_field_1;
            }
            /** Complex field */
            test_field_type test_field;
        }
    }
    """).strip()
    assert to_avro_idl(contract).strip() == expected


def test_avro_idl_array_type():
    odcs_yaml = """
apiVersion: v3.1.0
kind: DataContract
schema:
  - name: test_model
    description: Test model
    properties:
      - name: test_field
        logicalType: array
        description: Array field
        items:
          name: item
          logicalType: object
          description: Record field
          properties:
            - name: nested_field_1
              logicalType: string
              description: Primitive field
"""
    contract = OpenDataContractStandard(**yaml.safe_load(odcs_yaml))
    expected = dedent("""
    protocol Unnamed {
        /** Test model */
        record test_model {
            /** Record field */
            record test_field_type {
                /** Primitive field */
                string? nested_field_1;
            }
            /** Array field */
            array<test_field_type?>? test_field;
        }
    }
    """).strip()
    assert to_avro_idl(contract).strip() == expected


@pytest.mark.parametrize("end", ["*/", "**/", "*\\u002f", "\\u002a\\u002f", "\\\\\\uu002a/"])
def test_a_description_cannot_end_its_doc_comment(end):
    def contract(description):
        return OpenDataContractStandard(
            apiVersion="v3.1.0",
            kind="DataContract",
            name="orders",
            description=Description(purpose=description),
            schema=[
                SchemaObject(
                    name="orders",
                    description=description,
                    properties=[
                        SchemaProperty(name="order_id", logicalType="string", description=description),
                        SchemaProperty(
                            name="customer",
                            logicalType="object",
                            description=description,
                            properties=[SchemaProperty(name="id", logicalType="string", description=description)],
                        ),
                    ],
                )
            ],
        )

    idl = to_avro_idl(contract(f"Order id {end} string DCLI_BENIGN_MARKER_FIELD; /**"))

    expected = re.sub(r"/\*\*.*?\*/", "", to_avro_idl(contract("Order id")), flags=re.S)
    # Avro IDL before 1.12 decodes \uXXXX escapes, after an odd number of backslashes, before it reads a comment.
    java_decoded = re.sub(r"(?<!\\)((?:\\\\)*)\\u+([0-9a-fA-F]{4})", lambda m: m[1] + chr(int(m[2], 16)), idl)
    for text in (idl, java_decoded):
        assert re.sub(r"/\*\*.*?\*/", "", text, flags=re.S) == expected


@pytest.mark.parametrize("name", ["x; string DCLI_BENIGN_MARKER_FIELD", "x\n}", "order-id", "x/**/"])
def test_a_name_that_is_not_an_identifier_is_refused(name):
    for schema, subject in (
        (
            SchemaObject(name=name, properties=[SchemaProperty(name="a", logicalType="string")]),
            f"The name of schema {name!r}",
        ),
        (
            SchemaObject(name="orders", properties=[SchemaProperty(name=name, logicalType="string")]),
            f"The name of property {name!r} of schema 'orders'",
        ),
        (
            SchemaObject(
                name="orders",
                properties=[
                    SchemaProperty(
                        name="o", logicalType="object", properties=[SchemaProperty(name=name, logicalType="string")]
                    )
                ],
            ),
            f"The name of property {name!r} of property 'o' of schema 'orders'",
        ),
        (
            SchemaObject(
                name="orders",
                properties=[SchemaProperty(name=name, logicalType="array", items=SchemaProperty(logicalType="string"))],
            ),
            f"The name of property {name!r} of schema 'orders'",
        ),
    ):
        contract = OpenDataContractStandard(apiVersion="v3.1.0", kind="DataContract", schema=[schema])

        with pytest.raises(
            DataContractException, match=re.escape(f"{subject} cannot be written as an Avro IDL identifier.")
        ):
            to_avro_idl(contract)


def test_a_record_name_may_be_qualified_with_a_namespace():
    schema = SchemaObject(name="sales.orders", properties=[SchemaProperty(name="id", logicalType="string")])
    contract = OpenDataContractStandard(apiVersion="v3.1.0", kind="DataContract", schema=[schema])

    assert "    record sales.orders {\n" in to_avro_idl(contract)


@pytest.mark.parametrize("name", ["sales.orders {", "a..b", ".orders", "orders."])
def test_a_qualified_record_name_is_refused_unless_each_part_is_an_identifier(name):
    schema = SchemaObject(name=name, properties=[SchemaProperty(name="id", logicalType="string")])
    contract = OpenDataContractStandard(apiVersion="v3.1.0", kind="DataContract", schema=[schema])

    with pytest.raises(DataContractException, match=re.escape(f"The name of schema {name!r} cannot be written")):
        to_avro_idl(contract)


def test_a_field_name_is_refused_when_qualified():
    schema = SchemaObject(name="orders", properties=[SchemaProperty(name="sales.id", logicalType="string")])
    contract = OpenDataContractStandard(apiVersion="v3.1.0", kind="DataContract", schema=[schema])

    with pytest.raises(
        DataContractException, match="The name of property 'sales.id' of schema 'orders' cannot be written"
    ):
        to_avro_idl(contract)


@pytest.mark.parametrize(
    "name, protocol",
    [
        ("orders-pii", "Orders-Pii"),
        ("x { record DCLI_BENIGN_MARKER_RECORD", "XRecordDcli_Benign_Marker_Record"),
        ("orders (latest) { record DCLI_BENIGN_MARKER_RECORD {} } //", "OrdersLatestRecordDcli_Benign_Marker_Record"),
    ],
)
def test_the_protocol_name_is_made_of_the_words_of_the_contract_name(name, protocol):
    contract = OpenDataContractStandard(apiVersion="v3.1.0", kind="DataContract", name=name)

    assert to_avro_idl(contract) == f"protocol {protocol} {{\n}}\n"
