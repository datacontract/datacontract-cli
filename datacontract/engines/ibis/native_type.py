"""Read the real, declared native column types from a platform's catalog.

The ibis dtype reported by ``table.schema()`` has already collapsed native types
into ibis's own type system (SQL Server ``uniqueidentifier`` becomes ibis
``UUID``, ``nvarchar(255)`` becomes ``String``), so it cannot answer "does the
column exactly match the declared ``physicalType``". This module queries the
platform's own catalog to recover the true declared type, including length and
precision.

``_CATALOG_STRATEGY`` (below) is the single source of truth for which server
types are supported and which catalog-reading strategy each uses. Two catalog
shapes exist:

- engines that expose the type as separate parts (``data_type`` plus length /
  precision / scale), reconstructed by ``reconstruct_native_type``; and
- engines whose ``data_type`` is already a complete type string (Athena,
  BigQuery), used verbatim.

Everything here is best-effort: any failure (unsupported backend, missing
catalog, permission error) returns ``None`` so the caller skips the physical
type check with a warning rather than failing the run.
"""

from __future__ import annotations

import logging
import re
from typing import Optional

from open_data_contract_standard.model import Server
from sqlglot import exp

from datacontract.engines.checks.sql_guard import dialect_for_server_type, sqlglot_dialect_by_name
from datacontract.model.server import get_server_type

logger = logging.getLogger(__name__)

# Which server types support native physical type checks, and which catalog
# strategy each uses. Server types not listed here (file sources, the DuckDB
# MySQL scanner, impala, kafka/dataframe) have no usable native declared type,
# so physicalType falls back to the logicalType check. The strategies are
# implemented by the ``_read_*`` readers further down and wired in ``_READERS``.
_CATALOG_STRATEGY = {
    "sqlserver": "information_schema",
    "mssql": "information_schema",  # the ODBC/ibis/dbt name for SQL Server
    "postgres": "postgres",
    "redshift": "information_schema",
    "snowflake": "information_schema",
    "databricks": "databricks",
    "oracle": "oracle",
    "athena": "full_type",
    "trino": "full_type",
    "bigquery": "bigquery",
    "exasol": "exasol",
    "clickhouse": "clickhouse",
    "hive": "hive",
    "dremio": "dremio",
}


def supports_native_type_introspection(server_type: Optional[str]) -> bool:
    """True when this backend exposes a real declared native type to check against."""
    return server_type in _CATALOG_STRATEGY


# Numeric types whose precision/scale form part of the declared type. Integer
# types also report a numeric_precision, but ``int(10)`` is not a real declared
# type, so precision is only appended for these.
_DECIMAL_TYPES = {"decimal", "numeric", "number", "dec"}

# Oracle reports DATA_LENGTH (in bytes) for every column, but the length is only
# part of the declared type for character and raw types. Appending it elsewhere
# would corrupt types such as ROWID or DATE (``rowid(10)``).
_ORACLE_LENGTH_TYPES = {"char", "nchar", "varchar", "varchar2", "nvarchar2", "raw"}


def oracle_char_length(data_type: Optional[str], data_length, char_length=None):
    """The length Oracle's declared type carries, or ``None``.

    DATA_LENGTH is only part of the declared type for character and raw types;
    appending it elsewhere would corrupt types such as ROWID or DATE. It is also
    measured in *bytes*, so ``NVARCHAR2(50)`` reports 100 and ``VARCHAR2(50
    CHAR)`` reports up to 200 in a multibyte character set — CHAR_LENGTH is the
    character count the type was declared with. RAW is declared in bytes and
    reports CHAR_LENGTH 0, so it keeps DATA_LENGTH.
    """
    data_type = (data_type or "").strip().lower()
    if data_type not in _ORACLE_LENGTH_TYPES:
        return None
    if data_type != "raw" and char_length:
        return char_length
    return data_length


# Temporal types whose fractional-seconds precision is part of the declared type.
# DATE and the legacy SQL Server DATETIME / SMALLDATETIME also report a
# datetime_precision, but they take no precision argument (``date(0)`` is not a
# type), so it is only appended for these.
_DATETIME_PRECISION_TYPES = {
    "timestamp",
    "timestamptz",
    "timestamp_ntz",
    "timestamp_ltz",
    "timestamp_tz",
    "time",
    "timetz",
    "datetime2",
    "datetimeoffset",
}

