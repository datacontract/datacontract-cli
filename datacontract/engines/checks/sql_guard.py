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

# `Subquery` covers a parenthesized select, `SetOperation` a UNION/INTERSECT/EXCEPT.
# A `WITH ... SELECT` parses as a Select carrying the CTEs.
_READ_ONLY = (exp.Select, exp.SetOperation, exp.Subquery)

# What still writes when nested in one of those: a data-modifying CTE, and `SELECT ... INTO`.
_WRITES = (exp.Insert, exp.Update, exp.Delete, exp.Merge, exp.Into)

# DuckDB functions that run SQL given as text, which this guard cannot read. The mysql
# ones send it to the attached server as is, with what MySQL's own SQL can do.
_RUNS_SQL_TEXT = frozenset({"query", "json_execute_serialized_sql", "mysql_query", "mysql_execute"})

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


def refusal_reason(query: str, dialect: Optional[str] = None) -> Optional[str]:
    """Why `query` is refused, or None when it is a single read-only statement.

    Fails closed: a query that does not parse is refused rather than passed
    through, and so is one that holds a second statement -- a trailing
    `; DROP TABLE orders` must never reach the data source.
    """
    try:
        statements = sqlglot.parse(query, dialect=sqlglot_dialect_by_name(dialect))
    except sqlglot.errors.SqlglotError as e:
        return _unreadable(e, dialect)
    except Exception:
        # An unknown dialect name is about the parser, not the query, so try the
        # default dialect rather than refuse a query for how it was labelled.
        try:
            statements = sqlglot.parse(query)
        except sqlglot.errors.SqlglotError as e:
            return _unreadable(e, None)
        except Exception:
            statements = []

    # A trailing semicolon parses as an extra empty statement.
    statements = [statement for statement in statements if statement is not None]
    if len(statements) != 1 or not isinstance(statements[0], _READ_ONLY) or statements[0].find(*_WRITES):
        return "A quality rule query must be a single read-only query, so it was not executed."
    if dialect == "duckdb":
        for function in statements[0].find_all(exp.Anonymous):
            if function.name.lower() in _RUNS_SQL_TEXT:
                return f"The query runs SQL given as text with {function.name}, so it was not executed."
    return None


def _unreadable(error: sqlglot.errors.SqlglotError, dialect: Optional[str]) -> str:
    # `str(error)` of a ParseError carries terminal escape codes around the offending token.
    if isinstance(error, sqlglot.errors.ParseError) and error.errors:
        first = error.errors[0]
        description = first["description"]
        # e.g. "Required keyword: 'this' missing for <class 'sqlglot.expressions.Where'>"
        if description.startswith("Required keyword"):
            description = "Incomplete expression"
        detail = f'{description} at line {first["line"]}, near "{first["highlight"]}"'
    else:
        detail = str(error)
    return f"The query could not be read{f' as {dialect} SQL' if dialect else ''}: {detail}, so it was not executed."
