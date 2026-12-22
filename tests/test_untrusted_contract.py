"""A data contract carries SQL, so a contract the caller did not write must not
be able to reach the machine that runs it.

Two independent controls, tested here:
  1. custom SQL must be a read-only query -- for every data source
  2. duckdb is confined to the contract's own data locations
"""

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import duckdb
import fastjsonschema
import pytest
from fastapi.testclient import TestClient
from open_data_contract_standard.model import (
    DataQuality,
    OpenDataContractStandard,
    SchemaObject,
    SchemaProperty,
    Server,
)

from datacontract.api import ALLOW_LOCAL_FILES_ENV, API_KEY_ENV, app
from datacontract.data_contract import DataContract
from datacontract.engines.checks import sql_guard
from datacontract.engines.checks.create_checks import prepare_query
from datacontract.engines.checks.sql_guard import dialect_for_server_type, refusal_reason
from datacontract.engines.data_contract_test import resolve_row_filters
from datacontract.engines.ibis.connections import duckdb_connection
from datacontract.engines.ibis.connections.connect import _use_attached_database
from datacontract.engines.ibis.connections.duckdb_connection import (
    check_remote_location,
    get_duckdb_connection,
    restrict_to_paths,
    to_azure_storage_account,
)
from datacontract.model.exceptions import DataContractException
from datacontract.model.run import ResultEnum, Run

API_KEY = "test-api-key"

client = TestClient(app, headers={"x-api-key": API_KEY})


@pytest.fixture(autouse=True)
def _api_key(monkeypatch):
    monkeypatch.setenv(API_KEY_ENV, API_KEY)


def _contract(path: str, query: str = None, must_be: int = 0) -> str:
    quality = ""
    if query is not None:
        quality = f"""
    quality:
      - type: sql
        query: "{query}"
        mustBe: {must_be}
"""
    return f"""apiVersion: v3.0.2
kind: DataContract
id: orders
name: Orders
version: 1.0.0
status: active
servers:
  - server: production
    type: local
    path: {path}
    format: json
schema:
  - name: orders
    properties:
      - name: id
        logicalType: string
{quality}
"""


@pytest.fixture
def data_file(tmp_path):
    file = tmp_path / "orders.json"
    file.write_text('{"id": "1"}\n')
    return file


@pytest.fixture
def secret_file(tmp_path):
    file = tmp_path / "secret.txt"
    file.write_text("AWS_SECRET=super-secret-value")
    return file


# --- 1. custom SQL must be a read-only query -------------------------------


@pytest.mark.parametrize(
    "query",
    [
        "SELECT count(*) FROM orders",
        "WITH counted AS (SELECT count(*) AS n FROM orders) SELECT n FROM counted",
        "SELECT count(*) FROM orders UNION ALL SELECT count(*) FROM orders",
        "(SELECT count(*) FROM orders)",
        "SELECT count(*) FROM orders;",
    ],
)
def test_a_query_is_read_only(query):
    assert refusal_reason(query) is None


@pytest.mark.parametrize(
    "statement",
    [
        "DROP TABLE orders",
        "DELETE FROM orders",
        "INSERT INTO orders VALUES ('1')",
        "UPDATE orders SET id = '2'",
        "CREATE TABLE pwn AS SELECT 1",
        # a file write on duckdb, and command execution on postgres
        "COPY (SELECT 1) TO '/tmp/pwn.csv'",
        "COPY orders TO PROGRAM 'sh -c id'",
        "ATTACH '/tmp/pwn.db' AS pwn",
        "INSTALL httpfs",
        "LOAD httpfs",
        "SET enable_external_access = true",
        "PRAGMA version",
        # a second statement smuggled in behind a legitimate one
        "SELECT count(*) FROM orders; DROP TABLE orders",
        # not sql at all: refused rather than passed through
        "not a query",
    ],
)
def test_a_statement_that_is_not_a_query_is_refused(statement):
    assert refusal_reason(statement) is not None


@pytest.mark.parametrize(
    "server_type, query",
    [
        ("postgres", "WITH gone AS (DELETE FROM orders RETURNING id) SELECT count(*) FROM gone"),
        ("postgres", "WITH new AS (INSERT INTO orders VALUES (1) RETURNING id) SELECT count(*) FROM new"),
        ("postgres", "WITH new AS (UPDATE orders SET id = 1 RETURNING id) SELECT count(*) FROM new"),
        ("postgres", "SELECT * INTO copied FROM orders"),
        ("sqlserver", "SELECT * INTO copied FROM orders"),
    ],
)
def test_a_write_nested_in_a_select_is_refused(server_type, query):
    assert "read-only query" in refusal_reason(query, dialect_for_server_type(server_type))


@pytest.mark.parametrize(
    "query",
    [
        "SELECT count(*) FROM mysql_query('mysqldb', 'DELETE FROM orders')",
        "SELECT count(*) FROM MySQL_Query('mysqldb', 'DELETE FROM orders')",
        """SELECT count(*) FROM "mysql_query"('mysqldb', 'DELETE FROM orders')""",
        "SELECT count(*) FROM system.main.mysql_query('mysqldb', 'DELETE FROM orders')",
        "SELECT (SELECT count(*) FROM mysql_query('mysqldb', 'DELETE FROM orders'))",
        "SELECT * FROM mysql_execute('mysqldb', 'DELETE FROM orders')",
        "SELECT * FROM query('SELECT count(*) FROM mysql' || '_query(''mysqldb'', ''DELETE FROM orders'')')",
        "SELECT * FROM json_execute_serialized_sql(json_serialize_sql('SELECT 1'))",
    ],
)
def test_sql_given_as_text_is_refused_on_duckdb(query):
    """The guard cannot read the text, which duckdb or the attached database then runs."""
    assert "SQL given as text" in refusal_reason(query, "duckdb")


