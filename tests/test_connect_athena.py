"""Unit tests for how connect_ibis builds the Athena connection.

These do not hit Athena or AWS: ``ibis.athena.connect`` is patched, and we
assert which connection kwargs the dispatch passes for a given server block and
set of env vars, and what the connection's compiler can compile.
"""

from unittest.mock import patch

import ibis
import pytest
from open_data_contract_standard.model import OpenDataContractStandard, SchemaObject, Server

from datacontract.engines.checks.check_spec import Hop
from datacontract.engines.ibis.connections.connect import connect_ibis
from datacontract.engines.ibis.ibis_check_execute import _item_duplicate_predicate, _row_predicate
from datacontract.model.exceptions import DataContractException
from datacontract.model.run import Run

ATHENA_ENV_VARS = [
    "DATACONTRACT_S3_REGION",
    "DATACONTRACT_S3_ACCESS_KEY_ID",
    "DATACONTRACT_S3_SECRET_ACCESS_KEY",
    "DATACONTRACT_S3_SESSION_TOKEN",
    "DATACONTRACT_ATHENA_CATALOG",
    "DATACONTRACT_ATHENA_SCHEMA",
    "DATACONTRACT_ATHENA_STAGING_DIR",
    "DATACONTRACT_ATHENA_REF",
]

STAGING_DIR = "s3://my-bucket/athena-results/"


@pytest.fixture
def env(monkeypatch):
    for name in ATHENA_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def _server(**kwargs):
    return Server(server="athena", type="athena", schema="my_database", stagingDir=STAGING_DIR, **kwargs)


def _connect(server):
    with patch("ibis.athena.connect") as connect:
        connect_ibis(Run.create_run(), None, server)
    return connect.call_args.kwargs


def test_region_comes_from_the_server_block(env):
    """regionName is documented as part of the servers block, so it must be used."""
    kwargs = _connect(_server(regionName="eu-central-1"))

    assert kwargs["region_name"] == "eu-central-1"


def test_environment_region_wins_over_the_server_block(env):
    env.setenv("DATACONTRACT_S3_REGION", "us-east-1")

    kwargs = _connect(_server(regionName="eu-central-1"))

    assert kwargs["region_name"] == "us-east-1"


def test_staging_dir_and_schema_are_passed(env):
    kwargs = _connect(_server(regionName="eu-central-1"))

    assert kwargs["s3_staging_dir"] == STAGING_DIR
    assert kwargs["schema_name"] == "my_database"


def test_catalog_comes_from_the_server_block(env):
    """catalog is documented as part of the servers block, so it must be used."""
    kwargs = _connect(_server(catalog="my_catalog"))

    assert kwargs["catalog_name"] == "my_catalog"


def test_catalog_is_omitted_when_not_set(env):
    """Without a catalog, pyathena's own `awsdatacatalog` default applies."""
    kwargs = _connect(_server())

    assert "catalog_name" not in kwargs


def test_credentials_come_from_the_s3_variables(env):
    env.setenv("DATACONTRACT_S3_ACCESS_KEY_ID", "AKIA_TEST")
    env.setenv("DATACONTRACT_S3_SECRET_ACCESS_KEY", "secret")
    env.setenv("DATACONTRACT_S3_SESSION_TOKEN", "token")

    kwargs = _connect(_server())

    assert kwargs["aws_access_key_id"] == "AKIA_TEST"
    assert kwargs["aws_secret_access_key"] == "secret"
    assert kwargs["aws_session_token"] == "token"


def test_missing_staging_dir_is_rejected(env):
    server = Server(server="athena", type="athena", schema="my_database")

    with pytest.raises(DataContractException) as exc_info:
        _connect(server)

    assert "staging directory is required" in exc_info.value.reason


def test_missing_schema_is_rejected(env):
    server = Server(server="athena", type="athena", stagingDir=STAGING_DIR)

    with pytest.raises(DataContractException) as exc_info:
        _connect(server)

    assert "Schema is required" in exc_info.value.reason


def test_env_variables_override_the_contract_server_details(env, monkeypatch):
    monkeypatch.setenv("DATACONTRACT_ATHENA_CATALOG", "env_catalog")
    monkeypatch.setenv("DATACONTRACT_ATHENA_SCHEMA", "env_schema")
    monkeypatch.setenv("DATACONTRACT_ATHENA_STAGING_DIR", "s3://env-bucket/results/")

    kwargs = _connect(_server(regionName="eu-central-1", catalog="contract_catalog"))

    assert kwargs["catalog_name"] == "env_catalog"
    assert kwargs["schema_name"] == "env_schema"
    assert kwargs["s3_staging_dir"] == "s3://env-bucket/results/"


def test_checks_on_array_items_compile_for_athena(env):
    with patch("ibis.athena.connect"):
        con = connect_ibis(Run.create_run(), None, _server())
    t = ibis.table({"items": "array<struct<sku: string>>"}, name="orders")
    columns = {"items": "items"}
    items_sku = ("items", Hop.ITEMS, "sku")

    missing = t.filter(_row_predicate(t, columns, items_sku, lambda sku: sku.isnull())).count()
    duplicated = t.filter(_item_duplicate_predicate(t, columns, items_sku, None)).count()

    assert "FILTER(" in con.compiler.to_sqlglot(missing).sql("athena")
    assert "TRANSFORM(" in con.compiler.to_sqlglot(duplicated).sql("athena")


