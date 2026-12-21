"""Keep a contract's custom SQL to reading.

A `quality.type: sql` rule computes a number from the data, so a read-only query
is all it ever needs. Anything else -- DDL, DML, `COPY` (a file write on duckdb
and `COPY ... TO PROGRAM` on postgres), `ATTACH`, `INSTALL`/`LOAD`, `SET`,
`PRAGMA`, `CALL` -- is refused, for every data source: a data contract is not
always written by the person whose credentials run it.
"""

from typing import Optional

import sqlglot
from sqlglot import exp
from sqlglot.dialects.dialect import Dialect

# `Subquery` covers a parenthesized select, `SetOperation` a UNION/INTERSECT/EXCEPT.
# A `WITH ... SELECT` parses as a Select carrying the CTEs.
_READ_ONLY = (exp.Select, exp.SetOperation, exp.Subquery)

# What still writes when nested in one of those: a data-modifying CTE, and `SELECT ... INTO`.
_WRITES = (exp.Insert, exp.Update, exp.Delete, exp.Merge, exp.Into)

# Hive's and Spark's `TRANSFORM ... USING '<command>'` pipes the rows through a program on the engine.
_RUNS_A_PROGRAM = (exp.QueryTransform,)

# DuckDB functions that run SQL given as text, which this guard cannot read. The mysql
# ones send it to the attached server as is, with what MySQL's own SQL can do.
_RUNS_SQL_TEXT = frozenset({"query", "json_execute_serialized_sql", "mysql_query", "mysql_execute"})

# DuckDB functions that return the settings of the server, which can hold its AWS login, or load that login.
_READS_THE_SERVERS_LOGIN = frozenset({"current_setting", "duckdb_settings", "load_aws_credentials"})

# What a DuckDB query may read its rows from without reading a file: a table by its name, a query, and the functions
# that make rows of their arguments. Any other function there can be one that reads a file.
_READS_NO_FILE = (
    exp.Identifier,
    exp.Table,
    exp.Lateral,
    exp.Query,
    exp.Subquery,
    exp.Values,
    exp.GenerateSeries,
    exp.Unnest,
)

# The SQL dialect a quality rule is written in, per ODCS server type. Without it a
# dialect-specific query is parsed as generic SQL and refused for syntax its own
# data source accepts -- BigQuery's backticks, Snowflake's SAMPLE, SQL Server's TOP.
#
# It is the dialect the query is run in, which is not always the server's own:
# the guard must read the query exactly as the engine running it will.
_DIALECT_BY_SERVER_TYPE = {
    # read through duckdb
    "local": "duckdb",
    "s3": "duckdb",
    "gcs": "duckdb",
    "azure": "duckdb",
    "kafka": "duckdb",
    "api": "duckdb",
    "iceberg": "duckdb",
    "duckdb": "duckdb",
    "mysql": "duckdb",
    # spark session backends
    "dataframe": "spark",
    # named by a different spelling in sqlglot
    "sqlserver": "tsql",
    "mssql": "tsql",
    "impala": "hive",
    # same name in sqlglot
    "athena": "athena",
    "bigquery": "bigquery",
    "clickhouse": "clickhouse",
    "databricks": "databricks",
    "dremio": "dremio",
    "exasol": "exasol",
    "hive": "hive",
    "oracle": "oracle",
    "postgres": "postgres",
    "redshift": "redshift",
    "snowflake": "snowflake",
    "trino": "trino",
}


def dialect_for_server_type(server_type: Optional[str]) -> Optional[str]:
    """The SQL dialect a quality rule on this server type is written in.

    ODCS has no per-rule dialect field, so the server the rule runs against is
    what determines it.
    """
    if server_type is None:
        return None
    return _DIALECT_BY_SERVER_TYPE.get(server_type.lower())


def sqlglot_dialect_by_name(dialect: Optional[str]):
    """The sqlglot dialect to read and write `dialect` SQL with."""
    if dialect == "exasol":
        # ibis registers its own Postgres-based `exasol` dialect over sqlglot's, so by
        # name the dialect would depend on whether ibis has been imported yet.
        from sqlglot.dialects.exasol import Exasol

        return Exasol
    if dialect == "athena":
        # Athena runs queries on Trino. sqlglot's Athena tokenizer also reads Hive's backslash escapes,
        # so it misreads a Trino string such as 'a\'.
        return "trino"
    return dialect


