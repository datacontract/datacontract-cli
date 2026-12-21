import json
import re

import pytest
import yaml
from open_data_contract_standard.model import (
    CustomProperty,
    EnumValue,
    OpenDataContractStandard,
    SchemaObject,
    SchemaProperty,
)
from proto_schema_parser import ast
from proto_schema_parser.parser import Parser
from typer.testing import CliRunner

from datacontract.cli import app
from datacontract.export.protobuf_exporter import to_protobuf
from datacontract.model.exceptions import DataContractException

# logging.basicConfig(level=logging.DEBUG, force=True)


def test_cli():
    runner = CliRunner()
    result = runner.invoke(app, ["export", "protobuf", "./fixtures/protobuf/datacontract.yaml"])
    assert result.exit_code == 0


def test_to_protobuf():
    odcs_yaml = """
kind: DataContract
apiVersion: v3.1.0
id: test_protobuf
schema:
  - name: Product
    description: Details of Product.
    properties:
      - name: category
        logicalType: string
        description: Enum field category
        customProperties:
          - property: enumValues
            value:
              CATEGORY_UNKNOWN: 0
              CATEGORY_ELECTRONICS: 1
              CATEGORY_CLOTHING: 2
              CATEGORY_HOME_APPLIANCES: 3
      - name: id
        logicalType: string
        description: Field id
      - name: name
        logicalType: string
        description: Field name
      - name: price
        logicalType: number
        description: Field price
      - name: reviews
        logicalType: array
        description: List of Review
        items:
          name: item
          logicalType: string

      - name: users
        logicalType: array
        items:
          name: User
          logicalType: object
          properties:
          - name: id
            logicalType: string

      - name: geo_description
        logicalType: string
        required: false
        
      - name: tags
        logicalType: string
        description: Field tags
  - name: Review
    description: Details of Review.
    properties:
      - name: comment
        logicalType: string
        description: Field comment
      - name: rating
        logicalType: integer
        description: Field rating
      - name: user
        logicalType: string
        description: Field user
      - name: sub_review
        description: Details of sub review.
        required: False
        logicalType: object
        properties:
          - name: comment
            logicalType: string
            description: Field comment
"""
    data_contract = OpenDataContractStandard(**yaml.safe_load(odcs_yaml))

    expected_protobuf = """
syntax = "proto3";

package example;

// Enum for Category
enum Category {
  CATEGORY_UNKNOWN = 0;
  CATEGORY_ELECTRONICS = 1;
  CATEGORY_CLOTHING = 2;
  CATEGORY_HOME_APPLIANCES = 3;
}

// Details of Product.
message Product {
  message User {
    string id = 1;
  }

  // Enum field category
  Category category = 1;
  // Field id
  string id = 2;
  // Field name
  string name = 3;
  // Field price
  double price = 4;
  // List of Review
  repeated string reviews = 5;
  repeated User users = 6;
  optional string geo_description = 7;
  // Field tags
  string tags = 8;
}

// Details of Review.
message Review {
  // Details of sub review.
  message SubReview {
    // Field comment
    string comment = 1;
  }

  // Field comment
  string comment = 1;
  // Field rating
  int32 rating = 2;
  // Field user
  string user = 3;
  // Details of sub review.
  optional SubReview sub_review = 4;
}

    """.strip()
    result = to_protobuf(data_contract).strip()

    assert result == expected_protobuf


def test_to_protobuf_custom_package_name():
    odcs_yaml = """
kind: DataContract
apiVersion: v3.1.0
id: test_protobuf
customProperties:
  - property: protoPackageName
    value: com.example.product
schema:
  - name: Product
    properties:
      - name: id
        logicalType: string
"""
    data_contract = OpenDataContractStandard(**yaml.safe_load(odcs_yaml))

    result = to_protobuf(data_contract)

    assert "package com.example.product;\n" in result


def test_null_enum_entry_keeps_the_numbers_of_the_others():
    odcs_yaml = """
kind: DataContract
apiVersion: v3.2.0
id: test_protobuf
schema:
  - name: Product
    properties:
      - name: size
        logicalType: string
        enum:
          - value: S
          - value: null
          - value: M
"""
    data_contract = OpenDataContractStandard(**yaml.safe_load(odcs_yaml))

    result = to_protobuf(data_contract)

    assert "enum Size {\n  S = 0;\n  M = 2;\n}" in result


@pytest.mark.parametrize("package", ["123 not a package!", "com.example\n"])
def test_to_protobuf_invalid_package_name(package):
    odcs_yaml = f"""
kind: DataContract
apiVersion: v3.1.0
id: test_protobuf
customProperties:
  - property: protoPackageName
    value: {json.dumps(package)}
schema:
  - name: Product
    properties:
      - name: id
        logicalType: string
"""
    data_contract = OpenDataContractStandard(**yaml.safe_load(odcs_yaml))

    with pytest.raises(DataContractException):
        to_protobuf(data_contract)


def test_to_protobuf_pinned_field_numbers():
    odcs_yaml = """
kind: DataContract
apiVersion: v3.1.0
id: test_protobuf
schema:
  - name: Product
    properties:
      - name: id
        logicalType: string
        customProperties:
          - property: protoFieldNumber
            value: 7
      - name: name
        logicalType: string
      - name: price
        logicalType: number
        customProperties:
          - property: protoFieldNumber
            value: "2"
      - name: stock
        logicalType: integer
"""
    data_contract = OpenDataContractStandard(**yaml.safe_load(odcs_yaml))

    result = to_protobuf(data_contract)

    assert "string id = 7;" in result
    assert "string name = 1;" in result
    assert "double price = 2;" in result
    assert "int32 stock = 3;" in result