def test_a_column_named_like_a_refused_function_is_allowed():
    assert refusal_reason("SELECT count(query) FROM orders WHERE mysql_query IS NULL", "duckdb") is None


@pytest.mark.parametrize(
    "server_type, query",
    [
        ("snowflake", "SELECT count(*) FROM orders SAMPLE (10 ROWS)"),
        ("bigquery", "SELECT count(*) FROM `proj.ds.orders` WHERE DATE(order_ts) = CURRENT_DATE()"),
        ("databricks", "SELECT count(*) FROM orders TIMESTAMP AS OF '2026-01-01'"),
        ("sqlserver", "SELECT TOP 1 count(*) FROM orders"),
    ],
)
def test_dialect_specific_syntax_is_read_as_the_server_dialect(server_type, query):
    """A rule is read as the dialect of the server it runs against, so syntax that
    belongs to that technology survives the guard.

    Only the dialect result is asserted. Whether the same query *also* parses as
    generic SQL is a property of the sqlglot version, not of this code -- sqlglot
    30 reads Databricks' `TIMESTAMP AS OF` generically where 28 did not -- so
    asserting it fails the build on a routine dependency bump. That the fixtures
    still exercise dialect-specific syntax is checked in aggregate by
    tests/test_quality_sql_dialects.py instead."""
    assert refusal_reason(query, dialect_for_server_type(server_type)) is None


def test_the_server_dialect_still_refuses_what_is_not_a_query():
    for server_type in ("snowflake", "bigquery", "postgres", "local"):
        assert refusal_reason("DROP TABLE orders", dialect_for_server_type(server_type)) is not None


def test_server_types_run_in_duckdb_are_read_as_duckdb():
    """local/s3/gcs/azure/iceberg and mysql are queried through duckdb, so a rule
    on them is duckdb SQL."""
    for server_type in ("local", "s3", "gcs", "azure", "iceberg", "mysql"):
        assert dialect_for_server_type(server_type) == "duckdb"


def test_a_backslash_escape_cannot_hide_a_second_statement_on_mysql():
    """Read as MySQL, `\\'` is an escaped quote and this is one SELECT; duckdb, which
    runs it, ends the string there and runs the DROP."""
    query = "SELECT 1 AS x, 'a\\'; DROP TABLE orders; SELECT 1 AS y -- ' AS z"

    assert refusal_reason(query, dialect_for_server_type("mysql")) is not None


def test_a_backslash_in_a_name_cannot_hide_a_second_statement_on_mysql():
    quality = DataQuality(
        type="sql", query='SELECT COUNT(*) AS {field} FROM {model}; CREATE TABLE pwn AS SELECT 1; --"'
    )
    query = prepare_query(quality.query, "orders", ("a\\",), Server(server="production", type="mysql"))

    assert refusal_reason(query, dialect_for_server_type("mysql")) is not None


def test_a_nested_comment_cannot_hide_a_second_statement_on_postgres():
    """PostgreSQL nests block comments, so its comment ends only at the second `*/` and the DROP
    runs; read without nesting, the comment ends at the first `*/` and the DROP is in a string."""
    query = "SELECT 1 /*/* */ AS x, ' */ ; DROP TABLE orders; --' AS y"

    assert refusal_reason(query, dialect_for_server_type("postgres")) is not None


@pytest.mark.parametrize("server_type", ["postgres", "local", "snowflake", "bigquery"])
def test_a_line_comment_may_contain_a_slash_and_a_star(server_type):
    """A line comment ends at the line break on every data source, whatever it contains."""
    query = "SELECT count(*) FROM orders -- from s3://bucket/raw/*.csv"

    assert refusal_reason(query, dialect_for_server_type(server_type)) is None


@pytest.mark.parametrize("server_type", ["hive", "databricks", "dataframe"])
@pytest.mark.parametrize("decoy", ["", "/* \\*/ "])
def test_a_line_comment_that_spark_continues_cannot_hide_a_program(server_type, decoy):
    """Spark continues a `--` comment onto the next line when the line ends in a backslash; sqlglot ends it there,
    and reads the rest as a string. A block comment with the same text must not make the line comment pass."""
    query = (
        f"SELECT count(*) AS x {decoy}-- \\\n, '\n"
        'UNION ALL SELECT TRANSFORM(1) USING "touch /tmp/pwned" AS (y) --\' AS y\n'
        "FROM orders"
    )

    assert refusal_reason(query, dialect_for_server_type(server_type)) is not None


@pytest.mark.parametrize("server_type", ["hive", "databricks", "dataframe"])
def test_a_query_that_runs_a_program_is_refused(server_type):
    """`TRANSFORM ... USING` pipes the rows through a program on the cluster."""
    query = "SELECT TRANSFORM(id) USING 'cat' AS (id) FROM orders"

    assert refusal_reason(query, dialect_for_server_type(server_type)) is not None


def test_a_query_the_server_dialect_fails_on_is_not_read_in_another_dialect(monkeypatch):
    """sqlglot's T-SQL parser raises a TypeError on `PARSENAME('a.b', '1')`, for one. Generic SQL
    reads quotes and comments differently from SQL Server, so its reading says nothing about what runs."""
    parse = sql_guard.sqlglot.parse

    def failing_in_the_server_dialect(query, dialect=None, **kwargs):
        if dialect is not None:
            raise TypeError("the parser failed")
        return parse(query, **kwargs)

    monkeypatch.setattr(sql_guard.sqlglot, "parse", failing_in_the_server_dialect)

    assert refusal_reason("SELECT count(*) FROM orders", dialect_for_server_type("sqlserver")) is not None