def refusal_reason(query: str, dialect: Optional[str] = None, untrusted_contract: bool = False) -> Optional[str]:
    """Why `query` is refused, or None when it is a single read-only statement. A query of an untrusted contract
    may also only read tables on DuckDB, not files.

    Fails closed: a query that does not parse is refused rather than passed
    through, and so is one that holds a second statement -- a trailing
    `; DROP TABLE orders` must never reach the data source.
    """
    read = sqlglot_dialect_by_name(dialect)
    if isinstance(read, str) and not Dialect.get(read):
        # An unknown dialect name is about the parser, not the query, so read it as generic SQL
        # rather than refuse a query for how it was labelled.
        read, dialect = None, None
    try:
        statements = sqlglot.parse(query, dialect=read)
    except Exception as e:
        return _unreadable(e, dialect)

    # A trailing semicolon parses as an extra empty statement.
    statements = [statement for statement in statements if statement is not None]
    if len(statements) != 1 or not isinstance(statements[0], _READ_ONLY) or statements[0].find(*_WRITES):
        return "A quality rule query must be a single read-only query, so it was not executed."
    if statements[0].find(*_RUNS_A_PROGRAM):
        return "The query runs a program with TRANSFORM, so it was not executed."
    comments = [comment for token in Dialect.get_or_raise(read).tokenize(query) for comment in token.comments]
    # Some engines end a block comment at the first `*/`, others nest them, so a `/*` inside a block comment can hide
    # a statement from this guard. A line comment ends at the line break, apart from the case below. The tokens hold
    # the text of both kinds, as it stands between the delimiters.
    if any("/*" in comment and f"/*{comment}*/" in query for comment in comments):
        return (
            "The query has a block comment that contains `/*`, which data sources end in different places, "
            "so it was not executed."
        )
    # Spark continues a `--` comment onto the next line when the line ends in a backslash. Comments of both kinds
    # count, as a block comment of the same text elsewhere in the query would make a line comment look like one.
    if dialect in ("databricks", "hive", "spark") and any(comment.endswith("\\") for comment in comments):
        return (
            "The query has a comment that ends in a backslash, which Spark continues on the next line, "
            "so it was not executed."
        )
    if dialect == "duckdb":
        for function in statements[0].find_all(exp.Anonymous):
            if function.name.lower() in _RUNS_SQL_TEXT:
                return f"The query runs SQL given as text with {function.name}, so it was not executed."
            if function.name.lower() in _READS_THE_SERVERS_LOGIN:
                return (
                    f"The query reads the settings or the login of the server with {function.name}, "
                    "so it was not executed."
                )
        if untrusted_contract:
            # DuckDB takes S3 options such as the endpoint from the query string of a URL, also of one a query builds,
            # so reading a file of the allowed location could send the request, signed with the server's login, to
            # any host. DuckDB also reads a file that is named as a table, joining the parts of a qualified name.
            for row_source in statements[0].find_all(exp.Table, exp.Lateral, exp.From, exp.Join):
                names_a_url = isinstance(row_source, exp.Table) and any("://" in part.name for part in row_source.parts)
                if isinstance(row_source.this, _READS_NO_FILE) and not names_a_url:
                    continue
                return "The query reads files itself instead of the tables of the contract, so it was not executed."
    return None


def _unreadable(error: Exception, dialect: Optional[str]) -> str:
    # `str(error)` of a ParseError carries terminal escape codes around the offending token.
    if not isinstance(error, sqlglot.errors.SqlglotError):
        detail = "the parser failed on it"
    elif isinstance(error, sqlglot.errors.ParseError) and error.errors:
        first = error.errors[0]
        description = first["description"]
        # e.g. "Required keyword: 'this' missing for <class 'sqlglot.expressions.Where'>"
        if description.startswith("Required keyword"):
            description = "Incomplete expression"
        detail = f'{description} at line {first["line"]}, near "{first["highlight"]}"'
    else:
        detail = str(error)
    return f"The query could not be read{f' as {dialect} SQL' if dialect else ''}: {detail}, so it was not executed."
