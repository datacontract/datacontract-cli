import pytest
from open_data_contract_standard.model import OpenDataContractStandard, SchemaObject, SchemaProperty
from typer.testing import CliRunner

from datacontract.cli import app
from datacontract.data_contract import DataContract
from datacontract.export.go_exporter import to_go_types

# logging.basicConfig(level=logging.DEBUG, force=True)


def test_cli():
    runner = CliRunner()
    result = runner.invoke(app, ["export", "go", "./fixtures/export/datacontract.odcs.yaml"])
    assert result.exit_code == 0


def test_to_go_types():
    actual = DataContract(data_contract_file="fixtures/export/datacontract.odcs.yaml").export("go")
    expected = """
package main


type Orders struct {
    OrderId string `json:"order_id" avro:"order_id"`
    OrderTotal int64 `json:"order_total" avro:"order_total"`  // The order_total field
    OrderStatus string `json:"order_status" avro:"order_status"`
}

"""
    assert actual.strip() == expected.strip()


@pytest.mark.parametrize(
    "directive",
    [
        '//go:generate sh -c "echo unsafe"',
        "//go:build ignore",
        "//line unsafe.go:1",
    ],
)
def test_multiline_descriptions_cannot_add_go_directives(directive):
    contract = OpenDataContractStandard(
        apiVersion="v3.1.0",
        kind="DataContract",
        schema=[
            SchemaObject(
                name="orders",
                properties=[
                    SchemaProperty(
                        name="order_id",
                        logicalType="string",
                        required=True,
                        description=f"Order identifier\n{directive}",
                    )
                ],
            )
        ],
    )

    actual = to_go_types(contract)

    assert f"\n{directive}" not in actual
    assert f"    // {directive}" in actual


def test_multiline_description_preserves_each_line_as_a_comment():
    contract = OpenDataContractStandard(
        apiVersion="v3.1.0",
        kind="DataContract",
        schema=[
            SchemaObject(
                name="orders",
                properties=[
                    SchemaProperty(
                        name="order_id",
                        logicalType="string",
                        required=True,
                        description="First line\nSecond line",
                    )
                ],
            )
        ],
    )

    actual = to_go_types(contract)

    assert 'OrderId string `json:"order_id" avro:"order_id"`  // First line\n    // Second line' in actual
