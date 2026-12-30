import duckdb
import pytest

from datacontract.data_contract import DataContract
from datacontract.model.run import ResultEnum

_CONTRACT = """
apiVersion: v3.1.0
kind: DataContract
id: items
version: 1.0.0
status: active
servers:
  - server: local
    type: local
    path: {path}
    format: parquet
schema:
  - name: items
    properties:
      - name: code
        logicalType: {logical_type}
        quality:
          - type: library
            metric: {metric}
            arguments:
              {argument}: {values}
            mustBe: {expected}
      - name: price
        logicalType: number
        required: true
"""


def _results(tmp_path, codes: str, metric: str, values: str, expected: int, logical_type: str = "string"):
    path = tmp_path / "items.parquet"
    duckdb.sql(f"copy (select code, 5.0::double as price from (values {codes}) t(code)) to '{path}'")
    contract = _CONTRACT.format(
        path=path,
        metric=metric,
        argument="validValues" if metric == "invalidValues" else metric,
        values=values,
        expected=expected,
        logical_type=logical_type,
    )
    run = DataContract(data_contract_str=contract).test()
    print(run.pretty())
    return {(check.field, check.type): check.result for check in run.checks}


@pytest.mark.parametrize(
    "codes, metric, values, expected",
    [
        ("('0'), ('N/A')", "missingValues", "[0]", 1),
        ("('0'), ('00')", "missingValues", "[0]", 1),
        ("('0'), ('N/A')", "invalidValues", "[0]", 1),
        ("('1.5'), ('N/A')", "missingValues", "[1.5]", 1),
        ("('true'), ('N/A')", "missingValues", "[true]", 1),
        ("('0'), ('N/A')", "missingValues", "[0, 'N/A']", 2),
    ],
)
def test_unquoted_values_are_compared_as_text_with_a_string_column(tmp_path, codes, metric, values, expected):
    results = _results(tmp_path, codes, metric, values, expected)

    assert results["code", f"field_{metric.removesuffix('Values')}_values"] == ResultEnum.passed
    assert results["price", "field_required"] == ResultEnum.passed


def test_values_stay_numbers_for_a_number_column(tmp_path):
    results = _results(tmp_path, "(0), (1)", "missingValues", "[0]", 1, logical_type="integer")

    assert results["code", "field_missing_values"] == ResultEnum.passed
