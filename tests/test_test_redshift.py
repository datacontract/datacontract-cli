"""Smoke test for the Redshift test path against a Postgres testcontainer.

Redshift has no dedicated ibis backend; it rides the Postgres backend over the
Postgres wire protocol (see ``connect_ibis``), with two compatibility patches on
top: tables are qualified with the configured ``schema`` (#1338) and the column
introspection query is rewritten to drop the ``pg_catalog.pg_enum`` join that
Redshift does not expose (``redshift_patch``).

No real Redshift is reachable in CI, so this exercises the full ``type: redshift``
code path — connect branch, schema-qualified introspection, the pg_enum-free
``get_schema``, the batched aggregations, a pattern check, and custom SQL quality
checks — against a wire-compatible Postgres. It proves the redshift branch and
the patched introspection produce correct schemas and a passing run end-to-end;
it cannot catch Redshift-only dialect divergences (POSIX regex, temp-view-backed
``con.sql`` falling back to ``raw_sql``), which need a live cluster.
"""

import pytest
import yaml
from testcontainers.postgres import PostgresContainer

from datacontract.data_contract import DataContract
from datacontract.model.exceptions import DataContractException
from datacontract.model.run import ResultEnum

postgres = PostgresContainer("postgres:16")


@pytest.fixture(scope="function", autouse=True)
def postgres_container(request):
    postgres.start()

    def remove_container():
        postgres.stop()

    request.addfinalizer(remove_container)


def test_test_redshift_path_via_postgres_wire(postgres_container, monkeypatch):
    monkeypatch.setenv("DATACONTRACT_REDSHIFT_USERNAME", postgres.username)
    monkeypatch.setenv("DATACONTRACT_REDSHIFT_PASSWORD", postgres.password)
    _init_sql("fixtures/postgres/data/data.sql")

    data_contract_str = _setup_datacontract("fixtures/redshift/odcs.yaml")
    data_contract = DataContract(data_contract_str=data_contract_str)

    run = data_contract.test()

    print(run.pretty())
    assert run.result == "passed"
    assert all(check.result == ResultEnum.passed for check in run.checks)


def test_test_redshift_wrong_physical_type_fails(postgres_container, monkeypatch):
    """A physicalType is only checked when the catalog is read: one that differs
    from the column must fail, not fall back to a passing logicalType check."""
    monkeypatch.setenv("DATACONTRACT_REDSHIFT_USERNAME", postgres.username)
    monkeypatch.setenv("DATACONTRACT_REDSHIFT_PASSWORD", postgres.password)
    _init_sql("fixtures/postgres/data/data.sql")

    data_contract_str = _setup_datacontract("fixtures/redshift/odcs.yaml").replace(
        "physicalType: integer", "physicalType: bigint"
    )

    run = DataContract(data_contract_str=data_contract_str).test()

    failed = {check.name: check.reason for check in run.checks if check.result != ResultEnum.passed}
    assert failed == {
        "Check that field field_two has physical type bigint": "expected physical type 'bigint' but the column is 'integer'"
    }


def test_test_redshift_backslash_before_a_quote_does_not_end_a_string(postgres_container, monkeypatch):
    """Redshift reads a backslash in a string as an escape, as Postgres does with `standard_conforming_strings` off.
    A value of the contract stays a value there, and a pattern in custom SQL and in a row filter keeps matching."""
    monkeypatch.setenv("DATACONTRACT_REDSHIFT_USERNAME", postgres.username)
    monkeypatch.setenv("DATACONTRACT_REDSHIFT_PASSWORD", postgres.password)
    _init_sql("fixtures/postgres/data/data.sql")
    _psql(f"ALTER DATABASE {postgres.dbname} SET standard_conforming_strings = off")

    contract = yaml.safe_load(_setup_datacontract("fixtures/redshift/odcs.yaml"))
    contract["servers"][0]["host"] = "127.0.0.1"
    # Escaped as for Postgres, this value would end the query of the checks, which names the filtered table `t2`
    injection = r"\') THEN 1 ELSE 0 END) FROM my_table AS t2; CREATE TABLE injected (i int); COMMIT; --"
    field_one = contract["schema"][0]["properties"][0]
    field_one["logicalTypeOptions"] = {"pattern": r"-\\d{3}-"}
    field_one["quality"] = [
        {"metric": "missingValues", "arguments": {"missingValues": [injection]}, "mustBe": 0},
    ]
    contract["schema"][0]["quality"] = [
        {"type": "sql", "query": rf"SELECT COUNT(*) FROM my_table WHERE field_one ~ {pattern}", "mustBe": 10}
        for pattern in (r"'-\\d{3}-'", r"$$-\\d{3}-$$")
    ]

    run = DataContract(data_contract_str=yaml.safe_dump(contract), filter=r"field_one ~ $$-\\d{3}-$$").test()

    assert {check.name: check.reason for check in run.checks if check.result != ResultEnum.passed} == {}
    assert _psql("SELECT to_regclass('injected') IS NULL") == "t"


def _psql(sql):
    exit_code, output = postgres.exec(["psql", "-U", postgres.username, "-d", postgres.dbname, "-Atc", sql])
    assert exit_code == 0, output
    return output.decode().strip()


def _setup_datacontract(file):
    with open(file) as data_contract_file:
        data_contract_str = data_contract_file.read()
    port = postgres.get_exposed_port(5432)
    # The fixture uses the default Redshift port 5439 as a placeholder.
    return data_contract_str.replace("5439", str(port))


def _init_sql(file_path):
    try:
        import psycopg2
    except ImportError as e:
        raise DataContractException(
            type="schema",
            result="failed",
            name="postgres extra missing",
            reason="Install the extra datacontract-cli[postgres] to use postgres",
            engine="datacontract-cli",
            original_exception=e,
        )

    connection = psycopg2.connect(
        database=postgres.dbname,
        user=postgres.username,
        password=postgres.password,
        host=postgres.get_container_host_ip(),
        port=postgres.get_exposed_port(5432),
    )
    cursor = connection.cursor()
    with open(file_path, "r") as sql_file:
        cursor.execute(sql_file.read())
    connection.commit()
    cursor.close()
    connection.close()