# Postgres and Redshift spell the time zone out as part of data_type, and the
# precision goes on the leading word: ``timestamp(6) without time zone``.
_TIME_ZONE_SUFFIXES = (" without time zone", " with time zone", " with local time zone")


def _split_time_zone_suffix(base: str) -> tuple[str, str]:
    for suffix in _TIME_ZONE_SUFFIXES:
        if base.lower().endswith(suffix):
            return base[: -len(suffix)].strip(), base[-len(suffix) :]
    return base, ""


def reconstruct_native_type(
    data_type: Optional[str],
    char_len=None,
    num_precision=None,
    num_scale=None,
    datetime_precision=None,
) -> Optional[str]:
    """Rebuild a parameterized native type string from catalog columns.

    ``varchar`` + char_len 255 -> ``varchar(255)`` (``-1`` means SQL Server MAX
    -> ``varchar(max)``); ``decimal`` + precision 10 + scale 2 ->
    ``decimal(10,2)``; ``timestamp_ntz`` + datetime_precision 9 ->
    ``timestamp_ntz(9)``. Precision is only attached to the types that declare
    one.
    """
    if not data_type:
        return None
    base = data_type.strip()
    if not base:
        return None

    if char_len is not None:
        try:
            length = int(char_len)
        except (TypeError, ValueError):
            return base
        return f"{base}(max)" if length < 0 else f"{base}({length})"

    if base.lower() in _DECIMAL_TYPES and num_precision is not None:
        # A zero scale is omitted (NUMBER(38), not NUMBER(38,0)): DECIMAL(p)
        # means DECIMAL(p, 0) everywhere, and the shorter spelling is what a
        # contract author would declare. The physical type comparison treats
        # the two as equal.
        if num_scale:
            return f"{base}({int(num_precision)},{int(num_scale)})"
        return f"{base}({int(num_precision)})"

    if datetime_precision is not None and "(" not in base:
        head, time_zone = _split_time_zone_suffix(base)
        if head.lower() in _DATETIME_PRECISION_TYPES:
            try:
                return f"{head}({int(datetime_precision)}){time_zone}"
            except (TypeError, ValueError):
                return base

    return base


def sqlglot_dialect(con):
    """Return the sqlglot dialect for an ibis connection, or ``None``."""
    try:
        return con.compiler.dialect
    except Exception:
        return None


# ---------------------------------------------------------------------------
# low-level catalog query helpers
# ---------------------------------------------------------------------------
def catalog_literal(server: Server, value: str) -> str:
    """A name as a string literal, escaped as the server reads it: several also take a backslash as an escape."""
    dialect = sqlglot_dialect_by_name(dialect_for_server_type(get_server_type(server)))
    return exp.Literal.string(value).sql(dialect=dialect)


def bigquery_path(*parts: str) -> str:
    """The joined names as one backquoted BigQuery identifier."""
    return exp.to_identifier(".".join(parts), quoted=True).sql(dialect="bigquery")


def _rows(con, query: str):
    """Execute a raw catalog query and return a list of row tuples, or ``None``."""
    try:
        cursor = con.raw_sql(query)
    except Exception as e:
        logger.debug("native type catalog query failed: %s", e)
        return None
    try:
        if hasattr(cursor, "fetchall"):
            return list(cursor.fetchall())
        # The pyspark backend (also used for databricks with a Spark session)
        # returns a DataFrame; iterating it would yield Column objects.
        if hasattr(cursor, "collect"):
            return list(cursor.collect())
        # clickhouse-connect returns a QueryResult, which is not iterable.
        if hasattr(cursor, "result_rows"):
            return list(cursor.result_rows)
        # Some backends (e.g. BigQuery) return an iterable result set
        # (RowIterator) instead of a DBAPI cursor.
        return list(cursor)
    except Exception as e:
        logger.debug("could not read native type catalog rows: %s", e)
        return None
    finally:
        # On DuckDB, raw_sql returns the shared connection itself; closing it
        # would tear down the connection and break subsequent checks.
        if cursor is not getattr(con, "con", None):
            try:
                cursor.close()
            except Exception:
                pass


