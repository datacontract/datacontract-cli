import logging

import yaml
from typer.testing import CliRunner

from datacontract.cli import app
from datacontract.data_contract import DataContract

# logging.basicConfig(level=logging.DEBUG, force=True)


def test_cli():
    runner = CliRunner()
    result = runner.invoke(app, ["export", "dqx", "./fixtures/dqx/datacontract.odcs.yaml"])
    assert result.exit_code == 0


def test_to_dqx():
    actual = DataContract(data_contract_file="fixtures/dqx/datacontract.odcs.yaml").export("dqx")
    # Expected quality rules (based on the data contract)
    expected_rules = [
        {"check": {"arguments": {"column": "interaction_id"}, "function": "is_not_null"}, "criticality": "error"},
        {"check": {"arguments": {"column": "user_id"}, "function": "is_not_null"}, "criticality": "error"},
        {
            "check": {
                "arguments": {"columns": ["user_id"], "ref_columns": ["id"], "ref_table": "catalog1.schema1.user"},
                "function": "foreign_key",
            },
            "criticality": "error",
        },
        {"check": {"arguments": {"columns": ["user_id"]}, "function": "is_unique"}, "criticality": "error"},
        {
            "check": {
                "arguments": {
                    "allowed": ["'click'", "'view'", "'purchase'", "'like'", "'share'"],
                    "column": "interaction_type",
                },
                "function": "is_in_list",
            },
            "criticality": "error",
        },
        {
            "check": {
                "arguments": {"column": "interaction_timestamp", "timestamp_format": "yyyy-MM-dd HH:mm:ss"},
                "function": "is_valid_timestamp",
            },
            "criticality": "error",
        },
        {
            "check": {"arguments": {"column": "interaction_timestamp", "offset": 3600}, "function": "is_not_in_future"},
            "criticality": "warn",
        },
        {"check": {"arguments": {"column": "item_id"}, "function": "is_not_null"}, "criticality": "warn"},
        {
            "check": {
                "arguments": {"column": "interaction_value", "max_limit": 1000, "min_limit": 0},
                "function": "is_in_range",
            },
            "criticality": "warn",
        },
        {
            "check": {
                "arguments": {"column": "location", "regex": "^[A-Za-z]+(?:[\\s-][A-Za-z]+)*$"},
                "function": "regex_match",
            },
            "criticality": "warn",
        },
        {
            "check": {
                "arguments": {"allowed": ["'mobile'", "'desktop'", "'tablet'"], "column": "device"},
                "function": "is_in_list",
            },
            "criticality": "warn",
        },
        {
            "check": {
                "arguments": {"column": "interaction_date", "date_format": "yyyy-MM-dd"},
                "function": "is_valid_date",
            },
            "criticality": "error",
        },
        {
            "check": {
                "arguments": {"column": "time_since_last_interaction", "days": 30},
                "function": "is_older_than_n_days",
            },
            "criticality": "warn",
        },
        {
            "check": {
                "arguments": {"columns": ["is_active"], "expression": "is_active IN ('true', 'false')"},
                "function": "sql_expression",
            },
            "criticality": "warn",
        },
        {
            "check": {
                "arguments": {"column": "user_profile.age", "max_limit": 120, "min_limit": 13},
                "function": "is_in_range",
            },
            "criticality": "warn",
        },
        {
            "check": {
                "arguments": {"allowed": ["'male'", "'female'", "'other'"], "column": "user_profile.gender"},
                "function": "is_in_list",
            },
            "criticality": "warn",
        },
        {
            "check": {
                "arguments": {"column": "user_profile.location_details.country", "regex": "^[A-Z]{2}$"},
                "function": "regex_match",
            },
            "criticality": "warn",
        },
        {
            "check": {"arguments": {"column": "related_items"}, "function": "is_not_null_and_not_empty_array"},
            "criticality": "warn",
        },
        {
            "check": {
                "arguments": {"column": "interaction_context.page_url", "regex": "^https?://.+$"},
                "function": "regex_match",
            },
            "criticality": "warn",
        },
        {
            "check": {
                "arguments": {
                    "allowed": ["'mobile'", "'desktop'", "'tablet'", "'tv'"],
                    "column": "interaction_context.device_type",
                },
                "function": "is_in_list",
            },
            "criticality": "warn",
        },
        {
            "check": {
                "for_each_column": ["user_id", "interaction_id", "interaction_type", "interaction_timestamp"],
                "function": "is_not_null",
            },
            "criticality": "error",
            "filter": "interaction_type IN ('click', 'view', 'purchase')",
        },
        {
            "check": {
                "arguments": {"column": "interaction_value", "max_limit": 1000, "min_limit": 0},
                "function": "is_in_range",
            },
            "criticality": "warn",
            "filter": "interaction_type = 'purchase'",
        },
        {
            "check": {"arguments": {"allowed": ["'mobile'", "'tablet'"], "column": "device"}, "function": "is_in_list"},
            "criticality": "warn",
            "filter": "device = 'mobile'",
        },
        {
            "check": {
                "arguments": {"column": "user_profile.age", "max_limit": 120, "min_limit": 13},
                "function": "is_in_range",
            },
            "criticality": "warn",
            "filter": "user_profile.age IS NOT NULL",
        },
        {
            "check": {"arguments": {"columns": ["user_id", "interaction_date"]}, "function": "is_unique"},
            "criticality": "error",
        },
        {
            "check": {
                "arguments": {"aggr_type": "max", "column": "interaction_value", "limit": 1000},
                "function": "is_aggr_not_greater_than",
            },
            "criticality": "error",
            "filter": "interaction_type = 'purchase'",
        },
        {
            "check": {
                "arguments": {"aggr_type": "min", "column": "user_profile.age", "group_by": ["user_id"], "limit": 21},
                "function": "is_aggr_not_less_than",
            },
            "criticality": "error",
        },
        {
            "check": {
                "arguments": {"aggr_type": "count", "column": "interaction_date", "limit": 24},
                "function": "is_aggr_equal",
            },
            "criticality": "error",
        },
        {
            "check": {
                "arguments": {"columns": ["user_id"], "ref_columns": ["id"], "ref_df_name": "df_user"},
                "function": "foreign_key",
            },
            "criticality": "error",
        },
        {
            "check": {
                "arguments": {"columns": ["user_id"], "ref_columns": ["id"], "ref_table": "catalog1.schema1.user"},
                "function": "foreign_key",
            },
            "criticality": "error",
        },
    ]
    assert yaml.safe_load(actual) == expected_rules


