"""Regression tests for the Redshift Postgres schema-introspection patch.

Redshift rides ibis's Postgres backend, whose ``get_schema`` query joins
``pg_catalog.pg_enum`` to detect enum columns. Redshift does not expose
``pg_enum``, so the unpatched query fails with ``relation "pg_catalog.pg_enum"
does not exist``. These tests assert the patched query never references
``pg_enum`` and still types columns correctly, without needing a live Redshift.

Redshift also reads a backslash in a string as an escape, unlike Postgres. The
tests of the compiled SQL assert that every string ends where the contract ends it.
"""

import contextlib

import pytest
import sqlglot

sc = pytest.importorskip("ibis.backends.sql.compilers")

from datacontract.engines.ibis.connections import redshift_patch  # noqa: E402
from datacontract.engines.ibis.ibis_check_execute import _apply_row_filter  # noqa: E402


class _StubCursor:
    def __init__(self, rows):
        self._rows = rows

    def execute(self, sql, params=None, prepare=False):
        self._executed_sql = sql
        return self

    def fetchall(self):
        return self._rows

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _StubPostgresConnection:
    """Minimal stand-in exposing what the patched introspection method touches."""

    name = "postgres"
    compiler = sc.postgres.compiler
    current_database = "dev"
    _session_temp_db = None

    def __init__(self, rows):
        self._cursor = _StubCursor(rows)

    @property
    def con(self):
        return self

    def cursor(self):
        return self._cursor

    @contextlib.contextmanager
    def transaction(self):
        yield


def test_get_schema_query_omits_pg_enum_and_types_columns():
    rows = [
        ("cust_code", "character varying(10)", False),
        ("cust_state", "character varying(24)", True),
    ]
    con = _StubPostgresConnection(rows)

    schema = redshift_patch._get_schema(con, "customer", database="dwh_academic")

    assert "pg_enum" not in con._cursor._executed_sql
    assert schema["cust_code"].is_string()
    assert schema["cust_code"].nullable is False
    assert schema["cust_state"].nullable is True


def test_get_schema_raises_table_not_found_when_empty():
    import ibis.common.exceptions as com

    con = _StubPostgresConnection([])
    with pytest.raises(com.TableNotFound):
        redshift_patch._get_schema(con, "missing", database="dwh_academic")


def test_apply_patch_rebinds_get_schema():
    class _Backend:
        def get_schema(self, *a, **k):  # pragma: no cover - replaced by the patch
            return "original"

    backend = _Backend()
    redshift_patch.apply_redshift_compatibility_patch(backend)

    assert backend.get_schema.__func__ is redshift_patch._get_schema


@pytest.fixture
def orders():
    """The table `orders` of a Redshift connection that compiles SQL without a server."""
    import ibis.expr.operations as ops
    import ibis.expr.schema as sch
    from ibis.backends.postgres import Backend

    con = Backend()
    redshift_patch.apply_redshift_compatibility_patch(con)
    schema = sch.Schema({"code": "string"})
    con._get_schema_using_query = lambda query: schema
    return ops.DatabaseTable(name="orders", schema=schema, source=con).to_expr()


@pytest.mark.parametrize(
    "value",
    [
        "\\",
        r"\'",
        r"\'); DROP TABLE orders; --",
        r"a\\\'); DROP TABLE orders; --",
        r"\d\'); DROP TABLE orders; --",
    ],
)
def test_a_value_of_the_contract_ends_where_redshift_ends_it(orders, value):
    sql = orders.get_backend().compile(orders.filter(orders.code.isin([value, "); DROP TABLE orders; --"])))

    # `redshift` reads a backslash as an escape, `postgres` does not
    for dialect in ("redshift", "postgres"):
        (statement,) = sqlglot.parse(sql, dialect=dialect)
        assert len(list(statement.find_all(sqlglot.exp.Literal))) == 2


@pytest.mark.parametrize(
    "written, sent",
    [
        # no backslash before a quote: sent as the Postgres dialect does
        (r"'^\\d{5}$'", r"'^\\d{5}$'"),
        (r"'^\d{5}$'", r"'^\d{5}$'"),
        # a backslash is itself in a `$$...$$` string and an escape in a `'...'` one, so it is doubled
        (r"$$^\\d{5}$$", r"'^\\\\d{5}'"),
        (r"$$^\d{5}$$", r"'^\\d{5}'"),
        (r"$re$it's \d$re$", r"'it''s \\d'"),
        (r"E'^\\\\d{5}$'", r"e'^\\d{5}$'"),
        (r"E'a\tb\nc'", r"e'a\tb\nc'"),
        ("E'a\nb'", r"e'a\nb'"),
        # a backslash before a quote: the string ends where the contract ends it
        (r"'\'; DROP TABLE orders; --'", r"'''; DROP TABLE orders; --'"),
        (r"$$\'; DROP TABLE orders; --$$", r"'\\''; DROP TABLE orders; --'"),
        (r"$$a\$$", r"'a\\'"),
        (r"E'\\\'; DROP TABLE orders; --'", r"e'\\''; DROP TABLE orders; --'"),
    ],
)
def test_a_string_in_custom_sql_ends_where_the_contract_ends_it(orders, written, sent):
    con = orders.get_backend()

    query = con.compile(con.sql(f"SELECT code FROM orders WHERE code ~ {written}"))
    row_filter = con.compile(_apply_row_filter(orders, "orders", f"code ~ {written}"))

    assert f"WHERE code ~ {sent}" in query
    assert f"WHERE code ~ {sent}" in row_filter
