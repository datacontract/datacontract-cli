"""Every check gets its own result, also when several checks of a schema are alike (#1876)."""

from dataclasses import replace

from datacontract.data_contract import DataContract
from datacontract.engines import data_contract_test
from datacontract.engines.checks.create_checks import create_checks
from datacontract.lint.resolve import resolve_data_contract

CONTRACT = """apiVersion: v3.1.0
kind: DataContract
id: orders
version: 1.0.0
status: active
servers:
  - server: local
    type: local
    format: csv
    path: {path}
schema:
  - name: orders
    properties:
      - name: id
        logicalType: integer
        required: true
      - name: status
        logicalType: string
      - name: amount
        logicalType: integer
{amount}
    quality:
{quality}
"""

ORDERS = "id,status,amount\n1,open,10\n2,open,50\n3,closed,99\n"


def _test(tmp_path, amount="", quality="      []"):
    path = tmp_path / "orders.csv"
    path.write_text(ORDERS)
    contract = CONTRACT.format(path=path, amount=amount, quality=quality)
    return DataContract(data_contract_str=contract).test()


def _results(run):
    return {check.name: (check.result, check.reason) for check in run.checks if "present" not in check.name}


def test_duplicate_checks_on_different_columns_get_their_own_result(tmp_path):
    run = _test(
        tmp_path,
        quality="""      - type: library
        metric: duplicateValues
        arguments:
          properties: [status]
        mustBe: 0
      - type: library
        metric: duplicateValues
        arguments:
          properties: [id]
        mustBe: 0""",
    )

    results = _results(run)
    assert results["Check that model orders has duplicate_count = 0 for columns status"] == (
        "failed",
        "Actual duplicate_count(orders) was 1, expected = 0",
    )
    assert results["Check that model orders has duplicate_count = 0 for columns id"] == ("passed", None)
    assert run.result == "failed"


def test_both_exclusive_bounds_pass_on_values_between_them(tmp_path):
    run = _test(
        tmp_path,
        amount="""        logicalTypeOptions:
          exclusiveMinimum: 10
          exclusiveMaximum: 100""",
    )

    results = _results(run)
    assert results["Check that field amount is not equal to 10"] == (
        "failed",
        "Actual invalid_count(amount) was 1, expected = 0",
    )
    assert results["Check that field amount is not equal to 100"] == ("passed", None)
    assert results["Check that field id has no missing values"] == ("passed", None)


def test_rules_of_the_same_metric_get_their_own_result(tmp_path):
    run = _test(
        tmp_path,
        amount="""        quality:
          - type: library
            metric: invalidValues
            arguments:
              validValues: [10, 50, 99]
            mustBe: 0
          - type: library
            metric: invalidValues
            arguments:
              validValues: [10]
            mustBe: 0""",
        quality="""      - type: library
        metric: rowCount
        mustBeGreaterThan: 0
      - type: library
        metric: rowCount
        mustBeLessThan: 2""",
    )

    checks = {check.key: (check.result, check.reason) for check in run.checks}
    assert checks["orders__amount__field_invalid_values"] == ("passed", None)
    assert checks["orders__amount__field_invalid_values__2"] == (
        "failed",
        "Actual invalid_count(amount) was 2, expected = 0",
    )
    assert checks["orders__row_count"] == ("passed", None)
    assert checks["orders__row_count__2"] == ("failed", "Actual row_count(orders) was 3, expected < 2")


def test_two_freshness_entries_on_one_element_get_their_own_key():
    contract = resolve_data_contract(
        data_contract_str=CONTRACT.format(path="orders.csv", amount="", quality="      []")
        + """slaProperties:
  - property: freshness
    value: 1
    unit: d
    element: orders.id
    driver: operational
  - property: freshness
    value: 7
    unit: d
    element: orders.id
    driver: regulatory
"""
    )

    checks = create_checks(contract, contract.servers[0])

    assert [check.key for check in checks if check.type == "servicelevel_freshness"] == [
        "orders__id__servicelevel_freshness",
        "orders__id__servicelevel_freshness__2",
    ]


def test_checks_that_still_share_a_key_are_errors_with_a_warning(tmp_path, monkeypatch):
    # A safety net in case a future check reuses a key: repeat the row count check by hand
    def create_checks_with_a_repeated_key(*args, **kwargs):
        specs = create_checks(*args, **kwargs)
        row_count = next(spec for spec in specs if spec.key == "orders__row_count")
        return [*specs, replace(row_count, name="A second row count check")]

    monkeypatch.setattr(data_contract_test, "create_checks", create_checks_with_a_repeated_key)
    run = _test(
        tmp_path,
        quality="""      - type: library
        metric: rowCount
        mustBeGreaterThan: 0""",
    )

    results = _results(run)
    reason = "Another check has the same key 'orders__row_count', so their results cannot be told apart."
    assert results["Check that model orders has row_count > 0"] == ("error", reason)
    assert results["A second row count check"] == ("error", reason)
    assert results["Check that field id has no missing values"] == ("passed", None)
    assert any(log.level == "WARN" and "orders__row_count" in log.message for log in run.logs)
