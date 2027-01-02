import pytest

from datacontract.engines.checks.physical_type_match import physical_type_matches
from datacontract.engines.ibis.native_type import (
    _rows,
    oracle_char_length,
    reconstruct_native_type,
    strip_exasol_charset,
    supports_native_type_introspection,
)


# --- physical_type_matches -------------------------------------------------
def test_uniqueidentifier_matches_on_sqlserver():
    ok, reason = physical_type_matches("uniqueidentifier", "uniqueidentifier", "tsql")
    assert ok is True
    assert reason == ""


def test_case_insensitive():
    ok, _ = physical_type_matches("UNIQUEIDENTIFIER", "uniqueidentifier", "tsql")
    assert ok is True


def test_dialect_aliases_match():
    # int ≡ integer, decimal ≡ numeric
    assert physical_type_matches("int", "integer", "postgres")[0] is True
    assert physical_type_matches("decimal(10,2)", "numeric(10,2)", "postgres")[0] is True


def test_length_enforced_only_when_declared():
    # Contract declares a length -> must match.
    ok, reason = physical_type_matches("varchar(255)", "varchar(100)", "tsql")
    assert ok is False
    assert "varchar(255)" in reason and "varchar(100)" in reason
    # Contract omits the length -> any length matches.
    assert physical_type_matches("varchar", "varchar(255)", "tsql")[0] is True


def test_timestamp_matches_timestamptz():
    # A declared timestamp is compatible with a timestamptz column (timezone
    # variance is not distinguished at the level most contracts are written at).
    assert physical_type_matches("timestamp", "timestamp with time zone", "postgres")[0] is True
    assert physical_type_matches("timestamp", "timestamptz", "postgres")[0] is True


def test_distinct_native_types_do_not_match():
    # varchar and nvarchar are genuinely different native types.
    ok, _ = physical_type_matches("varchar(255)", "nvarchar(255)", "tsql")
    assert ok is False


def test_snowflake_text_and_varchar_are_the_same_type():
    # Snowflake's INFORMATION_SCHEMA reports a VARCHAR column as TEXT; there they
    # are synonyms, so a contract declaring VARCHAR must match its own column.
    assert physical_type_matches("VARCHAR", "TEXT(16777216)", "snowflake")[0] is True
    assert physical_type_matches("TEXT", "TEXT(16777216)", "snowflake")[0] is True
    # the declared length is still enforced
    assert physical_type_matches("VARCHAR(10)", "TEXT(16777216)", "snowflake")[0] is False
    # and the alias is Snowflake's alone
    assert physical_type_matches("VARCHAR(255)", "TEXT", "tsql")[0] is False


def test_snowflake_numeric_aliases_are_the_same_type():
    # Snowflake stores INT/INTEGER/BIGINT/SMALLINT/TINYINT/BYTEINT/NUMBER as
    # NUMBER(38,0), and FLOAT/REAL/DOUBLE as FLOAT, and reports only the canonical
    # name, so a contract declaring any alias must match its own column.
    assert physical_type_matches("BIGINT", "NUMBER(38,0)", "snowflake")[0] is True
    assert physical_type_matches("INTEGER", "NUMBER(38,0)", "snowflake")[0] is True
    assert physical_type_matches("REAL", "FLOAT", "snowflake")[0] is True
    assert physical_type_matches("DOUBLE", "FLOAT", "snowflake")[0] is True
    # exact and approximate numerics stay distinct
    assert physical_type_matches("NUMBER", "FLOAT", "snowflake")[0] is False
    assert physical_type_matches("FLOAT", "NUMBER(12,2)", "snowflake")[0] is False


def test_precision_is_only_enforced_when_the_contract_declares_it():
    # sqlglot fills in the dialect's default precision, so a bare NUMBER parses as
    # DECIMAL(38,0); that default must not be compared against the real column.
    assert physical_type_matches("NUMBER", "NUMBER(12,2)", "snowflake")[0] is True
    assert physical_type_matches("DECIMAL", "NUMBER(12,2)", "snowflake")[0] is True
    assert physical_type_matches("NUMERIC", "NUMBER(12,2)", "postgres")[0] is True
    # a declared precision is still enforced
    assert physical_type_matches("NUMBER(5,0)", "NUMBER(12,2)", "snowflake")[0] is False


