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


def _export_go(*properties: SchemaProperty) -> str:
    return to_go_types(OpenDataContractStandard(schema=[SchemaObject(name="orders", properties=list(properties))]))


def test_to_go_types_imports_time():
    timestamp = SchemaProperty(logicalType="timestamp")

    actual = _export_go(
        SchemaProperty(name="created_at", logicalType="timestamp", required=True),
        SchemaProperty(name="day", logicalType="date"),
        SchemaProperty(name="events", logicalType="array", items=timestamp, required=True),
    )

    expected = """
package main

import "time"


type Orders struct {
    CreatedAt time.Time `json:"created_at" avro:"created_at"`
    Day *time.Time `json:"day,omitempty" avro:"day"`
    Events []time.Time `json:"events" avro:"events"`
}
"""
    assert actual.strip() == expected.strip()


def test_to_go_types_imports_time_only_if_used():
    text = SchemaProperty(name="id", logicalType="string", description="Not a time.Time value")
    times = SchemaProperty(name="times", logicalType="array", items=SchemaProperty(logicalType="timestamp"))

    assert "import" not in _export_go(text)
    assert 'import "time"' in _export_go(text, times)


def test_to_go_types_names_and_descriptions():
    actual = _export_go(
        SchemaProperty(name="order-id", logicalType="string", required=True, description="First line.\nSecond line.\n"),
        SchemaProperty(name="2nd value", logicalType="integer", required=True),
    )

    expected = """
package main


type Orders struct {
    OrderId string `json:"order-id" avro:"order-id"`  // First line. Second line.
    X2ndValue int64 `json:"2nd value" avro:"2nd value"`
}
"""
    assert actual.strip() == expected.strip()
