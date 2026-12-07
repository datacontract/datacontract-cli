from datacontract.data_contract import DataContract
from datacontract.model.run import Check, Run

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


def test_checks_after_an_unsupported_format_are_skipped_behind_its_error():
    # The format is not supported in upper case, so no check gets to read the data
    run = DataContract(data_contract_str=CONTRACT.replace("format: parquet", "format: PARQUET")).test()

    assert run.result == "error"
    errors = [(check.name, check.reason) for check in run.checks if check.result == "error"]
    assert errors == [("Check that server type is supported", "Format PARQUET not yet supported by datacontract CLI")]
    unrun = [check for check in run.checks if check.result != "error"]
    assert unrun and {(check.result, check.reason) for check in unrun} == {("skipped", None)}


def test_checks_after_an_engine_level_failure_are_skipped_behind_it():
    # A connection failure is reported as a failed check without a key
    run = Run.create_run()
    run.checks.append(Check(type="field_is_present", key="orders__id__field_is_present", name="id is present"))
    run.checks.append(Check(type="general", name="Data Contract Tests", result="failed", reason="Connection refused"))

    run.finish()

    assert run.result == "failed"
    assert (run.checks[0].result, run.checks[0].reason) == ("skipped", None)


def test_a_check_that_did_not_run_without_an_error_is_one():
    # A failed check with a key is a finding on the data, not a reason the other checks did not run
    run = Run.create_run()
    run.checks.append(Check(type="field_is_present", key="orders__id__field_is_present", name="id is present"))
    run.checks.append(Check(type="field_is_unique", key="orders__id__field_is_unique", name="id is unique"))
    run.checks[1].result = "failed"

    run.finish()

    assert run.result == "error"
    assert (run.checks[0].result, run.checks[0].reason) == ("error", "This check did not run.")


def test_missing_file_is_reported_by_the_cli_itself():
    run = DataContract(data_contract_file="does-not-exist.yaml").test()
    assert [check.engine for check in run.checks] == ["datacontract-cli"]