def _map_reconstructed(con, query: str, oracle_length: bool = False) -> Optional[dict[str, str]]:
    """Read ``(column_name, data_type, length, precision, scale, …)`` rows and
    reconstruct each parameterized native type string.

    The sixth column is the catalog's own: ``datetime_precision`` for
    information_schema, ``char_length`` for Oracle, which has no
    datetime_precision (it carries the fractional seconds in data_type itself,
    as ``TIMESTAMP(6)``).
    """
    rows = _rows(con, query)
    if not rows:
        return None
    result: dict[str, str] = {}
    for row in rows:
        column_name, data_type = row[0], row[1]
        char_len, extra = row[2], row[5] if len(row) > 5 else None
        datetime_precision = None
        if oracle_length:
            char_len = oracle_char_length(data_type, char_len, extra)
        else:
            datetime_precision = extra
        native = reconstruct_native_type(data_type, char_len, row[3], row[4], datetime_precision)
        if column_name and native:
            result[str(column_name).lower()] = native
    return result or None


def _map_full_type(con, query: str) -> Optional[dict[str, str]]:
    """Read ``(column_name, data_type)`` rows where ``data_type`` is already a
    complete native type string."""
    rows = _rows(con, query)
    if not rows:
        return None
    result: dict[str, str] = {}
    for row in rows:
        column_name, data_type = row[0], row[1]
        if column_name and data_type:
            result[str(column_name).lower()] = str(data_type).strip()
    return result or None


# ---------------------------------------------------------------------------
# per-backend catalog readers (one per strategy in _CATALOG_STRATEGY)
# ---------------------------------------------------------------------------
def _schema_filter(server: Server, column: str = "table_schema") -> str:
    """``AND <column> = <server.schema>``, or ``""`` when the contract has no schema.

    A catalog spans every schema in the database, so filtering on the table name
    alone can pick up a same-named table in another schema and report its column
    types — silently, since the query still returns rows. Matched
    case-insensitively, like the table name, so a lowercase contract still
    matches Snowflake's upper-cased catalog.
    """
    if not server.schema_:
        return ""
    return f" AND upper({column}) = upper({catalog_literal(server, server.schema_)})"


def _read_information_schema(con, server: Server, model: str, data_type: str = "data_type") -> Optional[dict[str, str]]:
    """Standard ``INFORMATION_SCHEMA.COLUMNS`` with separate length/precision.

    ``datetime_precision`` is part of the declared type of a timestamp or time
    column (Snowflake's own importer writes ``TIMESTAMP_NTZ(9)``), so it is read
    alongside the character and numeric parts.
    """
    query = (
        f"SELECT column_name, {data_type}, character_maximum_length, "
        "numeric_precision, numeric_scale, datetime_precision "
        f"FROM INFORMATION_SCHEMA.COLUMNS WHERE upper(table_name) = upper({catalog_literal(server, model)})"
        f"{_schema_filter(server)}"
    )
    return _map_reconstructed(con, query)


# A column's type as declared (``timestamp(3) with time zone``, ``numeric(10,2)[]``); for a domain
# column, the domain's base type, which is also the type information_schema's data_type reports.
POSTGRES_FORMAT_TYPE = (
    "(SELECT CASE WHEN pg_type.typtype = 'd' THEN format_type(pg_type.typbasetype, pg_type.typtypmod) "
    "ELSE format_type(pg_attribute.atttypid, pg_attribute.atttypmod) END "
    "FROM pg_catalog.pg_attribute JOIN pg_catalog.pg_type ON pg_type.oid = pg_attribute.atttypid "
    "WHERE pg_attribute.attrelid = to_regclass(quote_ident(table_schema) || '.' || quote_ident(table_name)) "
    "AND pg_attribute.attnum = ordinal_position)"
)

# Postgres reports ``USER-DEFINED`` as the data_type of every enum and
# extension type column; ``udt_name`` holds the type's name (``order_status``)
# and ``format_type`` its modifiers (``vector(3)``, ``geometry(Point,4326)``).
# It reports ``ARRAY`` for every array column, whose element type only
# ``format_type`` gives (``text[]``).
POSTGRES_DATA_TYPE = (
    f"CASE WHEN data_type = 'USER-DEFINED' THEN udt_name || coalesce(substring({POSTGRES_FORMAT_TYPE}"
    r" from '\(.*\)$'), '') "
    f"WHEN data_type = 'ARRAY' AND right({POSTGRES_FORMAT_TYPE}, 2) = '[]' THEN {POSTGRES_FORMAT_TYPE} "
    "ELSE data_type END"
)


