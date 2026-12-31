import duckdb
import pytest
from open_data_contract_standard.model import SchemaProperty

from datacontract.data_contract import DataContract
from datacontract.export.sql_type_converter import convert_to_duckdb


@pytest.mark.parametrize(
    ("format", "expected"),
    [
        ("i8", "TINYINT"),
        ("i16", "SMALLINT"),
        ("i32", "INTEGER"),
        ("i64", "BIGINT"),
        ("i128", "HUGEINT"),
        ("u8", "UTINYINT"),
        ("u16", "USMALLINT"),
        ("u32", "UINTEGER"),
        ("u64", "UBIGINT"),
        ("u128", "UHUGEINT"),
    ],
)
def test_convert_to_duckdb_maps_integer_format(format, expected):
    field = SchemaProperty(name="value", logicalType="integer", logicalTypeOptions={"format": format})

    assert convert_to_duckdb(field) == expected


def test_convert_to_duckdb_defaults_integer_without_format_to_int32():
    field = SchemaProperty(name="value", logicalType="integer")

    assert convert_to_duckdb(field) == "INTEGER"


def test_parquet_integer_with_i64_format_does_not_abort_the_checks(tmp_path):
    parquet = tmp_path / "orders.parquet"
    duckdb.sql(
        f"COPY (SELECT 1::BIGINT AS id, 'a' AS code UNION ALL SELECT 3000000000, 'b') "
        f"TO '{parquet.as_posix()}' (FORMAT PARQUET)"
    )
    contract = f"""
apiVersion: v3.1.0
kind: DataContract
id: orders
version: 1.0.0
status: active
servers:
  - server: local
    type: local
    path: {parquet.as_posix()}
    format: parquet
schema:
  - name: orders
    properties:
      - name: id
        logicalType: integer
        logicalTypeOptions:
          format: i64
      - name: code
        logicalType: string
        required: true
"""

    run = DataContract(data_contract_str=contract).test()

    results = {c.name: c.result for c in run.checks}
    assert results["Check that field 'code' is present"] == "passed"
    assert results["Check that field 'id' is present"] == "passed"
    assert run.result in ("passed", "warning"), run.pretty()
    assert all(result in ("passed", "warning") for result in results.values()), run.pretty()
