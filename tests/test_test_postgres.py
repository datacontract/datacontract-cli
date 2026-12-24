import ibis
import pytest
from testcontainers.postgres import PostgresContainer

from datacontract.data_contract import DataContract
from datacontract.engines.ibis.ibis_check_execute import _run_scalar
from datacontract.model.exceptions import DataContractException
from datacontract.model.run import ResultEnum
from tests.dcs_deprecation import assert_dcs_deprecation_is_the_only_warning, without_dcs_deprecation

# logging.basicConfig(level=logging.DEBUG, force=True)


postgres = PostgresContainer("postgres:16")


@pytest.fixture(scope="function", autouse=True)
def postgres_container(request):
    postgres.start()

    def remove_container():
        postgres.stop()

    request.addfinalizer(remove_container)


def test_test_postgres(postgres_container, monkeypatch):
    monkeypatch.setenv("DATACONTRACT_POSTGRES_USERNAME", postgres.username)
    monkeypatch.setenv("DATACONTRACT_POSTGRES_PASSWORD", postgres.password)
    _init_sql("fixtures/postgres/data/data.sql")

    datacontract_file = "fixtures/postgres/datacontract.yaml"
    data_contract_str = _setup_datacontract(datacontract_file)
    data_contract = DataContract(data_contract_str=data_contract_str)

    run = data_contract.test()

    print(run)
    assert_dcs_deprecation_is_the_only_warning(run)
    assert all(check.result == ResultEnum.passed for check in without_dcs_deprecation(run))


def test_test_postgres_odcs(postgres_container, monkeypatch):
    monkeypatch.setenv("DATACONTRACT_POSTGRES_USERNAME", postgres.username)
    monkeypatch.setenv("DATACONTRACT_POSTGRES_PASSWORD", postgres.password)
    _init_sql("fixtures/postgres/data/data.sql")

    datacontract_file = "fixtures/postgres/odcs.yaml"
    data_contract_str = _setup_datacontract(datacontract_file)
    data_contract = DataContract(data_contract_str=data_contract_str)

    run = data_contract.test()

    print(run.pretty())
    assert run.result == "passed"
    assert all(check.result == "passed" for check in run.checks)


def test_test_postgres_odcs_postgresql_server_type(postgres_container, monkeypatch):
    """`postgresql` is the other spelling ODCS allows for the same system, so a
    contract using it must test exactly like `type: postgres`."""
    monkeypatch.setenv("DATACONTRACT_POSTGRES_USERNAME", postgres.username)
    monkeypatch.setenv("DATACONTRACT_POSTGRES_PASSWORD", postgres.password)
    _init_sql("fixtures/postgres/data/data.sql")

    data_contract_str = _setup_datacontract("fixtures/postgres/odcs.yaml").replace(
        "type: postgres\n", "type: postgresql\n"
    )
    assert "type: postgresql" in data_contract_str

    run = DataContract(data_contract_str=data_contract_str).test()

    print(run.pretty())
    assert run.result == "passed"
    assert all(check.result == "passed" for check in run.checks)


def test_test_postgres_odcs_filter(postgres_container, monkeypatch):
    monkeypatch.setenv("DATACONTRACT_POSTGRES_USERNAME", postgres.username)
    monkeypatch.setenv("DATACONTRACT_POSTGRES_PASSWORD", postgres.password)
    _init_sql("fixtures/postgres/data/data.sql")

    data_contract_str = _setup_datacontract("fixtures/postgres/odcs.yaml")
    run = DataContract(data_contract_str=data_contract_str, filter="field_two > 40").test()

    print(run.pretty())
    assert run.result == "passed"
    assert all(check.result == "passed" for check in run.checks)


def test_a_quality_rule_runs_as_a_single_statement(postgres_container):
    con = ibis.postgres.connect(
        host=postgres.get_container_host_ip(),
        port=postgres.get_exposed_port(5432),
        user=postgres.username,
        password=postgres.password,
        database=postgres.dbname,
    )

    # written back by sqlglot, the first string ends only at the start of the second one
    assert _run_scalar(con, "SELECT E'a\\\\', '; CREATE TABLE pwned AS SELECT 1; --'", None) == "a\\"
    # ibis cannot run this one, as a view has no two columns of the same name
    assert _run_scalar(con, "SELECT 1 AS n, 2 AS n;", None) == 1
    assert con.list_tables() == []


