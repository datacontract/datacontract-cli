from datacontract.data_contract import DataContract

CONTRACT = """
apiVersion: v3.0.2
kind: DataContract
id: engine_test
version: 1.0.0
status: active
servers:
  - server: local
    type: local
    path: ./fixtures/parquet/data/combined.parquet
    format: parquet
schema:
  - name: combined
    properties:
      - name: integer_field
        logicalType: integer
        required: true
        unique: true
      - name: string_field
        logicalType: string
"""


def test_full_run_reports_one_engine_throughout():
    run = DataContract(data_contract_str=CONTRACT).test()
    assert {check.engine for check in run.checks} == {"datacontract-cli"}


def test_metadata_only_run_reports_one_engine_throughout():
    # The skipped row-value checks carry the engine too.
    run = DataContract(data_contract_str=CONTRACT, metadata_only=True).test()
    assert {check.engine for check in run.checks} == {"datacontract-cli"}
    assert any(check.result == "skipped" for check in run.checks)


def test_a_check_that_did_not_run_is_an_error():
    # The format is not supported in upper case, so no check gets to read the data
    run = DataContract(data_contract_str=CONTRACT.replace("format: parquet", "format: PARQUET")).test()

    assert run.result == "error"
    unrun = [check for check in run.checks if check.name != "Check that server type is supported"]
    assert unrun and {(check.result, check.reason) for check in unrun} == {
        ("error", "The check did not run. The other errors and warnings of this run say why.")
    }


def test_missing_file_is_reported_by_the_cli_itself():
    run = DataContract(data_contract_file="does-not-exist.yaml").test()
    assert [check.engine for check in run.checks] == ["datacontract-cli"]