class FakeCursor:
    def __init__(self, rows=(), description=None):
        self.rows, self.description = list(rows), description

    def fetchall(self):
        return self.rows

    def close(self):
        pass


def _connect_at_ref(env, ref, refs=None, snapshots=(), snapshot_columns=(("id", "integer"),), tables=("orders",)):
    """An unconnected ibis Athena backend.

    Only the orders table has the given tags and branches and snapshots.
    """
    from ibis.backends.athena import Backend

    env.setenv("DATACONTRACT_ATHENA_REF", ref)
    backend = Backend()
    backend.queries = []

    def raw_sql(query, **kwargs):
        backend.queries.append(query)
        if '"orders$refs"' in query:
            return FakeCursor([(snapshot_id,) for name, snapshot_id in (refs or {}).items() if f"'{name}'" in query])
        if '"orders$snapshots"' in query:
            return FakeCursor([(snapshot_id,) for snapshot_id in snapshots if f"= {snapshot_id}" in query])
        return FakeCursor(
            description=[(name, athena_type, None, None, None, None, None) for name, athena_type in snapshot_columns]
        )

    backend.raw_sql = raw_sql
    backend.table = lambda name, database=None: ibis.table({"id": "int32", "added_later": "string"}, name=name)
    contract = OpenDataContractStandard(
        apiVersion="v3.1.0",
        kind="DataContract",
        id="orders",
        version="1.0.0",
        status="active",
        schema=[SchemaObject(name=name) for name in tables],
    )
    with patch("ibis.athena.connect", return_value=backend):
        return connect_ibis(Run.create_run(), contract, _server())


@pytest.mark.parametrize("ref", ["v1", "audit"])
def test_ref_reads_a_table_at_the_snapshot_of_a_tag_or_branch(env, ref):
    con = _connect_at_ref(env, ref, refs={"v1": 42, "audit": 42})

    sql = ibis.to_sql(con.table("orders").count())

    assert '"orders" FOR VERSION AS OF 42' in sql


def test_ref_reads_a_table_at_a_snapshot_id(env):
    con = _connect_at_ref(env, "4358109269873137077", snapshots=[4358109269873137077])

    sql = ibis.to_sql(con.table("orders").count())

    assert '"orders" FOR VERSION AS OF 4358109269873137077' in sql


def test_a_tag_named_with_digits_wins_over_a_snapshot_id(env):
    con = _connect_at_ref(env, "7", refs={"7": 42}, snapshots=[7])

    assert '"orders" FOR VERSION AS OF 42' in ibis.to_sql(con.table("orders").count())


@pytest.mark.parametrize("ref", ["v2", "42"])
def test_an_unknown_ref_fails_with_the_table_and_the_ref(env, ref):
    con = _connect_at_ref(env, ref, refs={"v1": 7}, snapshots=[7])

    with pytest.raises(ValueError, match=f"'orders' has no tag, branch, or snapshot '{ref}'"):
        con.table("orders")


def test_ref_reads_the_columns_of_the_snapshot(env):
    con = _connect_at_ref(env, "v1", refs={"v1": 42}, snapshot_columns=[("id", "integer"), ("dropped_since", "bigint")])

    schema = con.table("orders").schema()

    assert dict(schema.items()) == {"id": ibis.dtype("int32"), "dropped_since": ibis.dtype("int64")}


def test_sql_quality_queries_read_the_contract_tables_at_the_ref(env):
    con = _connect_at_ref(env, "v1", refs={"v1": 42})

    con.raw_sql(
        "WITH recent AS (SELECT * FROM orders) SELECT COUNT(*) FROM recent JOIN customers USING (id) JOIN orders USING (id)"
    )

    query = con.queries[-1]
    assert query.count("orders FOR VERSION AS OF 42") == 2
    assert "customers FOR VERSION" not in query and "recent FOR VERSION" not in query


def test_sql_quality_queries_keep_a_same_named_table_of_another_database_current(env):
    con = _connect_at_ref(env, "v1", refs={"v1": 42})

    con.raw_sql(
        "SELECT COUNT(*) FROM orders JOIN archive_db.orders AS archived USING (id) "
        "JOIN my_database.orders AS qualified USING (id) JOIN other_catalog.my_database.orders AS elsewhere USING (id)"
    )

    query = con.queries[-1]
    assert "FROM orders FOR VERSION AS OF 42" in query
    assert "my_database.orders FOR VERSION AS OF 42 AS qualified" in query
    assert "archive_db.orders AS archived" in query and "other_catalog.my_database.orders AS elsewhere" in query
    assert not any("archive_db" in sent or "other_catalog" in sent for sent in con.queries[:-1])


def test_a_sql_quality_query_fails_when_another_contract_table_lacks_the_ref(env):
    con = _connect_at_ref(env, "v1", refs={"v1": 42}, tables=("orders", "customers"))

    with pytest.raises(
        ValueError, match="The SQL quality rule reads 'customers', which has no tag, branch, or snapshot 'v1'"
    ):
        con.raw_sql("SELECT COUNT(*) FROM orders JOIN customers USING (id)")