def test_test_postgres_case_sensitive_table_name(postgres_container, monkeypatch):
    monkeypatch.setenv("DATACONTRACT_POSTGRES_USERNAME", postgres.username)
    monkeypatch.setenv("DATACONTRACT_POSTGRES_PASSWORD", postgres.password)
    _init_sql("fixtures/postgres/data/data_case_sensitive.sql")

    datacontract_file = "fixtures/postgres/datacontract_case_sensitive.yaml"
    data_contract_str = _setup_datacontract(datacontract_file)
    data_contract = DataContract(data_contract_str=data_contract_str)

    run = data_contract.test()

    print(run)
    assert_dcs_deprecation_is_the_only_warning(run)
    assert all(check.result == "passed" for check in without_dcs_deprecation(run))


def test_test_postgres_case_sensitive_table_name_odcs(postgres_container, monkeypatch):
    monkeypatch.setenv("DATACONTRACT_POSTGRES_USERNAME", postgres.username)
    monkeypatch.setenv("DATACONTRACT_POSTGRES_PASSWORD", postgres.password)
    _init_sql("fixtures/postgres/data/data_case_sensitive.sql")

    datacontract_file = "fixtures/postgres/odcs_case_sensitive.odcs.yaml"
    data_contract_str = _setup_datacontract(datacontract_file)
    data_contract = DataContract(data_contract_str=data_contract_str)

    run = data_contract.test()

    print(run.pretty())
    assert run.result == "passed"
    assert all(check.result == "passed" for check in run.checks)


def test_test_postgres_servicelevels_freshness_should_fail(postgres_container, monkeypatch):
    monkeypatch.setenv("DATACONTRACT_POSTGRES_USERNAME", postgres.username)
    monkeypatch.setenv("DATACONTRACT_POSTGRES_PASSWORD", postgres.password)
    _init_sql("fixtures/postgres/data/data.sql")

    datacontract_file = "fixtures/postgres/datacontract_servicelevels.yaml"
    data_contract_str = _setup_datacontract(datacontract_file)
    data_contract = DataContract(data_contract_str=data_contract_str)

    run = data_contract.test()

    print(run.pretty())
    assert run.result == "failed"


def test_test_postgres_servicelevels_freshness_should_fail_odcs(postgres_container, monkeypatch):
    monkeypatch.setenv("DATACONTRACT_POSTGRES_USERNAME", postgres.username)
    monkeypatch.setenv("DATACONTRACT_POSTGRES_PASSWORD", postgres.password)
    _init_sql("fixtures/postgres/data/data.sql")

    datacontract_file = "fixtures/postgres/servicelevels.odcs.yaml"
    data_contract_str = _setup_datacontract(datacontract_file)
    data_contract = DataContract(data_contract_str=data_contract_str)

    run = data_contract.test()

    print(run.pretty())
    assert run.result == "failed"
    # Must fail because the data is stale (a measurement happened), not because
    # the logical schema object name was read as the relation name.
    freshness = next(c for c in run.checks if c.type == "servicelevel_freshness")
    assert freshness.result == "failed"
    assert freshness.diagnostics is not None
    assert freshness.diagnostics["age_seconds"] > 3600


def _setup_datacontract(file):
    with open(file) as data_contract_file:
        data_contract_str = data_contract_file.read()
    port = postgres.get_exposed_port(5432)
    data_contract_str = data_contract_str.replace("5432", str(port))
    return data_contract_str


def test_test_postgres_odcs_wrong_physical_type_fails(postgres_container, monkeypatch):
    """A physicalType is only checked when the catalog is read: one that differs
    from the column must fail, not fall back to a passing logicalType check."""
    monkeypatch.setenv("DATACONTRACT_POSTGRES_USERNAME", postgres.username)
    monkeypatch.setenv("DATACONTRACT_POSTGRES_PASSWORD", postgres.password)
    _init_sql("fixtures/postgres/data/data.sql")

    data_contract_str = _setup_datacontract("fixtures/postgres/odcs.yaml").replace(
        "physicalType: integer", "physicalType: bigint"
    )

    run = DataContract(data_contract_str=data_contract_str).test()

    failed = {check.name: check.reason for check in run.checks if check.result != ResultEnum.passed}
    assert failed == {
        "Check that field field_two has physical type bigint": "expected physical type 'bigint' but the column is 'integer'"
    }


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
        sql_commands = sql_file.read()
        cursor.execute(sql_commands)
    connection.commit()
    cursor.close()
    connection.close()