def test_extract_none_from_datacontract_without_quality():
    actual = DataContract(data_contract_file="fixtures/dqx/datacontract_missing_quality.odcs.yaml").export("dqx")

    # Expected quality rules (based on the data contract)
    expected_rules = []

    assert yaml.safe_load(actual) == expected_rules


def test_to_dqx_skips_rules_it_cannot_export(caplog):
    data_contract_str = """
apiVersion: v3.1.0
kind: DataContract
id: orders
version: 1.0.0
status: active
schema:
  - name: orders
    quality:
      - metric: rowCount
        mustBeGreaterThan: 100000
      - type: sql
        query: SELECT COUNT(*) FROM orders
        mustBeGreaterThan: 0
    properties:
      - name: order_status
        logicalType: string
        quality:
          - type: library
            metric: invalidValues
            arguments:
              validValues: [pending, shipped]
            mustBe: 0
          - type: text
            description: Status values are documented in the order handbook.
          - type: custom
            engine: dqx
            name: no_check_block
            implementation:
              criticality: error
              function: is_not_null
          - type: custom
            engine: dqx
            implementation:
              criticality: error
              check:
                function: is_not_null
      - name: tags
        logicalType: array
        items:
          logicalType: string
          quality:
            - type: custom
              engine: dqx
              implementation:
                criticality: error
                check:
                  function: is_in_list
                  arguments:
                    allowed: ["'new'"]
"""
    with caplog.at_level(logging.WARNING, logger="datacontract.export.dqx_exporter"):
        actual = DataContract(data_contract_str=data_contract_str).export("dqx")

    assert yaml.safe_load(actual) == [
        {"criticality": "error", "check": {"function": "is_not_null", "arguments": {"column": "order_status"}}}
    ]
    assert "order_status (invalidValues), order_status (text), orders (rowCount), orders (sql)" in caplog.text
    assert "without an implementation.check.function: order_status (no_check_block)" in caplog.text
    assert "on array items, as DQX checks an array column only as a whole: tags[] (is_in_list)" in caplog.text


def test_to_dqx_fills_in_the_column_where_the_check_names_none():
    data_contract_str = """
apiVersion: v3.1.0
kind: DataContract
id: orders
version: 1.0.0
status: active
schema:
  - name: orders
    properties:
      - name: order_id
        logicalType: string
        quality:
          - type: custom
            engine: DQX
            implementation: &not_null
              criticality: error
              check:
                function: is_not_null
      - name: customer_id
        logicalType: string
        quality:
          - type: custom
            engine: dqx
            implementation: *not_null
          - type: custom
            engine: dqx
            implementation: |
              criticality: warn
              check:
                function: is_not_null_and_not_empty
                for_each_column: [customer_id, order_id]
          - type: custom
            engine: dqx
            implementation:
              criticality: warn
              check:
                function: sql_query
                arguments:
                  query: SELECT COUNT(*) = 0 AS condition FROM {{ input_view }}
                  condition_column: condition
"""
    actual = DataContract(data_contract_str=data_contract_str).export("dqx")

    assert "&" not in actual
    assert yaml.safe_load(actual) == [
        {"criticality": "error", "check": {"function": "is_not_null", "arguments": {"column": "order_id"}}},
        {"criticality": "error", "check": {"function": "is_not_null", "arguments": {"column": "customer_id"}}},
        {
            "criticality": "warn",
            "check": {"function": "is_not_null_and_not_empty", "for_each_column": ["customer_id", "order_id"]},
        },
        {
            "criticality": "warn",
            "check": {
                "function": "sql_query",
                "arguments": {
                    "query": "SELECT COUNT(*) = 0 AS condition FROM {{ input_view }}",
                    "condition_column": "condition",
                },
            },
        },
    ]
