import os
import sys
from unittest import mock

import jinja2
import pytest
import yaml
from open_data_contract_standard.model import (
    CustomProperty,
    Description,
    EnumValue,
    OpenDataContractStandard,
    Relationship,
    SchemaObject,
    SchemaProperty,
    Server,
    Team,
)
from typer.testing import CliRunner

from datacontract.cli import app
from datacontract.export.dbt_exporter import to_dbt_models_yaml, to_dbt_sources_yaml, to_dbt_staging_sql
from datacontract.model.exceptions import DataContractException

# logging.basicConfig(level=logging.DEBUG, force=True)


def test_cli():
    runner = CliRunner()
    result = runner.invoke(app, ["export", "dbt-models", "./fixtures/export/datacontract.odcs.yaml"])
    assert result.exit_code == 0


def test_to_dbt_models():
    data_contract = OpenDataContractStandard.from_file("fixtures/export/datacontract.odcs.yaml")
    expected_dbt_model = """
version: 2
models:
  - name: orders
    config:
      meta:
        owner: checkout
        data_contract: orders-unit-test
      materialized: table
      contract:
        enforced: true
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
        constraints:
          - type: not_null
          - type: unique
        data_tests:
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
        data_type: NUMBER
        constraints:
          - type: not_null
        description: The order_total field
        data_tests:
          - dbt_expectations.expect_column_values_to_be_between:
              arguments:
                min_value: 0
                max_value: 1000000
      - name: order_status
        data_type: TEXT
        constraints:
          - type: not_null
        data_tests:
          - accepted_values:
              arguments:
                values:
                  - 'pending'
                  - 'shipped'
                  - 'delivered'
"""

    result = yaml.safe_load(to_dbt_models_yaml(data_contract))

    assert result == yaml.safe_load(expected_dbt_model)


def test_to_dbt_models_with_server():
    odcs = OpenDataContractStandard.from_file("fixtures/export/datacontract.odcs.yaml")
    expected_dbt_model = """
version: 2
models:
  - name: orders
    config:
      meta:
        owner: checkout
        data_contract: orders-unit-test
      materialized: table
      contract:
        enforced: true
    description: The orders model
    data_tests:
      - dbt_utils.unique_combination_of_columns:
          arguments:
            combination_of_columns:
              - order_id
              - order_status
    columns:
      - name: order_id
        data_type: STRING
        constraints:
          - type: not_null
          - type: unique
        data_tests:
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
        data_type: INT64
        constraints:
          - type: not_null
        description: The order_total field
        data_tests:
          - dbt_expectations.expect_column_values_to_be_between:
              arguments:
                min_value: 0
                max_value: 1000000
      - name: order_status
        data_type: STRING
        constraints:
          - type: not_null
        data_tests:
          - accepted_values:
              arguments:
                values:
                  - 'pending'
                  - 'shipped'
                  - 'delivered'
"""

    result = yaml.safe_load(to_dbt_models_yaml(odcs, server="bigquery"))

    assert result == yaml.safe_load(expected_dbt_model)


def test_to_dbt_models_with_model_level_composite_primary_key():
    """Test model-level primaryKey with multiple columns generates dbt_utils.unique_combination_of_columns"""
    # Create test data with model-level composite primaryKey using ODCS
    data_contract = OpenDataContractStandard(
        apiVersion="v3.1.0",
        kind="DataContract",
        id="my-data-contract-id",
        schema=[
            SchemaObject(
                name="test_table",
                physicalType="table",
                properties=[
                    SchemaProperty(
                        name="order_id", logicalType="string", required=True, primaryKey=True, primaryKeyPosition=1
                    ),
                    SchemaProperty(
                        name="user_id", logicalType="string", required=True, primaryKey=True, primaryKeyPosition=2
                    ),
                    SchemaProperty(name="product_id", logicalType="string", required=True),
                ],
            )
        ],
    )

    expected_dbt_model = """
version: 2
models:
  - name: test_table
    config:
      meta:
        data_contract: my-data-contract-id
      materialized: table
      contract:
        enforced: true
    data_tests:
      - dbt_utils.unique_combination_of_columns:
          arguments:
            combination_of_columns:
              - order_id
              - user_id
    columns:
      - name: order_id
        data_type: STRING
        constraints:
          - type: not_null
      - name: user_id
        data_type: STRING
        constraints:
          - type: not_null
      - name: product_id
        data_type: STRING
        constraints:
          - type: not_null
"""

    result = yaml.safe_load(to_dbt_models_yaml(data_contract))
    expected = yaml.safe_load(expected_dbt_model)

    assert result == expected