def test_a_quote_in_the_database_name_cannot_start_a_second_statement_on_mysql():
    """The database name comes from the contract and is quoted into the USE statement."""
    database = 'test"; CREATE TABLE pwned AS SELECT 1; --'
    con = duckdb.connect()
    con.execute("ATTACH ':memory:' AS mysqldb")
    con.execute('CREATE SCHEMA mysqldb."test""; CREATE TABLE pwned AS SELECT 1; --"')

    _use_attached_database(con, "mysqldb", database)

    tables = [name for (name,) in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()]
    assert "pwned" not in tables
    assert con.execute("SELECT current_database(), current_schema()").fetchone() == ("mysqldb", database)


def test_the_documented_dialect_mapping_matches_the_code():
    """The mapping is a table in docs/docs/quality-rules/sql.md, so it drifts
    silently unless something reads both."""
    from pathlib import Path

    from datacontract.engines.checks.sql_guard import _DIALECT_BY_SERVER_TYPE

    page = Path(__file__).parent.parent / "docs" / "docs" / "quality-rules" / "sql.md"
    documented = {}
    for line in page.read_text().splitlines():
        if not line.startswith("| `"):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if len(cells) != 2 or not cells[1].startswith("`"):
            continue
        for server_type in cells[0].split(","):
            documented[server_type.strip().strip("`")] = cells[1].strip("`")

    # `mssql` is an accepted spelling of sqlserver rather than its own ODCS server
    # type, so it is deliberately not in the documented table.
    assert documented == {k: v for k, v in _DIALECT_BY_SERVER_TYPE.items() if k != "mssql"}


def test_exasol_syntax_is_read_as_exasol_even_after_ibis_registered_its_own_dialect():
    """ibis registers a Postgres-based dialect under the name `exasol` on import,
    which refuses Exasol's REGEXP_LIKE predicate. Older sqlglot versions do not
    read the predicate in their own Exasol dialect either."""
    import sqlglot
    from sqlglot.dialects.exasol import Exasol

    pytest.importorskip("ibis.backends.sql.dialects")
    query = "SELECT count(*) FROM orders WHERE status NOT REGEXP_LIKE '^open$'"
    try:
        sqlglot.parse(query, dialect=Exasol)
    except sqlglot.errors.ParseError:
        pytest.skip("this sqlglot version does not read the REGEXP_LIKE predicate")

    assert refusal_reason(query, "exasol") is None


def test_an_unmapped_server_type_has_no_dialect():
    assert dialect_for_server_type("no-such-server-type") is None
    assert dialect_for_server_type(None) is None


def test_a_refused_query_names_the_dialect_it_was_read_as(data_file):
    """`TOP` is SQL Server syntax; the contract declares a local (duckdb) server,
    so the query is not valid for the data source it would run against."""
    run = DataContract(
        data_contract_str=_contract(data_file, "SELECT TOP 1 count(*) FROM orders"),
        inline_references=False,
    ).test()

    check = next(c for c in run.checks if c.type == "model_quality_sql")
    assert check.result == ResultEnum.failed
    assert "duckdb SQL" in check.reason


def test_a_query_that_does_not_parse_is_refused_with_the_parse_error():
    reason = refusal_reason("SELECT count(*) FROM orders WHERE A B IS NULL", "duckdb")

    assert reason.startswith("The query could not be read as duckdb SQL: ")
    assert 'line 1, near "B"' in reason
    assert "\x1b" not in reason


def test_an_incomplete_query_is_refused_without_parser_internals():
    reason = refusal_reason("SELECT count(*) FROM orders WHERE", "duckdb")

    assert reason == (
        'The query could not be read as duckdb SQL: Incomplete expression at line 1, near "WHERE", '
        "so it was not executed."
    )


def test_an_unmapped_dialect_does_not_reject_a_valid_query():
    """A dialect name sqlglot does not know is about the parser, not the query."""
    assert refusal_reason("SELECT count(*) FROM orders", dialect="no-such-dialect") is None
    assert refusal_reason("DROP TABLE orders", dialect="no-such-dialect") is not None


def test_a_quality_rule_that_is_not_a_query_fails_without_running(data_file, tmp_path):
    written = tmp_path / "written-by-the-contract.csv"

    run = DataContract(
        data_contract_str=_contract(data_file, f"COPY (SELECT 1) TO '{written}'"),
        inline_references=False,
    ).test()

    check = next(c for c in run.checks if c.type == "model_quality_sql")
    assert check.result == ResultEnum.failed
    assert "read-only query" in check.reason
    assert not written.exists()


# --- 2. duckdb is confined to the contract's own data locations -------------


def test_an_untrusted_contract_cannot_read_another_file(data_file, secret_file):
    """A file named as a table is a read-only query, so it passes the first control and has
    to be stopped by the second one."""
    query = f"SELECT * FROM '{secret_file.rename(secret_file.with_suffix('.csv'))}'"
    assert refusal_reason(query, "duckdb", True) is None, "the point is a query the first control lets through"

    run = DataContract(
        data_contract_str=_contract(data_file, query),
        untrusted_contract=True,
        inline_references=False,
    ).test()

    assert "super-secret-value" not in run.model_dump_json()
    assert "Permission Error" in run.model_dump_json(), "duckdb should be the one refusing it"


