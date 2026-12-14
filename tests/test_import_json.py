import json

import yaml
from typer.testing import CliRunner

from datacontract.cli import app
from datacontract.data_contract import DataContract


def test_cli():
    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "import",
            "json",
            "--source",
            "fixtures/import/json/product_detail.json",
        ],
    )
    assert result.exit_code == 0


def test_json_simple():
    # Get the expected and actual dictionaries
    expected_data_contract_file = "fixtures/import/json/product_simple.datacontract.yaml"
    with open(expected_data_contract_file, encoding="utf-8") as file:
        expected_json = file.read()
    expected_dict = yaml.safe_load(expected_json)

    json_file = "fixtures/import/json/product_simple.json"
    actual = DataContract.import_from_source("json", json_file).to_yaml()
    actual_dict = yaml.safe_load(actual)

    # compare the normalized dictionaries
    assert actual_dict == expected_dict


def test_json_complex():
    # Get the expected and actual dictionaries
    expected_data_contract_file = "fixtures/import/json/product_detail.datacontract.yaml"
    with open(expected_data_contract_file, encoding="utf-8") as file:
        expected_json = file.read()
    expected_dict = yaml.safe_load(expected_json)

    json_file = "fixtures/import/json/product_detail.json"
    actual = DataContract.import_from_source("json", json_file).to_yaml()
    actual_dict = yaml.safe_load(actual)

    # compare the normalized dictionaries
    assert actual_dict == expected_dict


def test_ndjson():
    # Get the expected and actual dictionaries
    expected_data_contract_file = "fixtures/import/json/inventory_ndjson.datacontract.yaml"
    with open(expected_data_contract_file, encoding="utf-8") as file:
        expected_json = file.read()
    expected_dict = yaml.safe_load(expected_json)

    json_file = "fixtures/import/json/inventory_ndjson.json"
    actual = DataContract.import_from_source("json", json_file).to_yaml()
    actual_dict = yaml.safe_load(actual)

    # compare the normalized dictionaries
    assert actual_dict == expected_dict


def test_json_array_on_one_line(tmp_path):
    records = [{"id": 1, "name": "a"}, {"id": 2, "name": "b", "price": 1.5}]
    one_line = tmp_path / "one_line.json"
    one_line.write_text(json.dumps(records) + "\n\n")
    indented = tmp_path / "indented.json"
    indented.write_text(json.dumps(records, indent=2))

    actual = DataContract.import_from_source("json", str(one_line)).schema_[0]
    expected = DataContract.import_from_source("json", str(indented)).schema_[0]

    assert [prop.name for prop in actual.properties] == ["id", "name", "price"]
    assert actual.properties == expected.properties
    assert actual.physicalType == expected.physicalType == "table"


def test_json_one_array_per_line(tmp_path):
    json_file = tmp_path / "arrays.json"
    json_file.write_text("[1, 2]\n\n[3]\n")

    actual = DataContract.import_from_source("json", str(json_file)).schema_[0]

    assert actual.physicalType == "array"