def test_bigquery_legacy_type_names_match_googlesql_names():
    # `datacontract import bigquery` writes the names the BigQuery API returns
    # (INTEGER, FLOAT, BOOLEAN, RECORD); INFORMATION_SCHEMA reports the GoogleSQL
    # names. BigQuery resolves both to the same type.
    assert physical_type_matches("INTEGER", "INT64", "bigquery")[0] is True
    assert physical_type_matches("FLOAT", "FLOAT64", "bigquery")[0] is True
    assert physical_type_matches("BOOLEAN", "BOOL", "bigquery")[0] is True
    assert physical_type_matches("RECORD", "STRUCT<field1 INT64>", "bigquery")[0] is True
    assert physical_type_matches("SMALLINT", "INT64", "bigquery")[0] is True
    assert physical_type_matches("BYTEINT", "INT64", "bigquery")[0] is True


def test_bigquery_datetime_and_timestamp_stay_distinct():
    assert physical_type_matches("DATETIME", "TIMESTAMP", "bigquery")[0] is False
    assert physical_type_matches("TIMESTAMP", "DATETIME", "bigquery")[0] is False


def test_integer_widths_stay_distinct_outside_bigquery():
    # Aliasing is the dialect's call, not ours: INTEGER is a narrower type than
    # BIGINT in Postgres, so declaring one against the other fails.
    assert physical_type_matches("INTEGER", "BIGINT", "postgres")[0] is False


def test_non_numeric_types_never_alias():
    # sqlglot renders a type a dialect does not model onto the nearest one it has
    # (Databricks TIME onto TIMESTAMP, MySQL VARCHAR onto TEXT). Only numeric
    # widths alias, so those stay distinct.
    assert physical_type_matches("TIME", "TIMESTAMP", "databricks")[0] is False
    assert physical_type_matches("TIMESTAMP", "TIME", "databricks")[0] is False
    assert physical_type_matches("TEXT", "VARCHAR(255)", "mysql")[0] is False
    assert physical_type_matches("STRING", "VARCHAR(10)", "databricks")[0] is False


def test_wrong_base_type_fails():
    ok, reason = physical_type_matches("uniqueidentifier", "int", "tsql")
    assert ok is False
    assert "uniqueidentifier" in reason


def test_cross_dialect_physicaltype_is_skipped():
    # uniqueidentifier is not a Snowflake type -> cannot resolve -> skip (None).
    result, reason = physical_type_matches("uniqueidentifier", "varchar", "snowflake")
    assert result is None
    assert "snowflake" in reason.lower() or "not a valid type" in reason.lower()


def test_exotic_oracle_types_match_via_string_fallback():
    # sqlglot cannot parse these Oracle types; identical columns still match.
    assert physical_type_matches("ROWID", "ROWID", "oracle")[0] is True
    assert physical_type_matches("RAW", "RAW(2000)", "oracle")[0] is True
    assert physical_type_matches("INTERVAL DAY(2) TO SECOND(6)", "INTERVAL DAY(2) TO SECOND(6)", "oracle")[0] is True


def test_exotic_oracle_types_mismatch_when_different():
    # Both unparseable but genuinely different base types -> fail, not skip.
    assert physical_type_matches("ROWID", "UROWID", "oracle")[0] is False


def test_empty_expected_is_skipped():
    assert physical_type_matches("", "varchar", "tsql")[0] is None
    assert physical_type_matches(None, "varchar", "tsql")[0] is None


def test_bigquery_types_match():
    assert physical_type_matches("STRING", "STRING", "bigquery")[0] is True
    assert physical_type_matches("NUMERIC", "NUMERIC(10, 2)", "bigquery")[0] is True
    assert physical_type_matches("STRING", "INT64", "bigquery")[0] is False


def test_athena_types_match():
    assert physical_type_matches("varchar", "varchar(255)", "athena")[0] is True
    assert physical_type_matches("varchar(255)", "varchar(100)", "athena")[0] is False


def test_athena_hive_spellings_match_trino_reports():
    # Glue stores Hive DDL spellings; Athena reports the Trino names back.
    # STRING and VARCHAR are the same type there, so an imported contract
    # (array<string>) must match its own column (array(varchar)).
    assert physical_type_matches("string", "varchar", "athena")[0] is True
    assert physical_type_matches("array<string>", "array(varchar)", "athena")[0] is True
    # the alias belongs to the Trino family of dialects alone
    assert physical_type_matches("string", "varchar", "postgres")[0] is False