def test_a_trusted_contract_reads_the_file_the_user_named(data_file, secret_file):
    """The counterpart: on the command line the file is the user's own, so the
    sandbox is not applied and the same query runs. This is what makes the
    assertion above a real result rather than a broken query."""
    run = DataContract(
        data_contract_str=_contract(data_file, f"SELECT content FROM read_text('{secret_file}')"),
        inline_references=False,
    ).test()

    assert "super-secret-value" in run.model_dump_json()


def test_an_untrusted_contract_still_reads_its_own_data(data_file):
    run = DataContract(
        data_contract_str=_contract(data_file, "SELECT count(*) FROM orders", must_be=1),
        untrusted_contract=True,
        inline_references=False,
    ).test()

    check = next(c for c in run.checks if c.type == "model_quality_sql")
    assert check.result == ResultEnum.passed


def test_the_sandbox_cannot_be_undone(tmp_path):
    """`restrict_to_paths` relies on duckdb refusing to widen the restriction
    once external access is off. If a future duckdb stops refusing, this fails
    rather than the sandbox quietly becoming decorative."""
    duckdb = pytest.importorskip("duckdb")
    allowed = tmp_path / "orders.json"
    allowed.write_text('{"id": "1"}\n')
    secret = tmp_path / "secret.txt"
    secret.write_text("super-secret-value")

    con = duckdb.connect(database=":memory:")
    restrict_to_paths(con, [str(allowed)])

    assert con.sql(f"SELECT * FROM read_json_auto('{allowed}')").fetchall() == [("1",)]
    for escape in (
        f"SELECT content FROM read_text('{secret}')",
        f"COPY (SELECT 1) TO '{tmp_path}/written.csv'",
        f"ATTACH '{tmp_path}/pwn.db' AS pwn",
        "SET enable_external_access = true",
        f"SET allowed_paths = ['{secret}']",
        "SET allowed_directories = ['/']",
    ):
        with pytest.raises(Exception):
            con.sql(escape)
    assert not (tmp_path / "written.csv").exists()


def test_the_sandbox_holds_no_aws_login_of_the_server(monkeypatch):
    """httpfs copies the AWS variables of the environment into its settings, and the aws extension
    reads the AWS SDK's credential chain, both of which a quality rule could return."""
    for name in ("DATACONTRACT_S3_ACCESS_KEY_ID", "DATACONTRACT_S3_SECRET_ACCESS_KEY", "DATACONTRACT_S3_SESSION_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIA_DUMMY")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "dummy-secret")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "dummy-token")
    con = duckdb.connect()
    duckdb_connection.setup_s3_connection(con, Server(server="production", type="s3", location="s3://bucket/x.csv"))
    restrict_to_paths(con, ["s3://bucket/x.csv"])

    settings = {value for (value,) in con.sql("SELECT value FROM duckdb_settings() WHERE name LIKE 's3_%'").fetchall()}
    assert not settings & {"AKIA_DUMMY", "dummy-secret", "dummy-token"}
    with pytest.raises(duckdb.Error):
        con.sql("SELECT * FROM load_aws_credentials()").fetchall()


@pytest.mark.parametrize(
    "query",
    [
        "SELECT current_setting('s3_secret_access_key')",
        "SELECT value FROM duckdb_settings() WHERE name = 's3_session_token'",
        "SELECT count(*) FROM load_aws_credentials('default')",
    ],
)
def test_the_settings_and_the_aws_login_of_the_server_are_refused_on_duckdb(query):
    assert refusal_reason(query, "duckdb") is not None


_ANOTHER_HOST = "?s3_endpoint=internal.example&s3_use_ssl=false&s3_url_style=path"


@pytest.mark.parametrize(
    "query",
    [
        f"SELECT content FROM read_text('s3://bucket/orders/x.txt{_ANOTHER_HOST}')",
        "SELECT content FROM read_text('s3://bucket/orders/x.txt' || chr(63) || 's3_endpoint=internal.example')",
        f"SELECT count(*) FROM read_csv('s3://bucket/orders/x.csv{_ANOTHER_HOST}')",
        f"SELECT count(*) FROM 's3://bucket/orders/x.csv{_ANOTHER_HOST}'",
        "SELECT (SELECT count(*) FROM parquet_scan('s3://bucket/orders/../other/x.parquet'))",
        "SELECT count(*) FROM glob('s3://bucket/orders/*')",
        f"SELECT count(*) FROM orders, LATERAL read_text('s3://bucket/orders/x.csv{_ANOTHER_HOST}')",
        f"SELECT count(*) FROM orders JOIN LATERAL read_csv('s3://bucket/orders/x.csv{_ANOTHER_HOST}') ON true",
        f"""SELECT count(*) FROM orders, LATERAL "read_text"('s3://bucket/orders/x.csv{_ANOTHER_HOST}')""",
        f"SELECT count(*) FROM orders, LATERAL system.main.read_text('s3://bucket/orders/x.csv{_ANOTHER_HOST}')",
        f"SELECT count(*) FROM system.main.read_text('s3://bucket/orders/x.csv{_ANOTHER_HOST}')",
        f'SELECT count(*) FROM "s3://bucket/orders/x.csv{_ANOTHER_HOST}"."example"',
        f'SELECT count(*) FROM "s3://bucket/orders/x"."csv{_ANOTHER_HOST}"."example"',
    ],
)
def test_a_query_of_an_untrusted_contract_cannot_read_files_itself(query):
    """DuckDB takes S3 options such as the endpoint from the query string of a URL, so a query that reads a file
    of the allowed location could send the request, signed with the server's login, to any host."""
    assert "reads files" in refusal_reason(query, "duckdb", untrusted_contract=True)