def _read_postgres(con, server: Server, model: str) -> Optional[dict[str, str]]:
    """Postgres-compatible engines (RisingWave) may lack ``udt_name`` or ``pg_attribute``, so fall back to ``data_type``."""
    return _read_information_schema(con, server, model, data_type=POSTGRES_DATA_TYPE) or _read_information_schema(
        con, server, model
    )


def _read_oracle(con, server: Server, model: str) -> Optional[dict[str, str]]:
    """Oracle exposes columns via ``ALL_TAB_COLUMNS`` instead of information_schema.

    ``CHAR_LENGTH`` is read next to ``DATA_LENGTH`` because the latter is in
    bytes, which is not the length ``NVARCHAR2(50)`` was declared with.
    """
    query = (
        "SELECT column_name, data_type, data_length, data_precision, data_scale, char_length "
        f"FROM all_tab_columns WHERE upper(table_name) = upper({catalog_literal(server, model)})"
        f"{_schema_filter(server, 'owner')}"
    )
    return _map_reconstructed(con, query, oracle_length=True)


def _read_databricks(con, server: Server, model: str) -> Optional[dict[str, str]]:
    """Databricks reports a complex column as the bare token in ``data_type``
    (``array<string>`` as ``ARRAY``), which cannot be checked against the
    declared element types; ``full_data_type`` carries the whole spelling.

    It only exists in Unity Catalog, so a workspace whose ``information_schema``
    lacks the column falls back to the reconstructed parts.
    """
    query = (
        "SELECT column_name, full_data_type FROM information_schema.columns "
        f"WHERE upper(table_name) = upper({catalog_literal(server, model)}){_schema_filter(server)}"
    )
    return _map_full_type(con, query) or _read_information_schema(con, server, model)


def _read_full_type_information_schema(con, server: Server, model: str) -> Optional[dict[str, str]]:
    """Athena and Trino report a complete type string in ``data_type``.

    Their ``information_schema.columns`` has no length or precision columns at
    all, so asking for them fails the whole query and silently skips the check.
    """
    query = (
        "SELECT column_name, data_type FROM information_schema.columns "
        f"WHERE lower(table_name) = lower({catalog_literal(server, model)}){_schema_filter(server)}"
    )
    return _map_full_type(con, query)


def _read_bigquery(con, server: Server, model: str) -> Optional[dict[str, str]]:
    """BigQuery's INFORMATION_SCHEMA must be dataset-qualified; table names are
    case-sensitive and data_type is already a full type string."""
    if not server.project or not server.dataset:
        return None
    query = (
        "SELECT column_name, data_type "
        f"FROM {bigquery_path(server.project, server.dataset)}.INFORMATION_SCHEMA.COLUMNS "
        f"WHERE table_name = {catalog_literal(server, model)}"
    )
    return _map_full_type(con, query)


def _read_bigquery_function(con, server: Server, model: str, call: str) -> Optional[dict[str, str]]:
    """The columns of a table function, from its INFORMATION_SCHEMA.ROUTINES row or a dry run of ``call``."""
    if not server.project or not server.dataset:
        return None
    query = (
        "SELECT data_type "
        f"FROM {bigquery_path(server.project, server.dataset)}.INFORMATION_SCHEMA.ROUTINES "
        f"WHERE routine_name = {catalog_literal(server, model)} AND routine_type = 'TABLE FUNCTION'"
    )
    rows = _rows(con, query)
    match = (
        re.fullmatch(r"\s*TABLE\s*<(.*)>\s*", str(rows[0][0] or ""), flags=re.IGNORECASE | re.DOTALL) if rows else None
    )
    try:
        if match is None:
            from google.cloud import bigquery

            job = con.client.query(call, job_config=bigquery.QueryJobConfig(dry_run=True))
            return {f.name.lower(): _bigquery_field_type(f) for f in job.schema} or None
        columns = exp.DataType.build(f"STRUCT<{match.group(1)}>", dialect="bigquery").expressions
        return {c.name.lower(): c.args["kind"].sql(dialect="bigquery") for c in columns} or None
    except Exception as e:  # unreadable, so the logicalType is compared instead
        logger.debug("Could not read the return type of table function %s: %s", model, e)
        return None