def test_exasol_integer_aliases_are_their_decimal_types():
    # Exasol stores INT as DECIMAL(18,0) and BIGINT as DECIMAL(36,0), which is
    # what its catalog reports; the aliases carry the precision with them.
    assert physical_type_matches("INTEGER", "DECIMAL(18,0)", "exasol")[0] is True
    assert physical_type_matches("INTEGER", "DECIMAL(10,0)", "exasol")[0] is False
    assert physical_type_matches("BIGINT", "DECIMAL(18,0)", "exasol")[0] is False
    assert physical_type_matches("FLOAT", "DOUBLE", "exasol")[0] is True
    # NUMBER(p,s) is DECIMAL; only a bare NUMBER is DOUBLE
    assert physical_type_matches("NUMBER(5,2)", "DECIMAL(5,2)", "exasol")[0] is True
    assert physical_type_matches("NUMBER", "DOUBLE", "exasol")[0] is True
    # the aliases belong to Exasol alone
    assert physical_type_matches("INTEGER", "DECIMAL(18,0)", "postgres")[0] is False


def test_exasol_string_interval_and_hash_aliases_carry_their_defaults():
    assert physical_type_matches("NVARCHAR(10)", "VARCHAR(10)", "exasol")[0] is True
    assert physical_type_matches("NVARCHAR(10)", "VARCHAR(20)", "exasol")[0] is False
    assert physical_type_matches("CLOB", "VARCHAR(2000000)", "exasol")[0] is True
    assert physical_type_matches("NCHAR(2)", "CHAR(2)", "exasol")[0] is True
    assert physical_type_matches("HASHTYPE(128 BIT)", "HASHTYPE(16 BYTE)", "exasol")[0] is True
    assert physical_type_matches("HASHTYPE(256 BIT)", "HASHTYPE(16 BYTE)", "exasol")[0] is False
    assert physical_type_matches("INTERVAL YEAR TO MONTH", "INTERVAL YEAR(2) TO MONTH", "exasol")[0] is True
    assert physical_type_matches("INTERVAL DAY TO SECOND", "INTERVAL DAY(2) TO SECOND(3)", "exasol")[0] is True
    assert physical_type_matches("INTERVAL DAY(4) TO SECOND", "INTERVAL DAY(4) TO SECOND(3)", "exasol")[0] is True
    assert physical_type_matches("INTERVAL DAY TO SECOND", "INTERVAL DAY(2) TO SECOND(6)", "exasol")[0] is False


def test_exasol_charset_suffix_is_not_part_of_the_type():
    # the catalog reports `VARCHAR(100) UTF8`; the reader strips it, and so does
    # a contract that copied that spelling
    assert strip_exasol_charset("VARCHAR(100) UTF8") == "VARCHAR(100)"
    assert strip_exasol_charset("CHAR(2) ASCII") == "CHAR(2)"
    assert strip_exasol_charset("DECIMAL(18,0)") == "DECIMAL(18,0)"
    assert physical_type_matches("VARCHAR(100) UTF8", "VARCHAR(100)", "exasol")[0] is True
    assert physical_type_matches("VARCHAR(50) UTF8", "VARCHAR(100)", "exasol")[0] is False


def test_snowflake_declared_scale_zero_matches_reconstructed_column():
    # An INT column reports precision 38 / scale 0; the reconstructed native
    # type must satisfy a contract declaring the type either way (#1377).
    reconstructed = reconstruct_native_type("NUMBER", num_precision=38, num_scale=0)
    assert physical_type_matches("NUMBER(38,0)", reconstructed, "snowflake")[0] is True
    assert physical_type_matches("NUMBER(38)", reconstructed, "snowflake")[0] is True
    assert physical_type_matches("NUMBER(12,2)", reconstructed, "snowflake")[0] is False


