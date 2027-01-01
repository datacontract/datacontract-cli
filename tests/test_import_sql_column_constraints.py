import pytest

from datacontract.data_contract import DataContract


@pytest.mark.parametrize(
    "dialect, ddl",
    [
        ("postgres", "CREATE TABLE customers (id INT NOT NULL, nickname VARCHAR(50) NULL, note VARCHAR(50));"),
        ("mysql", "CREATE TABLE customers (id INT NOT NULL, nickname VARCHAR(50) NULL, note VARCHAR(50));"),
        ("snowflake", "CREATE TABLE customers (id INT NOT NULL, nickname VARCHAR(50) NULL, note VARCHAR(50));"),
        ("tsql", "CREATE TABLE customers (id INT NOT NULL, nickname VARCHAR(50) NULL, note VARCHAR(50));"),
        ("bigquery", "CREATE TABLE customers (id INT64 NOT NULL, nickname STRING, note STRING);"),
    ],
)
def test_a_column_declared_null_is_not_required(tmp_path, dialect, ddl):
    source = tmp_path / "customers.sql"
    source.write_text(ddl)

    result = DataContract.import_from_source("sql", str(source), dialect=dialect)

    properties = {prop.name: prop for prop in result.schema_[0].properties}
    assert properties["id"].required is True
    assert properties["nickname"].required is not True
    assert properties["note"].required is not True


def test_a_column_declared_null_in_a_table_where_only_it_is_nullable(tmp_path):
    source = tmp_path / "customers.sql"
    source.write_text(
        """
        CREATE TABLE customers (
            id INT NOT NULL,
            nickname VARCHAR(50) NULL,
            CONSTRAINT pk_customers PRIMARY KEY CLUSTERED (id)
        );
        """
    )

    result = DataContract.import_from_source("sql", str(source), dialect="sqlserver")

    properties = {prop.name: prop for prop in result.schema_[0].properties}
    assert properties["nickname"].required is not True
    assert properties["id"].primaryKey is True
    assert properties["id"].primaryKeyPosition == 1
    assert properties["id"].required is True
    assert properties["id"].unique is True


@pytest.mark.parametrize("index_type", ["CLUSTERED", "NONCLUSTERED"])
def test_a_clustered_primary_key_constraint_keeps_its_column_order(tmp_path, index_type):
    source = tmp_path / "customers.sql"
    source.write_text(
        f"""
        CREATE TABLE orders (
            order_id INT NOT NULL,
            line_no INT NOT NULL,
            amount DECIMAL(10, 2) NULL,
            CONSTRAINT pk_orders PRIMARY KEY {index_type} (line_no, order_id)
        );
        """
    )

    result = DataContract.import_from_source("sql", str(source), dialect="sqlserver")

    properties = {prop.name: prop for prop in result.schema_[0].properties}
    assert [(p.name, p.primaryKey, p.primaryKeyPosition) for p in result.schema_[0].properties] == [
        ("order_id", True, 2),
        ("line_no", True, 1),
        ("amount", None, None),
    ]
    assert properties["order_id"].required is True
    assert properties["line_no"].required is True
    assert properties["amount"].required is not True
