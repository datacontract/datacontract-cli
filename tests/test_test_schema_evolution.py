import duckdb
import pytest

from datacontract.data_contract import DataContract

CASE_CONTRACT = """apiVersion: v3.1.0
kind: DataContract
id: orders
version: 1.0.0
status: active
servers:
  - server: local
    type: local
    format: {format}
    path: {path}
schema:
  - name: orders
    properties:
      - name: order_id
        logicalType: integer
      - name: amount
        logicalType: integer
        logicalTypeOptions:
          minimum: 0
"""


@pytest.mark.parametrize("file_format", ["csv", "parquet"])
def test_a_column_is_matched_regardless_of_case(tmp_path, file_format):
    path = tmp_path / f"orders.{file_format}"
    duckdb.sql(f"COPY (SELECT 1 AS ORDER_ID, -500 AS Amount) TO '{path}' (FORMAT {file_format})")

    run = DataContract(data_contract_str=CASE_CONTRACT.format(format=file_format, path=path)).test()

    minimum = next(c for c in run.checks if c.name == "Check that field amount has a minimum of 0")
    assert minimum.result == "failed", run.pretty()
    assert minimum.reason == "Actual invalid_count(amount) was 1, expected = 0"


def test_csv_optional_field_missing_from_old_data():
    """Optional field not present in historical CSV data is correctly detected as missing"""
    data_contract = DataContract(
        data_contract_file="fixtures/schema-evolution/odcs-datacontract-cities-version-2.yaml", server="historical-csv"
    )

    run = data_contract.test()

    # field_is_present should detect that 'population' is missing from historical CSV
    assert run.result == "failed"
    missing_field_checks = [c for c in run.checks if c.type == "field_is_present" and c.field == "population"]
    assert len(missing_field_checks) == 1
    assert missing_field_checks[0].result == "failed"
    # Other field_is_present checks should still pass
    present_field_checks = [c for c in run.checks if c.type == "field_is_present" and c.field != "population"]
    assert all(c.result == "passed" for c in present_field_checks)


def test_csv_optional_field_present_in_new_data():
    """Optional field present in new CSV data should pass validation"""
    data_contract = DataContract(
        data_contract_file="fixtures/schema-evolution/odcs-datacontract-cities-version-2.yaml", server="current-csv"
    )

    run = data_contract.test()

    assert run.result == "passed"
    assert all(check.result == "passed" for check in run.checks)


def test_data_from_historical_and_current_schema_csv_mixed():
    """Combining CSV data written with historical and current schema passes validation"""
    data_contract = DataContract(
        data_contract_file="fixtures/schema-evolution/odcs-datacontract-cities-version-2.yaml",
        server="mixed-schema-csv",
    )

    run = data_contract.test()

    assert run.result == "passed"
    assert all(check.result == "passed" for check in run.checks)


def test_csv_optional_field_with_invalid_values():
    """Optional field in CSV with invalid values should fail validation"""
    data_contract = DataContract(
        data_contract_file="fixtures/schema-evolution/odcs-datacontract-cities-version-2.yaml",
        server="current-csv-invalid",
    )

    run = data_contract.test()

    assert run.result == "failed"
    # Should have at least one failed check for constraint violation
    assert any(check.result == "failed" for check in run.checks)


def test_csv_required_field_missing_fails():
    """Required field missing from CSV data should fail validation"""
    data_contract = DataContract(
        data_contract_file="fixtures/schema-evolution/odcs-datacontract-cities-version-3.yaml", server="historical-csv"
    )

    run = data_contract.test()

    assert run.result == "failed"


# Parquet Tests


def test_parquet_optional_field_missing_from_old_data():
    """Optional field not present in historical Parquet data is correctly detected as missing"""
    data_contract = DataContract(
        data_contract_file="fixtures/schema-evolution/odcs-datacontract-cities-version-2.yaml",
        server="historical-parquet",
    )

    run = data_contract.test()

    # field_is_present should detect that 'population' is missing from historical Parquet
    assert run.result == "failed"
    missing_field_checks = [c for c in run.checks if c.type == "field_is_present" and c.field == "population"]
    assert len(missing_field_checks) == 1
    assert missing_field_checks[0].result == "failed"
    # Other field_is_present checks should still pass
    present_field_checks = [c for c in run.checks if c.type == "field_is_present" and c.field != "population"]
    assert all(c.result == "passed" for c in present_field_checks)


def test_parquet_optional_field_present_in_new_data():
    """Optional field present in new Parquet data should pass validation"""
    data_contract = DataContract(
        data_contract_file="fixtures/schema-evolution/odcs-datacontract-cities-version-2.yaml", server="current-parquet"
    )

    run = data_contract.test()

    # parquet is read as the contract's types, so its type checks warn
    assert run.result == "warning"
    assert all(check.result == "passed" or check.type == "field_type" for check in run.checks)


def test_data_from_historical_and_current_schema_parquet_mixed():
    """Combining Parquet data written with historical and current schema passes validation"""
    data_contract = DataContract(
        data_contract_file="fixtures/schema-evolution/odcs-datacontract-cities-version-2.yaml",
        server="mixed-schema-parquet",
    )

    run = data_contract.test()

    # parquet is read as the contract's types, so its type checks warn
    assert run.result == "warning"
    assert all(check.result == "passed" or check.type == "field_type" for check in run.checks)


def test_parquet_optional_field_with_invalid_values():
    """Optional field in Parquet with invalid values should fail validation"""
    data_contract = DataContract(
        data_contract_file="fixtures/schema-evolution/odcs-datacontract-cities-version-2.yaml",
        server="current-parquet-invalid",
    )

    run = data_contract.test()

    assert run.result == "failed"
    # Should have at least one failed check for constraint violation
    assert any(check.result == "failed" for check in run.checks)


def test_parquet_required_field_missing_fails():
    """Required field missing from Parquet data should fail validation"""
    data_contract = DataContract(
        data_contract_file="fixtures/schema-evolution/odcs-datacontract-cities-version-3.yaml",
        server="historical-parquet",
    )

    run = data_contract.test()

    assert run.result == "failed"


def test_json_optional_field_missing_from_old_data():
    """An optional field that no record of historical JSON data has is fine: a JSON document may leave it out"""
    data_contract = DataContract(
        data_contract_file="fixtures/schema-evolution/odcs-datacontract-cities-version-2.yaml",
        server="historical-json",
    )

    run = data_contract.test()

    assert run.result == "passed", run.pretty()
    assert not [c for c in run.checks if c.type == "field_is_present" and c.field == "population"]


def test_json_optional_field_present_in_new_data():
    """Optional field present in new JSON data should pass validation"""
    data_contract = DataContract(
        data_contract_file="fixtures/schema-evolution/odcs-datacontract-cities-version-2.yaml", server="current-json"
    )

    run = data_contract.test()

    assert run.result == "passed"
    assert all(check.result == "passed" for check in run.checks)


def test_data_from_historical_and_current_schema_json_mixed():
    """Combining JSON data written with historical and current schema passes validation"""
    data_contract = DataContract(
        data_contract_file="fixtures/schema-evolution/odcs-datacontract-cities-version-2.yaml",
        server="mixed-schema-json",
    )

    run = data_contract.test()

    assert run.result == "passed"
    assert all(check.result == "passed" for check in run.checks)