def test_declared_fractional_seconds_precision_matches_its_own_column():
    # The catalog reports the fractional seconds separately, in
    # datetime_precision; without it a declared TIMESTAMP_NTZ(9) — which is what
    # `datacontract import snowflake` writes — failed against its own column.
    reconstructed = reconstruct_native_type("TIMESTAMP_NTZ", datetime_precision=9)
    assert reconstructed == "TIMESTAMP_NTZ(9)"
    assert physical_type_matches("TIMESTAMP_NTZ(9)", reconstructed, "snowflake")[0] is True
    assert physical_type_matches("TIMESTAMP_NTZ", reconstructed, "snowflake")[0] is True
    assert physical_type_matches("TIMESTAMP_NTZ(3)", reconstructed, "snowflake")[0] is False

    assert (
        physical_type_matches("datetime2(7)", reconstruct_native_type("datetime2", datetime_precision=7), "tsql")[0]
        is True
    )
    assert physical_type_matches("time(3)", reconstruct_native_type("time", datetime_precision=3), "tsql")[0] is True


def test_postgres_precision_goes_on_the_leading_word():
    # Postgres spells the time zone out in data_type, and the precision belongs
    # to the type name: `timestamp(6) without time zone`, not `timestamp
    # without time zone(6)`, which does not parse.
    reconstructed = reconstruct_native_type("timestamp without time zone", datetime_precision=6)
    assert reconstructed == "timestamp(6) without time zone"
    assert physical_type_matches("timestamp(6)", reconstructed, "postgres")[0] is True
    assert physical_type_matches("timestamp", reconstructed, "postgres")[0] is True
    assert physical_type_matches("timestamp(3)", reconstructed, "postgres")[0] is False

    with_tz = reconstruct_native_type("timestamp with time zone", datetime_precision=6)
    assert with_tz == "timestamp(6) with time zone"
    assert physical_type_matches("timestamptz", with_tz, "postgres")[0] is True


def test_datetime_precision_is_only_added_to_types_that_declare_one():
    # DATE and the legacy SQL Server DATETIME report a datetime_precision but
    # take no argument, so `date(0)` must never be reconstructed.
    assert reconstruct_native_type("date", datetime_precision=0) == "date"
    assert reconstruct_native_type("datetime", datetime_precision=3) == "datetime"
    assert reconstruct_native_type("smalldatetime", datetime_precision=0) == "smalldatetime"
    # Oracle carries the precision inside data_type already
    assert reconstruct_native_type("TIMESTAMP(6)", datetime_precision=6) == "TIMESTAMP(6)"
    # a character or decimal type still wins over datetime_precision
    assert reconstruct_native_type("varchar", char_len=10, datetime_precision=6) == "varchar(10)"


def test_oracle_length_is_read_in_characters_not_bytes():
    # ALL_TAB_COLUMNS.DATA_LENGTH is in bytes: NVARCHAR2(50) reports 100 and
    # VARCHAR2(50 CHAR) reports 200 in a multibyte character set. CHAR_LENGTH is
    # the length the type was declared with.
    assert oracle_char_length("NVARCHAR2", 100, 50) == 50
    assert oracle_char_length("VARCHAR2", 200, 50) == 50
    assert oracle_char_length("CHAR", 4, 1) == 1
    # RAW is declared in bytes and reports CHAR_LENGTH 0
    assert oracle_char_length("RAW", 2000, 0) == 2000
    # types that carry no length at all are unchanged
    assert oracle_char_length("DATE", 7, 0) is None
    assert oracle_char_length("NUMBER", 22, 0) is None
    # a catalog that does not report CHAR_LENGTH keeps the old behaviour
    assert oracle_char_length("VARCHAR2", 50) == 50

    assert physical_type_matches("NVARCHAR2(50)", reconstruct_native_type("NVARCHAR2", 50), "oracle")[0] is True


def test_decimal_missing_scale_means_scale_zero():
    # DECIMAL(p) is DECIMAL(p, 0) in every supported dialect.
    assert physical_type_matches("NUMERIC(10)", "numeric(10,0)", "postgres")[0] is True
    assert physical_type_matches("decimal(10,0)", "decimal(10)", "tsql")[0] is True
    assert physical_type_matches("decimal(10,2)", "decimal(10)", "tsql")[0] is False