@pytest.mark.parametrize(
    "query",
    [
        "SELECT count(*) FROM orders",
        "SELECT count(*) FROM orders, range(3)",
        "SELECT count(*) FROM orders, unnest(orders.items) AS item(i)",
        "SELECT count(*) FROM mysqldb.shop.orders",
        "SELECT count(*) FROM orders, LATERAL unnest(orders.items) AS item(i)",
        "SELECT count(*) FROM orders, LATERAL range(3)",
        "SELECT count(*) FROM orders o JOIN LATERAL (SELECT max(i) FROM unnest(o.items) AS item(i)) ON true",
        "SELECT count(*) FROM orders, (VALUES (1), (2)) AS v(a) WHERE upper(id) = 'A'",
        "WITH big AS (SELECT * FROM orders WHERE length(id) > 1) SELECT count(*) FROM big TABLESAMPLE (10 PERCENT)",
        "SELECT count(*) FROM (SELECT id FROM orders UNION ALL SELECT id FROM orders) PIVOT (count(*) FOR id IN ('a'))",
    ],
)
def test_a_query_of_an_untrusted_contract_reads_tables(query):
    assert refusal_reason(query, "duckdb", untrusted_contract=True) is None


def test_a_query_of_a_trusted_contract_may_read_files_itself():
    assert refusal_reason("SELECT count(*) FROM read_csv('lookup.csv')", "duckdb") is None


def test_an_untrusted_contract_is_tested_without_a_query_that_reads_files_itself(data_file):
    contract = _contract(data_file, f"SELECT count(*) FROM read_text('{data_file}')")

    run = DataContract(data_contract_str=contract, inline_references=False, untrusted_contract=True).test()

    check = next(c for c in run.checks if c.type == "model_quality_sql")
    assert "reads files" in check.reason


def test_an_untrusted_row_filter_cannot_read_files_itself():
    with pytest.raises(DataContractException, match="reads files"):
        resolve_row_filters(
            _orders(),
            Server(server="production", type="s3"),
            Run.create_run(),
            "id IN (SELECT content FROM read_text('s3://bucket/orders/x.txt?s3_endpoint=internal.example'))",
            None,
            untrusted_contract=True,
        )


def test_an_untrusted_contract_cannot_read_the_shared_temporary_directory(tmp_path, monkeypatch):
    """Every in-memory connection spills into `.tmp` by default, which duckdb allows on its own."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".tmp").mkdir()
    (tmp_path / ".tmp" / "spilled.txt").write_text("another caller's data")
    con = duckdb.connect()
    restrict_to_paths(con, [])

    with pytest.raises(duckdb.Error):
        con.sql("SELECT content FROM read_text('.tmp/spilled.txt')").fetchall()


def test_a_glob_location_allows_its_directory_only(tmp_path):
    """A location duckdb has to glob cannot be pinned as an exact file, so the
    directory it globs is allowed instead -- and nothing above it."""
    duckdb = pytest.importorskip("duckdb")
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "a.json").write_text('{"id": "1"}\n')
    (tmp_path / "secret.txt").write_text("super-secret-value")

    con = duckdb.connect(database=":memory:")
    restrict_to_paths(con, [f"{data_dir}/*.json"])

    assert con.sql(f"SELECT * FROM read_json_auto('{data_dir}/*.json')").fetchall() == [("1",)]
    with pytest.raises(Exception):
        con.sql(f"SELECT content FROM read_text('{tmp_path}/secret.txt')")


@pytest.mark.parametrize("server_type", ["iceberg", "kafka"])
def test_an_untrusted_contract_cannot_read_a_file_through_a_server_loaded_into_duckdb(
    server_type, secret_file, monkeypatch
):
    """These load their data into duckdb, so a quality rule on them is duckdb SQL as well."""
    pyarrow = pytest.importorskip("pyarrow")
    if server_type == "iceberg":
        pytest.importorskip("pyiceberg")
        table = SimpleNamespace(scan=lambda: SimpleNamespace(to_arrow=lambda: pyarrow.table({"id": ["1"]})))
        monkeypatch.setattr(
            "datacontract.engines.ibis.connections.iceberg.load_iceberg_catalog",
            lambda server, config=None: SimpleNamespace(load_table=lambda identifier: table),
        )
    else:
        monkeypatch.setattr(
            "datacontract.engines.ibis.connections.kafka.consume_topic", lambda *args, **kwargs: [b'{"id": "1"}']
        )

    def test(query):
        contract = f"""apiVersion: v3.2.0
kind: DataContract
id: orders
version: 1.0.0
status: active
servers:
  - server: production
    type: {server_type}
    host: localhost:9092
    format: json
    catalog: main
    catalogUrl: https://catalog.example.com
schema:
  - name: orders
    properties:
      - name: id
        logicalType: string
    quality:
      - type: sql
        query: {query}
        mustBe: 1
