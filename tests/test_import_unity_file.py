import json

import pytest
import yaml
from databricks.sdk.service.catalog import TableType
from typer.testing import CliRunner

from datacontract.cli import app
from datacontract.data_contract import DataContract

# logging.basicConfig(level=logging.DEBUG, force=True)


def test_cli():
    print("running test_cli")
    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "import",
            "unity",
            "--source",
            "fixtures/databricks-unity/import/unity_table_schema.json",
        ],
    )
    assert result.exit_code == 0


def test_import_unity():
    print("running test_import_unity")
    result = DataContract.import_from_source("unity", "fixtures/databricks-unity/import/unity_table_schema.json")

    with open("fixtures/databricks-unity/import/datacontract.yaml") as file:
        expected = file.read()

    result_yaml = result.to_yaml()
    print("Result:\n", result_yaml)
    assert yaml.safe_load(result_yaml) == yaml.safe_load(expected)
    assert DataContract(data_contract_str=expected).lint().has_passed()


def test_import_unity_complex_types():
    print("running test_import_unity_complex_types")
    result = DataContract.import_from_source(
        "unity", "fixtures/databricks-unity/import/unity_table_schema_complex_types.json"
    )

    with open("fixtures/databricks-unity/import/datacontract_complex_types.yaml") as file:
        expected = file.read()

    result_yaml = result.to_yaml()
    print("Result:\n", result_yaml)
    assert yaml.safe_load(result_yaml) == yaml.safe_load(expected)
    assert DataContract(data_contract_str=expected).lint().has_passed()


def test_import_unity_with_owner_and_id():
    print("running test_import_unity_with_owner_and_id")
    result = DataContract.import_from_source(
        "unity", "fixtures/databricks-unity/import/unity_table_schema.json", owner="sales-team", id="orders-v1"
    )

    # Verify owner and id are set correctly
    assert result.id == "orders-v1"
    assert result.team.name == "sales-team"

    # Verify the rest of the contract is imported correctly
    with open("fixtures/databricks-unity/import/datacontract.yaml") as file:
        expected = file.read()
        expected_dict = yaml.safe_load(expected)
        result_dict = yaml.safe_load(result.to_yaml())

        # Remove team and id from comparison since we set them differently
        expected_dict.pop("id", None)
        expected_dict.pop("team", None)
        result_dict.pop("id", None)
        result_dict.pop("team", None)

        assert result_dict == expected_dict


def test_cli_with_owner_and_id():
    print("running test_cli_with_owner_and_id")
    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "import",
            "unity",
            "--source",
            "fixtures/databricks-unity/import/unity_table_schema.json",
            "--owner",
            "sales-team",
            "--id",
            "orders-v1",
        ],
    )
    assert result.exit_code == 0

    # Parse the output YAML
    output_dict = yaml.safe_load(result.stdout)

    # Verify owner and id are set correctly
    assert output_dict["id"] == "orders-v1"
    assert output_dict["team"]["name"] == "sales-team"


SOURCE = "fixtures/databricks-unity/import/unity_table_schema.json"


def test_cli_databricks():
    """`databricks` is the documented name for this importer."""
    result = CliRunner().invoke(app, ["import", "databricks", "--source", SOURCE])

    assert result.exit_code == 0


def test_databricks_and_unity_produce_the_same_contract():
    """`unity` predates the name and has to keep working."""
    assert DataContract.import_from_source("databricks", SOURCE).to_yaml() == (
        DataContract.import_from_source("unity", SOURCE).to_yaml()
    )


def test_unity_stays_available_but_is_hidden_from_help():
    help_output = CliRunner().invoke(app, ["import", "--help"]).output

    assert "databricks" in help_output
    assert "unity" not in help_output
    assert CliRunner().invoke(app, ["import", "unity", "--source", SOURCE]).exit_code == 0


@pytest.mark.parametrize(
    "table_type, physical_type",
    [
        (TableType.MANAGED, "table"),
        (TableType.EXTERNAL, "table"),
        (TableType.MANAGED_SHALLOW_CLONE, "table"),
        (TableType.EXTERNAL_SHALLOW_CLONE, "table"),
        (TableType.STREAMING_TABLE, "table"),
        (TableType.FOREIGN, "table"),
        (TableType.VIEW, "view"),
        (TableType.MATERIALIZED_VIEW, "view"),
        (TableType.METRIC_VIEW, "view"),
    ],
    ids=lambda value: getattr(value, "value", value),
)
def test_import_unity_physical_type_follows_the_table_type(tmp_path, table_type, physical_type):
    with open(SOURCE) as file:
        unity_table = json.load(file)
    unity_table["table_type"] = table_type.value
    source = tmp_path / "unity_table_schema.json"
    source.write_text(json.dumps(unity_table))

    result = DataContract.import_from_source("databricks", str(source))

    assert result.schema_[0].physicalType == physical_type