def test_snowflake_structured_object_matches_show_columns_rendering():
    # SHOW COLUMNS renders the real structured type with canonical names and
    # default parameters filled in; the declared aliases must match it (#1377).
    assert (
        physical_type_matches("OBJECT(a INT, b TEXT)", "OBJECT(a NUMBER(38,0), b VARCHAR(16777216))", "snowflake")[0]
        is True
    )
    # field order does not matter
    assert physical_type_matches("OBJECT(b TEXT, a INT)", "OBJECT(a INT, b TEXT)", "snowflake")[0] is True
    # nested structures recurse
    assert (
        physical_type_matches(
            "OBJECT(a ARRAY(NUMBER), b OBJECT(c TEXT))",
            "OBJECT(a ARRAY(NUMBER(38,0)), b OBJECT(c VARCHAR(99)))",
            "snowflake",
        )[0]
        is True
    )
    # a different field name, element type, or declared precision still fails
    assert physical_type_matches("OBJECT(a INT, b TEXT)", "OBJECT(a INT, c TEXT)", "snowflake")[0] is False
    assert physical_type_matches("ARRAY(NUMBER)", "ARRAY(VARCHAR(5))", "snowflake")[0] is False
    assert physical_type_matches("OBJECT(a NUMBER(5,2))", "OBJECT(a NUMBER(38,0))", "snowflake")[0] is False


def test_snowflake_structured_object_matches_stripped_catalog_token():
    # INFORMATION_SCHEMA reports a structured column as its bare token
    # (OBJECT(a INT, b TEXT) as OBJECT); the stripped field list cannot
    # contradict the declaration, so this matches rather than always failing.
    assert physical_type_matches("OBJECT(a INT, b TEXT)", "OBJECT", "snowflake")[0] is True
    assert physical_type_matches("ARRAY(NUMBER)", "ARRAY", "snowflake")[0] is True
    # the base type is still enforced
    assert physical_type_matches("OBJECT(a INT)", "ARRAY", "snowflake")[0] is False


def test_snowflake_array_element_parameters():
    assert physical_type_matches("ARRAY(NUMBER)", "ARRAY(NUMBER(38,0))", "snowflake")[0] is True
    assert physical_type_matches("ARRAY(VARCHAR)", "ARRAY(VARCHAR(16777216))", "snowflake")[0] is True
    assert physical_type_matches("MAP(VARCHAR, NUMBER)", "MAP(VARCHAR(16777216), NUMBER(38,0))", "snowflake")[0] is True


# --- supports_native_type_introspection ------------------------------------
def test_supported_backends():
    for s in ["sqlserver", "postgres", "redshift", "snowflake", "databricks", "trino", "oracle", "athena", "bigquery"]:
        assert supports_native_type_introspection(s) is True


def test_unsupported_backends():
    for s in ["local", "s3", "mysql", "impala", "kafka", "dataframe", None]:
        assert supports_native_type_introspection(s) is False


# --- reconstruct_native_type ----------------------------------------------
def test_reconstruct_plain_type():
    assert reconstruct_native_type("uniqueidentifier") == "uniqueidentifier"


def test_reconstruct_with_char_length():
    assert reconstruct_native_type("varchar", char_len=255) == "varchar(255)"


def test_reconstruct_sqlserver_max_length():
    # SQL Server reports CHARACTER_MAXIMUM_LENGTH = -1 for varchar(max).
    assert reconstruct_native_type("varchar", char_len=-1) == "varchar(max)"


def test_reconstruct_decimal_precision_scale():
    assert reconstruct_native_type("decimal", num_precision=10, num_scale=2) == "decimal(10,2)"
    assert reconstruct_native_type("decimal", num_precision=10, num_scale=0) == "decimal(10)"


def test_reconstruct_integer_ignores_numeric_precision():
    # int reports numeric_precision 10, but int(10) is not a real declared type.
    assert reconstruct_native_type("int", num_precision=10, num_scale=0) == "int"


def test_reconstruct_none():
    assert reconstruct_native_type(None) is None


# --- _rows -----------------------------------------------------------------
class _SparkLikeDataFrame:
    """Iterating a Spark DataFrame yields Column objects, not rows; only
    ``collect()`` returns the rows."""

    def __iter__(self):
        raise AssertionError("must not iterate a Spark DataFrame")

    def collect(self):
        return [("postal_code", "string", None, None, None)]


class _SparkLikeConnection:
    def raw_sql(self, query):
        return _SparkLikeDataFrame()


def test_rows_collects_spark_dataframe():
    assert _rows(_SparkLikeConnection(), "select 1") == [("postal_code", "string", None, None, None)]


class _ClickHouseLikeQueryResult:
    """clickhouse-connect's QueryResult is neither a DB-API cursor nor iterable."""

    result_rows = [("order_id", "String")]

    def close(self):
        pass