def test_to_dbt_models_with_single_column_primary_key():
    """Test model-level primaryKey with single column adds unique constraint to column"""
    # Create test data with model-level single primaryKey using ODCS
    data_contract = OpenDataContractStandard(
        apiVersion="v3.1.0",
        kind="DataContract",
        id="my-data-contract-id",
        schema=[
            SchemaObject(
                name="test_table",
                physicalType="table",
                properties=[
                    SchemaProperty(
                        name="order_id", logicalType="string", required=True, primaryKey=True, primaryKeyPosition=1
                    ),
                    SchemaProperty(name="user_id", logicalType="string", required=True),
                    SchemaProperty(name="product_id", logicalType="string", required=True),
                ],
            )
        ],
    )

    expected_dbt_model = """
version: 2
models:
  - name: test_table
    config:
      meta:
        data_contract: my-data-contract-id
      materialized: table
      contract:
        enforced: true
    columns:
      - name: order_id
        data_type: STRING
        constraints:
          - type: not_null
          - type: unique
      - name: user_id
        data_type: STRING
        constraints:
          - type: not_null
      - name: product_id
        data_type: STRING
        constraints:
          - type: not_null
"""

    result = yaml.safe_load(to_dbt_models_yaml(data_contract))
    expected = yaml.safe_load(expected_dbt_model)

    assert result == expected


def test_to_dbt_models_writes_meta_custom_property_to_column_meta():
    data_contract = OpenDataContractStandard(
        apiVersion="v3.1.0",
        kind="DataContract",
        id="hr",
        schema=[
            SchemaObject(
                name="fact_workers",
                properties=[
                    SchemaProperty(
                        name="employee_id",
                        logicalType="string",
                        classification="restricted",
                        customProperties=[
                            CustomProperty(property="meta", value={"classification": "C2", "is_pii": True})
                        ],
                    ),
                    SchemaProperty(
                        name="department_id",
                        logicalType="string",
                        customProperties=[CustomProperty(property="meta", value="not a mapping")],
                    ),
                ],
            )
        ],
    )

    columns = yaml.safe_load(to_dbt_models_yaml(data_contract))["models"][0]["columns"]

    assert columns[0]["config"]["meta"] == {"is_pii": True, "classification": "restricted"}
    assert "meta" not in columns[0]
    assert "config" not in columns[1]


def read_file(file):
    if not os.path.exists(file):
        print(f"The file '{file}' does not exist.")
        sys.exit(1)
    with open(file, "r") as file:
        file_content = file.read()
    return file_content


def test_to_dbt_models_resolves_dialect_from_server_type():
    """`--server` names a declared server; its `type` (not its literal name) is the mapping dialect."""
    data_contract = OpenDataContractStandard(
        apiVersion="v3.0.0",
        kind="DataContract",
        id="exp",
        servers=[Server(server="prod_wh", type="snowflake")],
        schema=[SchemaObject(name="orders", properties=[SchemaProperty(name="amount", physicalType="bigint")])],
    )
    col = yaml.safe_load(to_dbt_models_yaml(data_contract, server="prod_wh"))["models"][0]["columns"][0]
    assert col["data_type"] == "NUMBER"  # snowflake mapping of bigint, resolved from server.type


def test_to_dbt_models_server_falls_back_to_literal_dialect():
    """A `--server` value that matches no declared server is used as a bare dialect (backward-compat)."""
    data_contract = OpenDataContractStandard(
        apiVersion="v3.0.0",
        kind="DataContract",
        id="exp",
        schema=[SchemaObject(name="orders", properties=[SchemaProperty(name="amount", physicalType="bigint")])],
    )
    col = yaml.safe_load(to_dbt_models_yaml(data_contract, server="snowflake"))["models"][0]["columns"][0]
    assert col["data_type"] == "NUMBER"


def test_to_dbt_models_untyped_column_has_no_type_or_tests():
    data_contract = OpenDataContractStandard(
        apiVersion="v3.1.0",
        kind="DataContract",
        id="exp",
        schema=[SchemaObject(name="orders", properties=[SchemaProperty(name="note")])],
    )
    col = yaml.safe_load(to_dbt_models_yaml(data_contract))["models"][0]["columns"][0]
    assert col == {"name": "note"}