def test_catalog_views_are_checked_like_tables(postgres_container, monkeypatch):
    monkeypatch.setenv("DATACONTRACT_POSTGRES_USERNAME", postgres.username)
    monkeypatch.setenv("DATACONTRACT_POSTGRES_PASSWORD", postgres.password)
    _init_sql("fixtures/postgres/data/data.sql")
    import psycopg2

    with psycopg2.connect(
        database=postgres.dbname,
        user=postgres.username,
        password=postgres.password,
        host=postgres.get_container_host_ip(),
        port=postgres.get_exposed_port(5432),
    ) as connection:
        connection.cursor().execute("ANALYZE")
    contract = f"""apiVersion: v3.1.0
kind: DataContract
id: postgres-catalog
name: Postgres catalog
version: 1.0.0
status: active
servers:
  - server: catalog
    type: postgres
    host: localhost
    port: {postgres.get_exposed_port(5432)}
    database: {postgres.dbname}
    schema: pg_catalog
schema:
  - name: pg_stat_user_tables
    quality:
      - type: sql
        description: Every table in the public schema has fresh statistics
        query: |
          SELECT COUNT(*) FROM pg_stat_user_tables
          WHERE schemaname = 'public' AND COALESCE(last_autoanalyze, last_analyze, '-infinity') < now() - interval '1 day'
        mustBe: 0
    properties:
      - name: relname
        logicalType: string
        physicalType: name
        required: true
        logicalTypeOptions:
          pattern: "^[a-z_]+$"
      - name: n_live_tup
        logicalType: integer
        logicalTypeOptions:
          maximum: 100000000
"""

    run = DataContract(data_contract_str=contract).test()

    assert run.result == "passed", [(c.name, c.reason) for c in run.checks if c.result != "passed"]


def test_mixed_case_schema_and_a_column_type_ibis_cannot_map(postgres_container, monkeypatch):
    """A schema created with quotes, such as "Reporting", is found, and a column ibis
    cannot type (regclass) does not stop the other columns from being checked."""
    monkeypatch.setenv("DATACONTRACT_POSTGRES_USERNAME", postgres.username)
    monkeypatch.setenv("DATACONTRACT_POSTGRES_PASSWORD", postgres.password)
    import psycopg2

    with psycopg2.connect(
        database=postgres.dbname,
        user=postgres.username,
        password=postgres.password,
        host=postgres.get_container_host_ip(),
        port=postgres.get_exposed_port(5432),
    ) as connection:
        connection.cursor().execute(
            'CREATE SCHEMA "Reporting";'
            'CREATE TABLE "Reporting"."MonthlyRevenue" ("Month" date NOT NULL, "RevenueEUR" numeric(14,2), source regclass);'
            """INSERT INTO "Reporting"."MonthlyRevenue" VALUES ('2026-10-01', 1200.50, 'pg_class');"""
        )
    contract = f"""apiVersion: v3.1.0
kind: DataContract
id: postgres-mixed-case
name: Postgres mixed case
version: 1.0.0
status: active
servers:
  - server: production
    type: postgres
    host: localhost
    port: {postgres.get_exposed_port(5432)}
    database: {postgres.dbname}
    schema: Reporting
schema:
  - name: MonthlyRevenue
    quality:
      - metric: rowCount
        mustBe: 1
    properties:
      - name: Month
        logicalType: date
        physicalType: date
        required: true
      - name: RevenueEUR
        logicalType: number
        physicalType: numeric(14,2)
"""

    run = DataContract(data_contract_str=contract).test()

    assert run.result == "passed", [(c.name, c.reason) for c in run.checks if c.result != "passed"]


def test_an_enum_column_has_the_physical_type_of_its_enum(postgres_container, monkeypatch):
    monkeypatch.setenv("DATACONTRACT_POSTGRES_USERNAME", postgres.username)
    monkeypatch.setenv("DATACONTRACT_POSTGRES_PASSWORD", postgres.password)
    import psycopg2

    with psycopg2.connect(
        database=postgres.dbname,
        user=postgres.username,
        password=postgres.password,
        host=postgres.get_container_host_ip(),
        port=postgres.get_exposed_port(5432),
    ) as connection:
        connection.cursor().execute(
            "CREATE SCHEMA ledger;"
            "CREATE TYPE ledger.operation_type AS ENUM ('credit', 'debit');"
            "CREATE TABLE ledger.movements (id bigint PRIMARY KEY, operation_type ledger.operation_type NOT NULL);"
            "INSERT INTO ledger.movements VALUES (1, 'credit');"
        )
    contract = f"""apiVersion: v3.2.0
kind: DataContract
id: postgres-enum
name: Postgres enum
version: 1.0.0
status: active
servers:
  - server: production
    type: postgres
    host: localhost
    port: {postgres.get_exposed_port(5432)}
    database: {postgres.dbname}
    schema: ledger
schema:
  - name: movements
    properties:
      - name: id
        logicalType: integer
        physicalType: bigint
      - name: operation_type
        logicalType: string
        physicalType: operation_type
        required: true
"""

    run = DataContract(data_contract_str=contract).test()

    assert run.result == "passed", [(c.name, c.reason) for c in run.checks if c.result != "passed"]
    assert any("physical type operation_type" in c.name and c.result == "passed" for c in run.checks)

    # Contracts imported before enums were read by name declare USER-DEFINED.
    run = DataContract(
        data_contract_str=contract.replace("physicalType: operation_type", "physicalType: USER-DEFINED")
    ).test()

    assert run.result == "passed", [(c.name, c.reason) for c in run.checks if c.result != "passed"]
    assert any("physical type USER-DEFINED" in c.name and c.result == "passed" for c in run.checks)