@pytest.mark.parametrize("value", ["0", "-1", "abc", "1.5"])
def test_to_protobuf_invalid_field_number(value):
    odcs_yaml = f"""
kind: DataContract
apiVersion: v3.1.0
id: test_protobuf
schema:
  - name: Product
    properties:
      - name: id
        logicalType: string
        customProperties:
          - property: protoFieldNumber
            value: "{value}"
"""
    data_contract = OpenDataContractStandard(**yaml.safe_load(odcs_yaml))

    with pytest.raises(DataContractException):
        to_protobuf(data_contract)


def test_to_protobuf_duplicate_field_number():
    odcs_yaml = """
kind: DataContract
apiVersion: v3.1.0
id: test_protobuf
schema:
  - name: Product
    properties:
      - name: id
        logicalType: string
        customProperties:
          - property: protoFieldNumber
            value: 4
      - name: name
        logicalType: string
        customProperties:
          - property: protoFieldNumber
            value: 4
"""
    data_contract = OpenDataContractStandard(**yaml.safe_load(odcs_yaml))

    with pytest.raises(DataContractException):
        to_protobuf(data_contract)


@pytest.mark.parametrize("line_break", ["\n", "\r", "\r\n", "\0"])
def test_a_description_cannot_end_its_comment(line_break):
    description = f"Orders table{line_break}message DCLI_BENIGN_MARKER_MESSAGE {{ string injected = 1; }}"
    contract = OpenDataContractStandard(
        apiVersion="v3.1.0",
        kind="DataContract",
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

    result = to_protobuf(contract)

    # protoc ends a line comment at a line feed or NUL, other parsers at a carriage return too
    for line in re.split(r"[\n\r\0]", result):
        assert "DCLI_BENIGN_MARKER_MESSAGE" not in line or line.lstrip().startswith("// ")
    [orders] = [e for e in Parser().parse(result).file_elements if isinstance(e, ast.Message)]
    elements = [e for e in orders.elements if not isinstance(e, ast.Comment)]
    assert [(type(e), e.name) for e in elements] == [
        (ast.Message, "Customer"),
        (ast.Field, "order_id"),
        (ast.Field, "customer"),
    ]
    assert [(type(e), e.name) for e in elements[0].elements if not isinstance(e, ast.Comment)] == [(ast.Field, "id")]


@pytest.mark.parametrize("name", ["x; message DCLI_BENIGN_MARKER_MESSAGE {", "x\n}", "order-id", "größe"])
def test_a_name_that_is_not_an_identifier_is_refused(name):
    enum = SchemaProperty(
        name="status",
        logicalType="string",
        customProperties=[
            CustomProperty(property="enum_name", value=name),
            CustomProperty(property="enumValues", value={"A": 0}),
        ],
    )

    for properties, subject in (
        (None, f"The name of schema {name!r}"),
        ([SchemaProperty(name=name, logicalType="string")], f"The name of property {name!r} of schema 'orders'"),
        (
            [
                SchemaProperty(
                    name="o", logicalType="object", properties=[SchemaProperty(name=name, logicalType="string")]
                )
            ],
            f"The name of property {name!r} of property 'o' of schema 'orders'",
        ),
        (
            [
                SchemaProperty(
                    name=name, logicalType="object", properties=[SchemaProperty(name="a", logicalType="string")]
                )
            ],
            f"The name of property {name!r} of schema 'orders'",
        ),
        (
            [
                SchemaProperty(
                    name="items",
                    logicalType="array",
                    items=SchemaProperty(name=name, logicalType="object", properties=[SchemaProperty(name="a")]),
                )
            ],
            f"The items name {name!r} of property 'items' of schema 'orders'",
        ),
        ([enum], f"The enum_name {name!r} of property 'status' of schema 'orders'"),
        (
            [SchemaProperty(name="o", logicalType="object", properties=[enum])],
            f"The enum_name {name!r} of property 'status' of property 'o' of schema 'orders'",
        ),
    ):
        schema = SchemaObject(name=name if properties is None else "orders", properties=properties)
        contract = OpenDataContractStandard(apiVersion="v3.1.0", kind="DataContract", schema=[schema])

        with pytest.raises(
            DataContractException, match=re.escape(f"{subject} cannot be written as a Protobuf identifier.")
        ):
            to_protobuf(contract)


def test_enum_values_are_written_as_identifiers():
    values = ["in progress", "credit-card", "1", "x; message DCLI_BENIGN_MARKER_MESSAGE {"]
    status = SchemaProperty(name="status", logicalType="string", enum=[EnumValue(value=v) for v in values])
    contract = OpenDataContractStandard(
        apiVersion="v3.1.0", kind="DataContract", schema=[SchemaObject(name="orders", properties=[status])]
    )

    result = to_protobuf(contract)

    assert (
        "enum Status {\n  IN_PROGRESS = 0;\n  CREDIT_CARD = 1;\n  _1 = 2;\n  X__MESSAGE_DCLI_BENIGN_MARKER_MESSAGE__ = 3;\n}"
        in result
    )


@pytest.mark.parametrize("number", ["0; message DCLI_BENIGN_MARKER_MESSAGE {}", "1.5", True])
def test_an_enum_number_that_is_not_an_integer_is_refused(number):
    status = SchemaProperty(
        name="status",
        logicalType="string",
        customProperties=[CustomProperty(property="enumValues", value={"A": number})],
    )
    contract = OpenDataContractStandard(
        apiVersion="v3.1.0", kind="DataContract", schema=[SchemaObject(name="orders", properties=[status])]
    )

    reason = f"The number {number!r} of the enum value 'A' of property 'status' of schema 'orders' cannot be written"
    with pytest.raises(DataContractException, match=re.escape(f"{reason} as a Protobuf enum number.")):
        to_protobuf(contract)