class _ClickHouseLikeConnection:
    def raw_sql(self, query):
        return _ClickHouseLikeQueryResult()


def test_rows_reads_a_clickhouse_query_result():
    assert _rows(_ClickHouseLikeConnection(), "select 1") == [("order_id", "String")]


@pytest.mark.parametrize(
    "declared, actual",
    [
        ("varchar", "String"),
        ("VARCHAR(255)", "String"),
        ("text", "String"),
        ("Nullable(varchar(10))", "Nullable(String)"),
        ("Array(varchar)", "Array(String)"),
        ("Map(varchar, Int32)", "Map(String, Int32)"),
        ("timestamp", "DateTime"),
        ("int", "Int32"),
        ("bigint", "Int64"),
        ("double", "Float64"),
        ("boolean", "Bool"),
    ],
)
def test_clickhouse_sql_spellings_match_the_type_clickhouse_stores(declared, actual):
    assert physical_type_matches(declared, actual, "clickhouse")[0] is True


@pytest.mark.parametrize(
    "declared, actual, expected",
    [
        ("DateTime64(3)", "DateTime64(3, 'UTC')", True),
        ("DateTime", "DateTime('UTC')", True),
        ("DateTime64(6)", "DateTime64(3, 'UTC')", False),
        ("DateTime64(3, 'Europe/Berlin')", "DateTime64(3, 'UTC')", False),
        ("DateTime('UTC')", "DateTime", False),
    ],
)
def test_clickhouse_time_zone_is_only_checked_when_declared(declared, actual, expected):
    assert physical_type_matches(declared, actual, "clickhouse")[0] is expected


@pytest.mark.parametrize(
    "declared, actual",
    [
        ("Int32", "Int64"),
        ("UInt32", "Int32"),
        ("String", "FixedString(3)"),
        ("String", "LowCardinality(String)"),
        ("LowCardinality(String)", "String"),
        ("Decimal(12, 2)", "Decimal(10, 2)"),
        ("Array(String)", "Array(Int32)"),
        ("Date", "Date32"),
        ("varchar", "Int32"),
    ],
)
def test_clickhouse_distinct_types_do_not_match(declared, actual):
    assert physical_type_matches(declared, actual, "clickhouse")[0] is False


def test_clickhouse_types_are_read_in_the_dialect_ibis_compiles_to():
    """At runtime the dialect is ibis's ClickHouse subclass, not sqlglot's name."""
    from ibis.backends.sql.compilers.clickhouse import compiler

    assert physical_type_matches("VARCHAR(255)", "String", compiler.dialect)[0] is True
    assert physical_type_matches("DateTime64(3)", "DateTime64(3, 'UTC')", compiler.dialect)[0] is True


@pytest.mark.parametrize(
    "declared, actual, expected",
    [
        ("string", "string", True),
        ("STRING", "string", True),
        ("varchar(10)", "varchar(10)", True),
        ("varchar(20)", "varchar(10)", False),
        ("int", "bigint", False),
        ("decimal(10,2)", "decimal(10,2)", True),
        ("array<string>", "array<string>", True),
        ("array<int>", "array<string>", False),
        ("struct<city:string,zip:string>", "struct<city:string,zip:string>", True),
        ("struct<city:string,postcode:string>", "struct<city:string,zip:string>", False),
        ("map<string,bigint>", "map<string,bigint>", True),
    ],
)
def test_hive_types_in_the_dialect_ibis_compiles_hive_queries_to(declared, actual, expected):
    """Hive is reached through ibis's Impala backend, so its types are read as Impala's."""
    from ibis.backends.sql.compilers.impala import compiler

    assert physical_type_matches(declared, actual, compiler.dialect)[0] is expected


@pytest.mark.parametrize(
    "actual, matches",
    [
        ("order_status", True),
        ("citext", True),
        ("vector(3)", True),
        ("geometry(Point,4326)", True),
        ("datetime", True),
        ("string", True),
        ("integer", False),
        ("timestamp(3) without time zone", False),
        ("numeric(10,2)", False),
        ("text[]", False),
    ],
)
def test_postgres_user_defined_matches_enum_and_extension_types(actual, matches):
    assert physical_type_matches("USER-DEFINED", actual, "postgres")[0] is matches