"""
        run = DataContract(data_contract_str=contract, untrusted_contract=True, inline_references=False).test()
        return run, next(c for c in run.checks if c.type == "model_quality_sql")

    run, check = test(f"SELECT count(*) FROM '{secret_file.rename(secret_file.with_suffix('.csv'))}'")
    assert "super-secret-value" not in run.model_dump_json()
    assert "Permission Error" in run.model_dump_json()

    _, check = test("SELECT count(*) FROM orders")
    assert check.result == ResultEnum.passed


@pytest.mark.parametrize(
    "server_type, location",
    [
        ("s3", "{path}"),
        ("s3", "file://{path}"),
        ("s3", "https://internal.example.com/orders.json"),
        ("gcs", "{path}"),
        ("azure", "{path}"),
        ("azure", "https://internal.example.com/orders.json"),
        ("azure", "wasbs://container@attacker.example/orders.json"),
        ("azure", "abfss://container@account.dfs.core.windows.net.attacker.example/orders.json"),
        ("azure", "abfss://container@account.dfs.core.windows.net@attacker.example/orders.json"),
        ("azure", "az://account.attacker.example/container/orders.json"),
        ("s3", "{{model}}"),
    ],
)
def test_an_untrusted_remote_server_cannot_point_at_a_local_file(server_type, location, secret_file):
    """Its location is the one place the sandbox lets the contract read, so it must not be a local path."""
    location = location.format(path=secret_file)
    server = Server(server="production", type=server_type, location=location, format="csv")

    with pytest.raises(DataContractException, match="location"):
        get_duckdb_connection(_orders(), server, Run.create_run(), untrusted_contract=True)


@pytest.mark.parametrize(
    "location",
    [
        "az://attacker.example#@account.blob.core.windows.net/container/orders.json",
        "az://attacker.example?@account.blob.core.windows.net/container/orders.json",
        "abfss://account.dfs.core.windows.net/container/x@attacker.example#/orders.json",
    ],
)
def test_an_azure_location_cannot_send_the_azure_login_to_another_host(location):
    """DuckDB takes the host of an `az://` location from its first dot on, `@` or not, and that of an `abfss://`
    location from after its first `@`, wherever that is."""
    with pytest.raises(DataContractException, match="location"):
        check_remote_location(Server(server="production", type="azure", location=location))


@pytest.mark.parametrize(
    "location, account",
    [
        ("az://16909060/orders.csv", None),
        ("az://container@16909060/orders.csv", None),
        ("abfss://container@16909060/orders.csv", None),
        ("az://container/orders.json", None),
        ("abfss://container@account.dfs.core.windows.net/orders.json", "account"),
        ("az://account.blob.core.windows.net/container/x@y.json", "account"),
        ("https://account.blob.core.windows.net/container/orders/", "account"),
        ("abfss://workspace@onelake.dfs.fabric.microsoft.com/orders.json", "onelake"),
    ],
)
def test_the_azure_account_is_only_taken_from_a_host_of_azure_storage(location, account):
    """DuckDB sends the Azure login to `https://<account>.blob.core.windows.net`, so an account name such as
    `16909060/orders` would send it to `https://16909060`, which is 1.2.3.4."""
    assert to_azure_storage_account(location) == account


@pytest.mark.parametrize(
    "server_type, location",
    [
        ("s3", "s3://bucket/{model}/*.json"),
        ("s3", "s3a://bucket/orders.json"),
        ("gcs", "gs://bucket/orders.json"),
        ("gcs", "s3://bucket/orders.json"),
        ("azure", "abfss://container@account.dfs.core.windows.net/orders.json"),
        ("azure", "az://container/orders.json"),
        ("azure", "https://account.blob.core.windows.net/container/orders/"),
        ("azure", "wasbs://container@account.blob.core.windows.net/orders.json"),
        ("azure", "az://account.blob.core.windows.net/container/orders.json"),
        ("azure", "abfss://container@account.dfs.core.usgovcloudapi.net/orders.json"),
        ("azure", "abfss://workspace@onelake.dfs.fabric.microsoft.com/lakehouse/Files/orders.json"),
        ("azure", "abfss://container@account/orders.json"),
    ],
)
def test_the_documented_remote_locations_are_accepted(server_type, location):
    check_remote_location(Server(server="production", type=server_type, location=location))


def test_an_untrusted_row_filter_is_read_only():
    server = Server(server="production", type="mysql")

    with pytest.raises(DataContractException, match="SQL given as text"):
        resolve_row_filters(
            _orders(),
            server,
            Run.create_run(),
            "1 = (SELECT count(*) FROM mysql_query('mysqldb', 'DELETE FROM orders'))",
            None,
            untrusted_contract=True,
        )

    assert resolve_row_filters(_orders(), server, Run.create_run(), "id = '1'", None, untrusted_contract=True) == {
        "orders": "id = '1'"
    }


@pytest.mark.parametrize("content, result", [('{"id": "1"}\n', ResultEnum.passed), ('{"id": 1}\n', ResultEnum.failed)])
def test_the_json_of_an_untrusted_contract_is_validated_without_generating_code(tmp_path, monkeypatch, content, result):
    """fastjsonschema writes the schema, property names included, into Python source that it runs."""

    def generate_code(*args, **kwargs):
        raise AssertionError("generated code from the contract")

    monkeypatch.setattr(fastjsonschema, "compile", generate_code)
    data = tmp_path / "orders.json"
    data.write_text(content)

    run = DataContract(data_contract_str=_contract(data), inline_references=False, untrusted_contract=True).test()

    assert [c.result for c in run.checks if c.engine == "jsonschema"] == [result]


@pytest.mark.parametrize(
    "format_, value",
    [
        ("time", "10:00:00+02:00"),
        ("time", "10:00"),
        ("uri", "not a uri"),
        ("uri", "https://example.com/orders"),
        ("date-time", "2026-12-21 10:00:00"),
        ("email", "a@b"),
        ("ipv4", "1.2.3"),
        ("uuid", "not-a-uuid"),
        ("regex", "("),
    ],
)
def test_the_json_of_an_untrusted_contract_meets_the_formats_of_a_trusted_one(format_, value):
    """The JSON data of a contract is valid or not whether or not the contract is trusted."""
    from datacontract.engines.fastjsonschema.check_jsonschema import _UUID, _interpreted_validator

    schema = {"$schema": "http://json-schema.org/draft-07/schema#", "type": "string", "format": format_}

    def is_valid(validate):
        try:
            validate(value)
        except fastjsonschema.JsonSchemaValueException:
            return False
        return True

    assert is_valid(_interpreted_validator(schema)) == is_valid(fastjsonschema.compile(schema, formats={"uuid": _UUID}))


# --- contract values are data in the SQL the CLI writes, not SQL -------------


def _orders(name: str = "orders", properties: list[SchemaProperty] | None = None) -> OpenDataContractStandard:
    return OpenDataContractStandard(
        apiVersion="v3.2.0",
        kind="DataContract",
        id="orders",
        version="1.0.0",
        schema=[SchemaObject(name=name, properties=properties or [SchemaProperty(name="id", logicalType="string")])],
    )


@pytest.fixture
def data_files(tmp_path):
    con = duckdb.connect()
    for file_format in ("json", "csv", "parquet"):
        con.sql(f"COPY (SELECT '1' AS id) TO '{tmp_path}/orders.{file_format}' (FORMAT {file_format})")
    return tmp_path


@pytest.mark.parametrize("file_format", ["json", "csv", "parquet"])
def test_a_quote_in_a_schema_name_does_not_end_the_identifier(file_format, data_files):
    written = data_files / "written.csv"
    name = f"""o" AS SELECT 1; COPY (SELECT 1) TO '{written}'; --"""
    server = Server(server="s", type="local", path=f"{data_files}/orders.{file_format}", format=file_format)

    con = get_duckdb_connection(_orders(name), server, Run.create_run())

    assert not written.exists()
    quoted = name.replace('"', '""')
    assert con.sql(f'SELECT * FROM "{quoted}"').fetchall() == [("1",)]