def _bigquery_field_type(field) -> str:
    """A dry-run `SchemaField` as SQL, e.g. `ARRAY<STRUCT<city STRING>>`, with its legacy type names mapped."""
    kind = {"INTEGER": "INT64", "FLOAT": "FLOAT64", "BOOLEAN": "BOOL", "RECORD": "STRUCT"}.get(
        field.field_type, field.field_type
    )
    if kind == "STRUCT":
        kind = f"STRUCT<{', '.join(f'{f.name} {_bigquery_field_type(f)}' for f in field.fields)}>"
    elif kind == "RANGE" and field.range_element_type:
        kind = f"RANGE<{field.range_element_type.element_type}>"
    return f"ARRAY<{kind}>" if field.mode == "REPEATED" else kind


def _read_exasol(con, server: Server, model: str) -> Optional[dict[str, str]]:
    """Exasol reports a complete type string in ``SYS.EXA_ALL_COLUMNS.column_type``,
    with the character set appended to string types (``VARCHAR(100) UTF8``)."""
    schema_filter = _schema_filter(server, column="column_schema")
    query = (
        "SELECT column_name, column_type FROM SYS.EXA_ALL_COLUMNS "
        f"WHERE upper(column_table) = upper({catalog_literal(server, model)}){schema_filter}"
    )
    native_types = _map_full_type(con, query)
    if not native_types:
        return None
    return {column: strip_exasol_charset(native) for column, native in native_types.items()}


def strip_exasol_charset(native_type: str) -> str:
    return re.sub(r"\s+(UTF8|ASCII)$", "", native_type, flags=re.IGNORECASE)


def _read_clickhouse(con, server: Server, model: str) -> Optional[dict[str, str]]:
    """``system.columns.type`` is the complete declared type (``Nullable(String)``,
    ``Decimal(10, 2)``); ClickHouse table names are case-sensitive."""
    database = catalog_literal(server, server.database) if server.database else "currentDatabase()"
    query = f"SELECT name, type FROM system.columns WHERE database = {database} AND table = {catalog_literal(server, model)}"
    return _map_full_type(con, query)


def _read_hive(con, server: Server, model: str) -> Optional[dict[str, str]]:
    """Hive has no ``information_schema`` unless the ``sys`` database is set up, but
    ``DESCRIBE`` reports the complete declared type (``varchar(10)``,
    ``array<string>``), followed by a partition section that repeats its columns."""
    table = ".".join(f"`{part.replace('`', '``')}`" for part in (server.database, model) if part)
    rows = _rows(con, f"DESCRIBE {table}")
    if not rows:
        return None
    result: dict[str, str] = {}
    for row in rows:
        column_name = (row[0] or "").strip()
        if not column_name or column_name.startswith("#"):
            break
        result[column_name.lower()] = str(row[1]).strip()
    return result or None


def _read_dremio(con, server: Server, model: str) -> Optional[dict[str, str]]:
    """Dremio's ``INFORMATION_SCHEMA.COLUMNS`` reports a list or struct column as a bare
    ``ARRAY`` or ``ROW``; the schema of a query's results names the element and field types.
    The table resolves in the server's path, which the connection pins."""
    from datacontract.engines.ibis.connections.dremio import native_type

    table = '"' + model.replace('"', '""') + '"'
    try:
        cursor = con.raw_sql(f"SELECT * FROM {table} LIMIT 0")
    except Exception as e:
        logger.debug("could not read the Dremio column types of %s: %s", model, e)
        return None
    result = {
        str(column["name"]).lower(): native
        for column in getattr(cursor, "schema", None) or []
        if (native := native_type(column.get("type")))
    }
    return result or None


_READERS = {
    "information_schema": _read_information_schema,
    "postgres": _read_postgres,
    "oracle": _read_oracle,
    "databricks": _read_databricks,
    "full_type": _read_full_type_information_schema,
    "bigquery": _read_bigquery,
    "exasol": _read_exasol,
    "clickhouse": _read_clickhouse,
    "hive": _read_hive,
    "dremio": _read_dremio,
}


def fetch_native_types(
    con, server: Server, model: str, function_call: Optional[str] = None
) -> Optional[dict[str, str]]:
    """Return ``{column_name_lower: native_type_string}`` for ``model``, or the table function ``function_call`` calls.

    Returns ``None`` when the native declared type is unavailable for this
    backend, so the caller skips physical type checks rather than failing them.
    """
    strategy = _CATALOG_STRATEGY.get(get_server_type(server))
    if function_call is not None:
        return _read_bigquery_function(con, server, model, function_call) if strategy == "bigquery" else None
    return _READERS[strategy](con, server, model) if strategy else None
