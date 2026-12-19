import sqlglot
from open_data_contract_standard.model import SchemaObject, SchemaProperty
from sqlglot import exp
from typer.testing import CliRunner

from datacontract.cli import app
from datacontract.data_contract import DataContract
from datacontract.export.sql_exporter import _to_sql_query

# logging.basicConfig(level=logging.DEBUG, force=True)


def test_cli():
    runner = CliRunner()
    result = runner.invoke(app, ["export", "sql-query", "./fixtures/postgres-export/datacontract.yaml"])
    assert result.exit_code == 0


def test_to_sql_query_postgres():
    actual = DataContract(data_contract_file="fixtures/postgres-export/datacontract.yaml").export("sql-query")
    expected = """
-- Data Contract: postgres
-- SQL Dialect: postgres
select
    field_one,
    field_two,
    field_three
from my_table
"""
    assert actual.strip() == expected.strip()


def test_to_sql_query_snowflake():
    actual = DataContract(data_contract_file="fixtures/snowflake/datacontract.yaml").export(
        "sql-query", schema_name="orders"
    )
    expected = """
-- Data Contract: urn:datacontract:checkout:snowflake_orders_pii_v2
-- SQL Dialect: snowflake
select
    ORDER_ID,
    ORDER_TIMESTAMP,
    ORDER_TOTAL,
    CUSTOMER_ID,
    CUSTOMER_EMAIL_ADDRESS,
    PROCESSING_TIMESTAMP
from orders
"""
    assert actual.strip() == expected.strip()


def test_to_sql_query_physical_name():
    actual = DataContract(data_contract_file="fixtures/postgres-export-physical-name/datacontract.yaml").export(
        "sql-query"
    )
    expected = """
-- Data Contract: postgres-physical-name
-- SQL Dialect: postgres
select
    FIELD_ONE,
    FIELD_TWO,
    field_three
from my_table
"""
    assert actual.strip() == expected.strip()


def test_to_sql_query_contains_untrusted_names_in_identifiers():
    table_name = 'orders"\n; DROP TABLE audit; --'
    column_name = 'value"\n, (SELECT secret FROM audit); --'
    model = SchemaObject(name=table_name, properties=[SchemaProperty(name=column_name, logicalType="string")])

    statements = sqlglot.parse(_to_sql_query(f"analytics.{table_name}", model, "postgres"), dialect="postgres")
    identifiers = {identifier.this for statement in statements for identifier in statement.find_all(exp.Identifier)}

    assert len(statements) == 1
    assert statements[0].find(exp.Drop) is None
    assert {table_name, column_name} <= identifiers