@pytest.mark.parametrize("declared, result", [("text[]", "passed"), ("ARRAY", "passed"), ("integer[]", "failed")])
def test_an_array_column_has_the_physical_type_of_its_elements(postgres_container, monkeypatch, declared, result):
    monkeypatch.setenv("DATACONTRACT_POSTGRES_USERNAME", postgres.username)
    monkeypatch.setenv("DATACONTRACT_POSTGRES_PASSWORD", postgres.password)
    import psycopg2

    with psycopg2.connect(
        database=postgres.dbname,
        user=postgres.username,
        password=postgres.password,
        host=postgres.get_container_host_ip(),
        port=postgres.get_exposed_port(5432),
    ) as connection:
        connection.cursor().execute(
            "CREATE SCHEMA IF NOT EXISTS tagging;"
            "CREATE TABLE IF NOT EXISTS tagging.labels (id bigint PRIMARY KEY, tags text[]);"
        )
    contract = f"""apiVersion: v3.2.0
kind: DataContract
id: postgres-array
name: Postgres array
version: 1.0.0
status: active
servers:
  - server: production
    type: postgres
    host: localhost
    port: {postgres.get_exposed_port(5432)}
    database: {postgres.dbname}
    schema: tagging
schema:
  - name: labels
    properties:
      - name: id
        logicalType: integer
        physicalType: bigint
      - name: tags
        logicalType: array
        physicalType: {declared}
        items:
          logicalType: string
"""

    run = DataContract(data_contract_str=contract).test()

    assert [c.result for c in run.checks if "has physical type" in c.name and c.field == "tags"] == [result]


def _orders_contract(*queries, must_be=1):
    rules = "".join(
        f"""      - type: sql
        query: |
          {query}
        mustBe: {must_be}
"""
        for query in queries
    )
    return f"""apiVersion: v3.1.0
kind: DataContract
id: postgres-orders
name: Postgres orders
version: 1.0.0
status: active
servers:
  - server: production
    type: postgres
    host: 127.0.0.1
    port: {postgres.get_exposed_port(5432)}
    database: {postgres.dbname}
    schema: public
schema:
  - name: orders
    quality:
      - metric: rowCount
        mustBe: 1
{rules}    properties:
      - name: note
        logicalType: string
"""


@pytest.fixture
def orders(postgres_container, monkeypatch):
    """A table and functions of the database that do more than read, whose names sql_guard cannot know."""
    monkeypatch.setenv("DATACONTRACT_POSTGRES_USERNAME", postgres.username)
    monkeypatch.setenv("DATACONTRACT_POSTGRES_PASSWORD", postgres.password)
    import psycopg2

    connection = psycopg2.connect(
        database=postgres.dbname,
        user=postgres.username,
        password=postgres.password,
        host="127.0.0.1",
        port=postgres.get_exposed_port(5432),
    )
    connection.autocommit = True
    cursor = connection.cursor()
    cursor.execute("""
        CREATE TABLE orders (note text);
        INSERT INTO orders VALUES ('a\\b');
        CREATE FUNCTION drop_orders() RETURNS int LANGUAGE plpgsql AS 'BEGIN DROP TABLE orders; RETURN 1; END';
    """)
    yield cursor
    connection.close()


def _quality(run):
    return [(check.result, check.reason) for check in run.checks if check.type == "model_quality_sql"]


def _order_count(cursor):
    cursor.execute("SELECT count(*) FROM orders")
    return cursor.fetchone()[0]


# Each reads as three columns with standard strings; where the backslash ends a string later or earlier, the DROP runs
_HIDDEN_DROPS = [
    r"SELECT 1 AS a, 'x\' AS b, '; DROP TABLE orders; --' AS c",
    r"SELECT 1 AS a, E'\\' AS b, '; DROP TABLE orders; --' AS c",
]


