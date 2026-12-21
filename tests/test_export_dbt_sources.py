import pytest
import yaml
from datacontract_specification.model import DataContractSpecification
from open_data_contract_standard.model import OpenDataContractStandard, SchemaObject, SchemaProperty
from typer.testing import CliRunner

from datacontract.cli import app
from datacontract.export.dbt_exporter import to_dbt_sources_yaml
from datacontract.imports.dcs_importer import convert_dcs_to_odcs
from datacontract.model.exceptions import DataContractException

# logging.basicConfig(level=logging.DEBUG, force=True)


def test_cli():
    runner = CliRunner()
    result = runner.invoke(
        app, ["export", "dbt-sources", "./fixtures/export/datacontract.odcs.yaml", "--server", "production"]
    )
    print(result.stdout)
    assert result.exit_code == 0


def test_cli_bigquery():
    runner = CliRunner()
    result = runner.invoke(
        app, ["export", "dbt-sources", "./fixtures/dbt/export/datacontract.yaml", "--server", "production"]
    )
    print(result.stdout)
    assert result.exit_code == 0


def test_to_dbt_sources():
    data_contract = OpenDataContractStandard.from_file("fixtures/export/datacontract.odcs.yaml")
    expected_dbt_model = """
version: 2
sources:
  - name: orders-unit-test
    description: The orders data contract
    database: my-database
    schema: my-schema
    meta:
      owner: checkout
    tables:
      - name: orders
        description: The orders model
        data_tests:
          - dbt_utils.unique_combination_of_columns:
              arguments:
                combination_of_columns:
                  - order_id
                  - order_status
        columns:
          - name: order_id
            data_type: VARCHAR
            data_tests:
              - not_null
              - unique
              - dbt_expectations.expect_column_value_lengths_to_be_between:
                  arguments:
                    min_value: 8
                    max_value: 10
              - dbt_expectations.expect_column_values_to_match_regex:
                  arguments:
                    regex: ^B[0-9]+$
            config:
              meta:
                classification: sensitive
              tags:
                - order_id
          - name: order_total
            description: The order_total field
            data_type: NUMBER
            data_tests:
              - not_null
              - dbt_expectations.expect_column_values_to_be_between:
                  arguments:
                    min_value: 0
                    max_value: 1000000
          - name: order_status
            data_type: TEXT
            data_tests:
              - not_null
              - accepted_values:
                  arguments:
                    values:
                      - 'pending'
                      - 'shipped'
                      - 'delivered'
"""

    result = to_dbt_sources_yaml(data_contract, "production")

    assert yaml.safe_load(result) == yaml.safe_load(expected_dbt_model)


def test_to_dbt_sources_bigquery():
    odcs = convert_dcs_to_odcs(DataContractSpecification.from_file("./fixtures/dbt/export/datacontract.yaml"))
    expected_dbt_model = """
version: 2
sources:
  - name: orders-unit-test
    description: The orders data contract
    database: my-database
    schema: my-schema
    meta:
      owner: checkout
    tables:
      - name: orders
        description: The orders model
        columns:
          - name: order_id
            data_type: STRING
            data_tests:
              - not_null
              - unique
              - dbt_expectations.expect_column_value_lengths_to_be_between:
                  arguments:
                    min_value: 8
                    max_value: 10
              - dbt_expectations.expect_column_values_to_match_regex:
                  arguments:
                    regex: ^B[0-9]+$
            config:
              meta:
                classification: sensitive
              tags:
                - order_id
          - name: order_total
            description: The order_total field
            data_type: INT64
            data_tests:
              - not_null
              - dbt_expectations.expect_column_values_to_be_between:
                  arguments:
                    min_value: 0
                    max_value: 1000000
          - name: order_status
            data_type: STRING
            data_tests:
              - not_null
              - accepted_values:
                  arguments:
                    values:
                      - 'pending'
                      - 'shipped'
                      - 'delivered'
          - name: user_id
            data_tests:
              - not_null
              - relationships:
                  arguments:
                    to: source("orders-unit-test", "users")
                    field: user_id
            data_type: STRING
      - name: users
        description: The users model
        columns:
          - name: user_id
            data_tests:
              - not_null
              - unique
            data_type: STRING
"""

    result = to_dbt_sources_yaml(odcs, "production")

    assert yaml.safe_load(result) == yaml.safe_load(expected_dbt_model)


@pytest.mark.parametrize(
    "contract_id, schema_name, refused",
    [
        ("orders','x')~env_var('DB_PASSWORD')~source('orders", "orders", "contract id"),
        ("orders", "orders\\", "schema name"),
    ],
)
def test_names_dbt_writes_into_the_source_call_of_its_tests_are_refused(contract_id, schema_name, refused):
    """dbt writes the source and table name into a `source('…', '…')` call of each source test as they are."""
    odcs = OpenDataContractStandard(
        apiVersion="v3.0.2",
        kind="DataContract",
        id=contract_id,
        version="1.0.0",
        status="active",
        schema=[SchemaObject(name=schema_name, properties=[SchemaProperty(name="id", required=True)])],
    )

    with pytest.raises(DataContractException, match=refused):
        to_dbt_sources_yaml(odcs)


def _contract(*properties: SchemaProperty) -> OpenDataContractStandard:
    return OpenDataContractStandard(
        apiVersion="v3.1.0",
        kind="DataContract",
        id="example_shop",
        schema=[SchemaObject(name="order_lines", properties=list(properties))],
    )


def test_to_dbt_sources_single_column_primary_key():
    odcs = _contract(
        SchemaProperty(name="order_id", logicalType="string", primaryKey=True),
        SchemaProperty(name="quantity", logicalType="integer"),
    )

    expected_dbt_model = """
version: 2
sources:
  - name: example_shop
    tables:
      - name: order_lines
        columns:
          - name: order_id
            data_type: STRING
            data_tests:
              - not_null
              - unique
          - name: quantity
            data_type: NUMBER
"""

    assert yaml.safe_load(to_dbt_sources_yaml(odcs)) == yaml.safe_load(expected_dbt_model)


def test_to_dbt_sources_composite_primary_key():
    odcs = _contract(
        SchemaProperty(name="order_id", logicalType="string", primaryKey=True, primaryKeyPosition=1),
        SchemaProperty(name="line_no", logicalType="integer", primaryKey=True, primaryKeyPosition=2),
        SchemaProperty(name="quantity", logicalType="integer"),
    )

    expected_dbt_model = """
version: 2
sources:
  - name: example_shop
    tables:
      - name: order_lines
        data_tests:
          - dbt_utils.unique_combination_of_columns:
              arguments:
                combination_of_columns:
                  - order_id
                  - line_no
        columns:
          - name: order_id
            data_type: STRING
            data_tests:
              - not_null
          - name: line_no
            data_type: NUMBER
            data_tests:
              - not_null
          - name: quantity
            data_type: NUMBER
"""

    assert yaml.safe_load(to_dbt_sources_yaml(odcs)) == yaml.safe_load(expected_dbt_model)


def test_to_dbt_sources_composite_primary_key_quotes_names():
    odcs = _contract(
        SchemaProperty(name="order id", logicalType="string", primaryKey=True, primaryKeyPosition=1),
        SchemaProperty(name="line_no", logicalType="integer", primaryKey=True, primaryKeyPosition=2),
    )

    table = yaml.safe_load(to_dbt_sources_yaml(odcs))["sources"][0]["tables"][0]

    assert table["data_tests"] == [
        {
            "dbt_utils.unique_combination_of_columns": {
                "arguments": {"combination_of_columns": ["{{ adapter.quote('order id') }}", "line_no"]}
            }
        }
    ]
