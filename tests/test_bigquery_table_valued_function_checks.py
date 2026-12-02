import pytest
from open_data_contract_standard.model import Server

from datacontract.data_contract import DataContract
from datacontract.engines.checks.check_spec import MetricType
from datacontract.engines.checks.create_checks import create_checks
from datacontract.engines.ibis.native_type import fetch_native_types


class _Con:
    def __init__(self, data_type):
        self._rows = [(data_type,)]
        self.queries = []

    def raw_sql(self, query):
        self.queries.append(query)
        return self

    def fetchall(self):
        return self._rows

    def close(self):
        pass


SERVER = Server(server="bigquery", type="bigquery", project="p", dataset="d")


def test_the_column_types_of_a_table_function_come_from_its_routine():
    con = _Con("TABLE<id STRING, tags ARRAY<STRING>, address STRUCT<city STRING, zips ARRAY<INT64>>>")

    native_types = fetch_native_types(con, SERVER, "fn", function=True)

    assert native_types == {
        "id": "STRING",
        "tags": "ARRAY<STRING>",
        "address": "STRUCT<city STRING, zips ARRAY<INT64>>",
    }
    assert "`p.d`.INFORMATION_SCHEMA.ROUTINES" in con.queries[0]
    assert "routine_name = 'fn'" in con.queries[0]


@pytest.mark.parametrize("data_type", [None, "", "STRING", "TABLE<>", "TABLE<id"])
def test_a_table_function_without_a_readable_return_type_has_no_column_types(data_type):
    assert fetch_native_types(_Con(data_type), SERVER, "fn", function=True) is None


CONTRACT = """
apiVersion: v3.1.0
kind: DataContract
id: functions
name: functions
version: 1.0.0
status: active
schema:
  - name: {name}
    physicalType: {physical_type}
    quality:
      - type: sql
        query: SELECT COUNT(*) FROM {query_model}
        mustBeGreaterThan: 0
    properties:
      - name: id
        logicalType: string
"""


def _sql_check(physical_type, query_model):
    contract = CONTRACT.format(name="fn", physical_type=physical_type, query_model=query_model)
    odcs = DataContract(data_contract_str=contract).get_data_contract()
    return next(c for c in create_checks(odcs, SERVER) if c.type == "model_quality_sql")


@pytest.mark.parametrize("placeholder", ["{model}", "${table}", "'{object}'"])
def test_a_sql_rule_reading_the_model_of_a_table_function_is_a_warning(placeholder):
    check = _sql_check("table_valued_function", placeholder)

    assert (check.metric, check.preset_result) == (MetricType.UNSUPPORTED, "warning")
    assert "table function" in check.preset_reason


def test_a_sql_rule_with_its_own_call_of_a_table_function_runs():
    check = _sql_check("TABLE_VALUED_FUNCTION", "`p.d.fn`(NULL)")

    assert check.metric == MetricType.CUSTOM_SQL


def test_a_sql_rule_reading_the_model_of_a_table_runs():
    check = _sql_check("table", "{model}")

    assert check.metric == MetricType.CUSTOM_SQL