def test_a_backslash_in_a_quality_rule_does_not_move_the_end_of_a_string(orders):
    """Whatever the setting of the database, and with a rule before it that tries to change the setting."""
    orders.execute(f"ALTER DATABASE {postgres.dbname} SET standard_conforming_strings = off")
    contract = _orders_contract("SELECT set_config('standard_conforming_strings', 'off', false)", *_HIDDEN_DROPS)
    assert r"'x\' AS b" in contract and r"E'\\' AS b" in contract

    run = DataContract(data_contract_str=contract).test()

    refused, *hidden_drops = _quality(run)
    assert refused[0] == ResultEnum.failed and "set_config" in refused[1]
    assert hidden_drops == [(ResultEnum.passed, None)] * 2
    assert _order_count(orders) == 1


def test_a_quality_rule_cannot_write_through_a_function_of_the_database(orders):
    run = DataContract(data_contract_str=_orders_contract("SELECT drop_orders()", "SELECT count(*) FROM orders")).test()

    refused, after = _quality(run)
    assert refused[0] == ResultEnum.failed and "read-only transaction" in refused[1]
    assert after == (ResultEnum.passed, None)
    assert _order_count(orders) == 1


def test_a_second_statement_does_not_run_when_the_guard_misses_it(orders, monkeypatch):
    monkeypatch.setattr("datacontract.engines.checks.create_checks.refusal_reason", lambda *args: None)

    run = DataContract(data_contract_str=_orders_contract("SELECT 1; COMMIT; DROP TABLE orders")).test()

    [(result, reason)] = _quality(run)
    assert result == ResultEnum.failed and "multiple commands" in reason
    assert _order_count(orders) == 1


@pytest.mark.parametrize(
    "row_filter, reason",
    [
        ("drop_orders() = 1", "read-only transaction"),
        (r"note = E'\\' OR note = '; DROP TABLE orders; --'", ""),
        ("no_such_column = 1", "no_such_column"),
    ],
)
def test_a_row_filter_that_writes_or_cannot_be_applied_fails_the_checks(orders, row_filter, reason):
    run = DataContract(data_contract_str=_orders_contract("SELECT 1"), filter=row_filter).test()

    [row_count] = [check for check in run.checks if check.type == "row_count"]
    assert row_count.result != ResultEnum.passed and reason in row_count.reason  # whatever sqlglot makes of E'\\'
    assert _order_count(orders) == 1


def test_a_row_filter_reads_a_backslash_as_a_character(orders):
    run = DataContract(data_contract_str=_orders_contract("SELECT 1"), filter=r"note = 'a\b'").test()

    assert run.result == "passed", [(c.name, c.reason) for c in run.checks if c.result != "passed"]


def test_an_average_is_reported_without_trailing_zeros(orders):
    contract = _orders_contract("SELECT avg(x) FROM generate_series(1, 4) x", must_be=2)

    [(result, reason)] = _quality(DataContract(data_contract_str=contract).test())

    assert result == ResultEnum.failed and "was 2.5, expected" in reason


def test_ibis_still_writes_a_quality_rule_for_postgres(orders):
    """Postgres has no IFNULL, sqlglot writes it as COALESCE."""
    contract = _orders_contract("SELECT IFNULL(max(length(note)), 0) - 2 FROM orders", "SELECT NVL(NULL, 1)")

    assert _quality(DataContract(data_contract_str=contract).test()) == [(ResultEnum.passed, None)] * 2


def test_a_row_filter_applies_to_a_table_with_columns_of_any_type(orders):
    orders.execute("""
        CREATE TYPE mood AS ENUM ('happy', 'sad');
        ALTER TABLE orders ADD mood mood DEFAULT 'happy', ADD tags text[] DEFAULT '{a}',
            ADD price numeric(10, 2) DEFAULT 1.5, ADD payload jsonb DEFAULT '{"a": 1}', ADD span int4range;
    """)

    run = DataContract(data_contract_str=_orders_contract("SELECT 1"), filter="mood = 'happy' AND price > 1").test()

    assert run.result == "passed", [(c.name, c.reason) for c in run.checks if c.result != "passed"]


def test_a_quality_rule_that_ibis_would_change_runs_as_it_is(orders):
    contract = _orders_contract(
        r"SELECT count(*) FROM orders WHERE replace(note, E'\\', '/') = 'a/b'",
        r"SELECT count(*) FROM orders WHERE position(E'\\' in note) = 2",
        """SELECT count(*) FROM orders WHERE '{"it''s": "x"}'::jsonb ->> 'it''s' = 'x'""",
    )

    assert _quality(DataContract(data_contract_str=contract).test()) == [(ResultEnum.passed, None)] * 3