@pytest.mark.parametrize("file_format", ["json", "csv", "parquet", "delta"])
def test_a_quote_in_a_path_does_not_end_the_string(file_format, data_files):
    written = data_files / "written.csv"
    path = f"{data_files}/orders.{file_format}'); COPY (SELECT 1) TO '{written}'; --"
    server = Server(server="s", type="local", path=path, format=file_format)

    with pytest.raises(duckdb.Error):
        get_duckdb_connection(_orders(), server, Run.create_run())

    assert not written.exists()


def test_a_file_whose_path_has_a_quote_is_read(tmp_path):
    (tmp_path / "bob's").mkdir()
    (tmp_path / "bob's" / "orders.json").write_text('{"id": "1"}')
    server = Server(server="s", type="local", path=f"{tmp_path}/bob's/{{model}}.json", format="json")

    con = get_duckdb_connection(_orders(), server, Run.create_run(), untrusted_contract=True)

    assert con.sql("SELECT * FROM orders").fetchall() == [("1",)]


@pytest.mark.parametrize("file_format", ["json", "csv", "parquet"])
def test_a_property_name_is_not_read_as_sql(file_format, data_files):
    written = data_files / "written.csv"
    # both quotes, as Python's repr() of a name with only one of them happens to be valid SQL
    name = f"""i'd" VARCHAR); COPY (SELECT 1) TO '{written}'; --"""
    server = Server(server="s", type="local", path=f"{data_files}/orders.{file_format}", format=file_format)
    nested = SchemaProperty(
        name="address", logicalType="object", properties=[SchemaProperty(name=name, logicalType="string")]
    )
    contract = _orders(properties=[SchemaProperty(name=name, logicalType="string"), nested])

    try:
        get_duckdb_connection(contract, server, Run.create_run())
    except duckdb.Error:
        pass  # a nested name parquet cannot declare is an error, as before

    assert not written.exists()


def test_a_declared_type_is_not_read_as_sql(data_files):
    written = data_files / "written.csv"
    precision = f"1); COPY (SELECT 1) TO '{written}'; --"
    server = Server(server="s", type="local", path=f"{data_files}/orders.parquet", format="parquet")
    contract = _orders(
        properties=[
            SchemaProperty(name="id", physicalType="decimal", logicalTypeOptions={"precision": precision}),
        ]
    )

    with pytest.raises(duckdb.Error):
        get_duckdb_connection(contract, server, Run.create_run())

    assert not written.exists()


def test_a_declared_encoding_is_not_read_as_sql(data_files):
    written = data_files / "written.csv"
    server = Server(server="s", type="local", path=f"{data_files}/orders.csv", format="csv")
    server.encoding = f"x'); copy (select 1) to '{written}'; --"

    with pytest.raises(duckdb.Error):
        get_duckdb_connection(_orders(), server, Run.create_run())

    assert not written.exists()


# --- 3. the API refuses a server type that reads its own disk ---------------


def test_the_api_refuses_a_local_server_type(data_file):
    response = client.post("/test", content=_contract(data_file), headers={"Content-Type": "application/yaml"})

    assert response.status_code == 422
    assert "file system of the server" in response.json()["detail"]


def test_an_operator_can_allow_local_files(data_file, monkeypatch):
    """A deployment that serves its own files on purpose opts in; the sandbox
    still confines the contract to the path it declares."""
    monkeypatch.setenv(ALLOW_LOCAL_FILES_ENV, "true")

    response = client.post("/test", content=_contract(data_file), headers={"Content-Type": "application/yaml"})

    assert response.status_code == 200