@pytest.mark.parametrize("export", [to_dbt_models_yaml, to_dbt_sources_yaml])
def test_text_of_a_contract_is_data_for_the_dbt_template_step(export):
    """dbt reads the YAML values of models and sources as Jinja templates."""
    code = '{{ env_var("DB_PASSWORD") }} {% do run_query("DROP TABLE orders") %} {# hidden #}'
    contract = OpenDataContractStandard(
        apiVersion="v3.1.0",
        kind="DataContract",
        id="orders",
        version="1.0.0",
        status="active",
        description=Description(purpose=f"purpose {code}"),
        team=Team(name=f"team {code}"),
        schema=[
            SchemaObject(
                name="orders",
                physicalType="table",
                description=f"schema {code}",
                properties=[
                    SchemaProperty(
                        name="status",
                        logicalType="string",
                        description=f"field {code}",
                        classification=f"class {code}",
                        tags=[f"tag {code}"],
                        customProperties=[CustomProperty(property="meta", value={"note": f"meta {code}"})],
                        enum=[EnumValue(value=f"value {code}")],
                        logicalTypeOptions={"pattern": f"^{code}$"},
                    )
                ],
            )
        ],
    )

    calls = mock.Mock()
    names = {"env_var": calls.env_var, "run_query": calls.run_query, "log": calls.log}
    environment = jinja2.Environment(extensions=["jinja2.ext.do"])
    rendered = []

    def render_values(value):
        if isinstance(value, str):
            rendered.append(environment.from_string(value).render(names))
        for item in value.values() if isinstance(value, dict) else value if isinstance(value, list) else []:
            render_values(item)

    render_values(yaml.safe_load(export(contract)))

    assert calls.mock_calls == []
    for text in (f"schema {code}", f"field {code}", f"tag {code}", f"meta {code}", f"value {code}", f"team {code}"):
        assert text in rendered


def test_names_dbt_would_write_unquoted_into_test_sql_are_quoted():
    """dbt writes a column name into its generic tests as it is, unless the column is quoted."""
    names = ["order id", "it's", "a) or (1 = 1"]
    contract = OpenDataContractStandard(
        apiVersion="v3.1.0",
        kind="DataContract",
        id="orders",
        version="1.0.0",
        status="active",
        schema=[
            SchemaObject(
                name="orders",
                physicalType="table",
                properties=[SchemaProperty(name=name, logicalType="string", primaryKey=True) for name in names]
                + [SchemaProperty(name="status", logicalType="string")],
            )
        ],
    )
    model = yaml.safe_load(to_dbt_models_yaml(contract))["models"][0]
    adapter = mock.Mock(quote=lambda name: f'"{name}"')
    combination = model["data_tests"][0]["dbt_utils.unique_combination_of_columns"]["arguments"]

    assert [column.get("quote") for column in model["columns"]] == [True, True, True, None]
    assert [jinja2.Template(c).render(adapter=adapter) for c in combination["combination_of_columns"]] == [
        f'"{name}"' for name in names
    ]


@pytest.mark.parametrize(
    "prop, export",
    [
        (SchemaProperty(name='id" IS NOT NULL) t; DROP TABLE customers; --'), to_dbt_models_yaml),
        (SchemaProperty(name="id` IS NOT NULL) t; DROP TABLE customers; --"), to_dbt_models_yaml),
        (SchemaProperty(name="id] IS NOT NULL) t; DROP TABLE customers; --"), to_dbt_models_yaml),
        (SchemaProperty(name="id\\"), to_dbt_models_yaml),
        (
            SchemaProperty(name='id" IS NOT NULL) t; DROP TABLE customers; --'),
            lambda odcs: to_dbt_staging_sql(odcs, "orders", odcs.schema_[0]),
        ),
    ],
)
def test_a_column_name_that_dbt_may_not_keep_quoted_is_refused(prop, export):
    """Many dbt adapter versions write a name into `adapter.quote`'s quotes as it is."""
    contract = OpenDataContractStandard(
        apiVersion="v3.1.0",
        kind="DataContract",
        id="orders",
        version="1.0.0",
        status="active",
        schema=[SchemaObject(name="orders", physicalType="table", properties=[SchemaProperty(name="id"), prop])],
    )

    with pytest.raises(DataContractException, match="may write into its SQL as it is"):
        export(contract)


def test_a_relationship_target_column_that_dbt_may_not_keep_quoted_is_refused():
    prop = SchemaProperty(name="customer_id", relationships=[Relationship(to='customers.id" IS NULL; --')])
    contract = OpenDataContractStandard(
        apiVersion="v3.1.0",
        kind="DataContract",
        id="orders",
        version="1.0.0",
        status="active",
        schema=[SchemaObject(name="orders", physicalType="table", properties=[prop])],
    )

    with pytest.raises(DataContractException, match="may write into its SQL as it is"):
        to_dbt_models_yaml(contract)