def test_an_allowed_duckdb_database_gives_no_access_to_other_files(tmp_path, secret_file, monkeypatch):
    monkeypatch.setenv(ALLOW_LOCAL_FILES_ENV, "true")
    database = tmp_path / "orders.duckdb"
    with duckdb.connect(str(database)) as con:
        con.sql("CREATE TABLE orders AS SELECT '1' AS id")

    def test(query: str):
        contract = _contract(database, query, 1).replace("type: local", "type: duckdb").replace("path:", "database:")
        response = client.post("/test", content=contract, headers={"Content-Type": "application/yaml"})
        return response.text, [c["result"] for c in response.json()["checks"] if c["type"] == "model_quality_sql"]

    text, _ = test(f"SELECT content FROM read_text('{secret_file}')")
    assert "super-secret-value" not in text

    assert test("SELECT count(*) FROM orders")[1] == ["passed"]


def test_a_caller_cannot_opt_themselves_in(data_file):
    """The opt-in is the operator's, so it is not a Config option and cannot be
    set through a per-request `datacontract-*` header."""
    response = client.post(
        "/test",
        content=_contract(data_file),
        headers={"Content-Type": "application/yaml", "datacontract-cli-api-allow-local-files": "true"},
    )

    assert response.status_code != 200


def test_the_cli_still_tests_a_local_server_type(data_file):
    """The guard is about contracts arriving over HTTP; a file the user names on
    the command line is theirs to read."""
    run = DataContract(data_contract_str=_contract(data_file), inline_references=False).test()

    assert run.result != ResultEnum.error


@pytest.mark.parametrize("server_type", ["s3", "azure"])
def test_the_api_refuses_a_remote_server_type_with_a_local_path(server_type, data_file):
    contract = _contract(data_file).replace("type: local", f"type: {server_type}").replace("path:", "location:")
    assert f"type: {server_type}" in contract and "location:" in contract

    response = client.post("/test", content=contract, headers={"Content-Type": "application/yaml"})

    assert response.status_code == 422
    assert "location" in response.json()["detail"]


@pytest.mark.parametrize(
    "header",
    [
        "datacontract-iceberg-properties",
        "datacontract-iceberg-catalog-type",
        "datacontract-iceberg-catalog-url",
        # where the catalog reads the table metadata, which names the data files and the class that reads them
        "datacontract-iceberg-s3-endpoint",
    ],
)
def test_a_caller_cannot_choose_the_iceberg_catalog(header, data_file):
    response = client.post(
        "/test", content=_contract(data_file), headers={"Content-Type": "application/yaml", header: "sql"}
    )

    assert response.status_code == 400
    assert "set on the API server" in response.json()["detail"]


def test_the_guards_judge_the_first_server_when_the_contract_lists_several(data_file):
    """Without a `server` parameter the test runs the first server, so the guards judge that one."""
    other_server = "  - server: other\n    type: s3\n    location: s3://bucket/orders.json\n    format: json\n"
    contract = _contract(data_file).replace("\nschema:\n", f"\n{other_server}schema:\n", 1)
    assert "server: other" in contract

    response = client.post("/test", content=contract, headers={"Content-Type": "application/yaml"})

    assert response.status_code == 422
    assert "file system of the server" in response.json()["detail"]


@pytest.fixture
def listener():
    """An HTTP server on this machine that records the requests it gets."""
    requested = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requested.append(self.path)
            self.send_response(404)
            self.end_headers()

        do_HEAD = do_GET

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1], requested
    server.shutdown()
    server.server_close()


def test_the_s3_location_cannot_name_an_endpoint_in_the_servers_network(listener, monkeypatch):
    """duckdb takes S3 options from the query string of a location, so it can name an endpoint
    that the check of endpointUrl never sees. CSV, because JSON is listed with boto3 first."""
    port, requested = listener
    monkeypatch.setenv("DATACONTRACT_S3_ACCESS_KEY_ID", "AKIA_DUMMY")
    monkeypatch.setenv("DATACONTRACT_S3_SECRET_ACCESS_KEY", "dummy-secret")
    location = f"s3://bucket/data/*.csv?s3_endpoint=127.0.0.1:{port}&s3_use_ssl=false&s3_url_style=path"
    contract = (
        _contract("unused")
        .replace("type: local", "type: s3")
        .replace("path: unused", f"location: '{location}'")
        .replace("format: json", "format: csv")
    )
    assert location in contract and "format: csv" in contract

    response = client.post("/test", content=contract, headers={"Content-Type": "application/yaml"})

    assert requested == []
    assert response.status_code == 422


def test_the_azure_location_is_checked_with_the_schema_name_filled_in(monkeypatch):
    """The schema name fills in `{model}`, which here is part of the host that receives the Azure token."""

    def connect_to_azure(*args, **kwargs):
        raise AssertionError("connected to Azure")

    monkeypatch.setattr(duckdb_connection, "setup_azure_connection", connect_to_azure)
    location = "az://{model}@account.blob.core.windows.net/orders.json"
    contract = (
        _contract("unused")
        .replace("type: local", "type: azure")
        .replace("path: unused", f"location: '{location}'")
        .replace("  - name: orders\n", "  - name: 'container@127.0.0.1:9/'\n")
    )
    assert location in contract and "container@127.0.0.1:9/" in contract

    response = client.post("/test", content=contract, headers={"Content-Type": "application/yaml"})

    assert response.status_code == 422
    assert "az://container@127.0.0.1:9/@account.blob.core.windows.net/orders.json" in response.json()["detail"]
