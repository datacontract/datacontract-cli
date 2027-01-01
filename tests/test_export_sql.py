import logging

import pytest
import sqlglot
from open_data_contract_standard.model import CustomProperty, SchemaObject, SchemaProperty
from sqlglot import exp
from typer.testing import CliRunner

from datacontract.cli import app
from datacontract.data_contract import DataContract
from datacontract.export.sql_exporter import _to_sql_table, _to_sql_table_valued_function, _to_sql_view
from datacontract.export.sql_identifier import sql_type, sqlglot_dialect

# logging.basicConfig(level=logging.DEBUG, force=True)


def test_cli():
    runner = CliRunner()
    result = runner.invoke(app, ["export", "sql", "./fixtures/postgres-export/datacontract.yaml"])
    assert result.exit_code == 0


def test_to_sql_ddl_postgres():
    actual = DataContract(data_contract_file="fixtures/postgres-export/datacontract.yaml").export("sql")
    expected = """
-- Data Contract: postgres
-- SQL Dialect: postgres
CREATE TABLE my_table (
  field_one text not null,
  field_two integer,
  field_three timestamptz
);
""".strip()
    assert actual == expected


def test_to_sql_ddl_snowflake():
    actual = DataContract(data_contract_file="fixtures/snowflake/datacontract.yaml").export("sql")
    expected = """
-- Data Contract: urn:datacontract:checkout:snowflake_orders_pii_v2
-- SQL Dialect: snowflake
CREATE TABLE orders (
  ORDER_ID TEXT not null COMMENT 'An internal ID that identifies an order in the online shop.',
  ORDER_TIMESTAMP TIMESTAMP_TZ not null COMMENT 'The business timestamp in UTC when the order was successfully registered in the source system and the payment was successful.',
  ORDER_TOTAL NUMBER not null COMMENT 'Total amount the smallest monetary unit (e.g., cents).',
  CUSTOMER_ID TEXT COMMENT 'Unique identifier for the customer.',
  CUSTOMER_EMAIL_ADDRESS TEXT not null COMMENT 'The email address, as entered by the customer. The email address was not verified.',
  PROCESSING_TIMESTAMP TIMESTAMP_LTZ not null COMMENT 'The processing timestamp in the current session’s time zone.'
) COMMENT='One record per order. Includes cancelled and deleted orders.';
CREATE TABLE line_items (
  LINE_ITEM_ID TEXT not null COMMENT 'Primary key of the lines_item_id table',
  ORDER_ID TEXT COMMENT 'An internal ID that identifies an order in the online shop.',
  SKU TEXT COMMENT 'The purchased article number'
) COMMENT='A single article that is part of an order.';
""".strip()
    assert actual == expected


def test_to_sql_ddl_snowflake_escapes_quotes_in_comments():
    """Apostrophes and backslashes in descriptions must not break the single-quoted COMMENT literals."""
    actual = DataContract(
        data_contract_str="""
apiVersion: v3.1.0
kind: DataContract
id: snowflake-escaping
name: Snowflake Escaping
version: 1.0.0
status: active
schema:
- name: extracts
  description: The extractor's table, stored under C:\\data.
  properties:
  - name: amount
    logicalType: number
    description: The extractor's amount.
"""
    ).export("sql", sql_server_type="snowflake")
    expected = """
-- Data Contract: snowflake-escaping
-- SQL Dialect: snowflake
CREATE TABLE extracts (
  amount NUMBER COMMENT 'The extractor''s amount.'
) COMMENT='The extractor''s table, stored under C:\\\\data.';
""".strip()
    assert actual == expected


def test_to_sql_ddl_mysql_comments():
    actual = DataContract(
        data_contract_str="""
apiVersion: v3.1.0
kind: DataContract
id: mysql-comments
name: MySQL Comments
version: 1.0.0
status: active
schema:
- name: orders
  description: The shop's orders.
  properties:
  - name: order_id
    logicalType: integer
    description: Unique identifier of the order.
"""
    ).export("sql", sql_server_type="mysql")
    expected = """
-- Data Contract: mysql-comments
-- SQL Dialect: mysql
CREATE TABLE `orders` (
  `order_id` int COMMENT 'Unique identifier of the order.'
) COMMENT='The shop''s orders.';
""".strip()
    assert actual == expected


def test_to_sql_ddl_mysql_foreign_keys():
    actual = DataContract(
        data_contract_str="""
apiVersion: v3.1.0
kind: DataContract
id: mysql-foreign-keys
name: MySQL Foreign Keys
version: 1.0.0
status: active
schema:
- name: order_lines
  relationships:
  - from: [order_lines.order_id, order_lines.line_no]
    to: [shipments.order_id, shipments.line_no]
  properties:
  - name: order_id
    logicalType: integer
    relationships:
    - to: orders.id
  - name: line_no
    logicalType: integer
    relationships:
    - to: open_shipments.line_no
- name: orders
  properties:
  - name: id
    physicalName: order_id
    logicalType: integer
    primaryKey: true
- name: shipments
  properties:
  - name: order_id
    logicalType: integer
    primaryKey: true
    primaryKeyPosition: 1
  - name: line_no
    logicalType: integer
    primaryKey: true
    primaryKeyPosition: 2
- name: open_shipments
  physicalType: view
  properties:
  - name: line_no
    logicalType: integer
    transformSourceObjects: [shipments.line_no]
"""
    ).export("sql", sql_server_type="mysql")
    expected = """
-- Data Contract: mysql-foreign-keys
-- SQL Dialect: mysql
CREATE TABLE `order_lines` (
  `order_id` int,
  `line_no` int
);
CREATE TABLE `orders` (
  `order_id` int primary key
);
CREATE TABLE `shipments` (
  `order_id` int,
  `line_no` int,
  CONSTRAINT pk_shipments PRIMARY KEY (`order_id`, `line_no`)
);
CREATE OR REPLACE VIEW `open_shipments` AS
SELECT
  `line_no`
FROM shipments;
ALTER TABLE `order_lines` ADD FOREIGN KEY (`order_id`, `line_no`) REFERENCES `shipments` (`order_id`, `line_no`);
ALTER TABLE `order_lines` ADD FOREIGN KEY (`order_id`) REFERENCES `orders` (`order_id`);
""".strip()
    assert actual == expected


def test_to_sql_ddl_postgres_foreign_keys(caplog):
    actual = DataContract(
        data_contract_str="""
apiVersion: v3.1.0
kind: DataContract
id: postgres-foreign-keys
name: Postgres Foreign Keys
version: 1.0.0
status: active
schema:
- name: order_lines
  properties:
  - name: order_id
    logicalType: integer
    relationships:
    - to: orders.id
  - name: order_status
    logicalType: string
    relationships:
    - to: orders.status
- name: orders
  properties:
  - name: id
    logicalType: integer
    primaryKey: true
  - name: status
    logicalType: string
"""
    ).export("sql", sql_server_type="postgres")
    expected = """
-- Data Contract: postgres-foreign-keys
-- SQL Dialect: postgres
CREATE TABLE order_lines (
  order_id integer,
  order_status text
);
CREATE TABLE orders (
  id integer primary key,
  status text
);
ALTER TABLE order_lines ADD FOREIGN KEY (order_id) REFERENCES orders (id);
""".strip()
    assert actual == expected
    assert "order_lines (order_status) to orders (status) is not exported" in caplog.text


def test_to_sql_ddl_mysql_quotes_reserved_words():
    actual = DataContract(
        data_contract_str="""
apiVersion: v3.1.0
kind: DataContract
id: mysql-reserved
name: MySQL Reserved Words
version: 1.0.0
status: active
schema:
- name: order
  properties:
  - name: key
    logicalType: integer
    primaryKey: true
    primaryKeyPosition: 1
  - name: group
    logicalType: integer
    primaryKey: true
    primaryKeyPosition: 2
- name: window
  physicalType: view
  properties:
  - name: rank
    logicalType: integer
    transformSourceObjects: [orders.rank]
"""
    ).export("sql", sql_server_type="mysql")
    expected = """
-- Data Contract: mysql-reserved
-- SQL Dialect: mysql
CREATE TABLE `order` (
  `key` int,
  `group` int,
  CONSTRAINT pk_order PRIMARY KEY (`key`, `group`)
);
CREATE OR REPLACE VIEW `window` AS
SELECT
  `rank`
FROM orders;
""".strip()
    assert actual == expected


def test_to_sql_ddl_mysql_truncates_long_comments():
    actual = DataContract(
        data_contract_str=f"""
apiVersion: v3.1.0
kind: DataContract
id: mysql-long-comments
name: MySQL Long Comments
version: 1.0.0
status: active
schema:
- name: orders
  description: {"t" * 3000}
  properties:
  - name: order_id
    logicalType: integer
    description: {"c" * 2000}
"""
    ).export("sql", sql_server_type="mysql")
    column_comment = "c" * 1000 + "... (1000 chars omitted)"
    table_comment = "t" * 2024 + "... (976 chars omitted)"
    assert f"`order_id` int COMMENT '{column_comment}'" in actual
    assert f") COMMENT='{table_comment}';" in actual
    assert len(column_comment) <= 1024
    assert len(table_comment) <= 2048


def test_to_sql_ddl_databricks_unity_catalog():
    actual = DataContract(data_contract_file="fixtures/databricks-sql/datacontract.yaml").export("sql")
    expected = """
-- Data Contract: urn:datacontract:checkout:orders-latest
-- SQL Dialect: databricks
CREATE OR REPLACE TABLE datacontract_test_2.orders_latest.orders (
  order_id STRING not null COMMENT "An internal ID that identifies an order in the online shop.",
  order_timestamp TIMESTAMP not null COMMENT "The business timestamp in UTC when the order was successfully registered in the source system and the payment was successful.",
  order_total BIGINT not null COMMENT "Total amount the smallest monetary unit (e.g., cents).",
  customer_id STRING COMMENT "Unique identifier for the customer.",
  customer_email_address STRING not null COMMENT "The email address, as entered by the customer. The email address was not verified.",
  discounts ARRAY<STRUCT<discount_code:STRING,discount_amount:BIGINT>> COMMENT "This is an array of records"
) COMMENT "One record per order. Includes cancelled and deleted orders.";
CREATE OR REPLACE TABLE datacontract_test_2.orders_latest.line_items (
  lines_item_id STRING not null COMMENT "Primary key of the lines_item_id table",
  order_id STRING COMMENT "An internal ID that identifies an order in the online shop.",
  sku STRING COMMENT "The purchased article number"
) COMMENT "A single article that is part of an order.";
""".strip()
    assert actual == expected


def test_to_sql_ddl_physical_name():
    actual = DataContract(data_contract_file="fixtures/postgres-export-physical-name/datacontract.yaml").export("sql")
    expected = """
-- Data Contract: postgres-physical-name
-- SQL Dialect: postgres
CREATE TABLE my_table (
  FIELD_ONE text not null,
  FIELD_TWO integer,
  field_three timestamptz
);
""".strip()
    assert actual == expected


def test_to_sql_ddl_composite_primary_key():
    """Composite PKs should generate a table-level CONSTRAINT, not inline per-column primary key.

    Fixture (ODCS) has: order_id at primaryKeyPosition 2, product_id at position 1, note with no position.
    The constraint should list columns ordered by primaryKeyPosition (nulls last).
    """
    actual = DataContract(data_contract_file="fixtures/composite-pk-export/datacontract.yaml").export("sql")
    expected = """
-- Data Contract: composite-pk-test
-- SQL Dialect: postgres
CREATE TABLE orders (
  order_id integer not null,
  product_id integer not null,
  quantity integer,
  created_at timestamptz,
  note text,
  CONSTRAINT pk_orders PRIMARY KEY (product_id, order_id, note)
);
""".strip()
    assert actual == expected


def test_to_sql_ddl_single_primary_key():
    """Single PK should use inline primary key modifier (not a table-level CONSTRAINT)."""
    actual = DataContract(data_contract_file="fixtures/single-pk-export/datacontract.yaml").export("sql")
    expected = """
-- Data Contract: single-pk-test
-- SQL Dialect: postgres
CREATE TABLE users (
  user_id integer not null primary key,
  username text not null,
  email text
);
""".strip()
    assert actual == expected
    assert "CONSTRAINT pk_" not in actual


def test_to_sql_ddl_databricks_unity_catalog_staging():
    actual = DataContract(data_contract_file="fixtures/databricks-sql/datacontract.yaml").export(
        "sql", server="staging"
    )
    expected = """
-- Data Contract: urn:datacontract:checkout:orders-latest
-- SQL Dialect: databricks
CREATE OR REPLACE TABLE datacontract_staging.orders_latest.orders (
  order_id STRING not null COMMENT "An internal ID that identifies an order in the online shop.",
  order_timestamp TIMESTAMP not null COMMENT "The business timestamp in UTC when the order was successfully registered in the source system and the payment was successful.",
  order_total BIGINT not null COMMENT "Total amount the smallest monetary unit (e.g., cents).",
  customer_id STRING COMMENT "Unique identifier for the customer.",
  customer_email_address STRING not null COMMENT "The email address, as entered by the customer. The email address was not verified.",
  discounts ARRAY<STRUCT<discount_code:STRING,discount_amount:BIGINT>> COMMENT "This is an array of records"
) COMMENT "One record per order. Includes cancelled and deleted orders.";
CREATE OR REPLACE TABLE datacontract_staging.orders_latest.line_items (
  lines_item_id STRING not null COMMENT "Primary key of the lines_item_id table",
  order_id STRING COMMENT "An internal ID that identifies an order in the online shop.",
  sku STRING COMMENT "The purchased article number"
) COMMENT "A single article that is part of an order.";
""".strip()
    assert actual == expected


VIEW_CONTRACT = """
apiVersion: v3.1.0
kind: DataContract
id: orders-view
name: orders-view
version: 1.0.0
status: active
schema:
  - name: orders_enriched
    physicalType: view
    description: One row per order with the customer's name.
    properties:
      - name: order_id
        logicalType: string
        required: true
        primaryKey: true
        description: Unique identifier of the order.
        transformSourceObjects:
          - bronze.orders.order_id
      - name: customer_id
        logicalType: string
        transformSourceObjects:
          - bronze.orders
      - name: customer_name
        logicalType: string
        transformSourceObjects:
          - bronze.orders
"""


def test_to_sql_ddl_view_postgres():
    actual = DataContract(data_contract_str=VIEW_CONTRACT).export("sql", sql_server_type="postgres")
    expected = """
-- Data Contract: orders-view
-- SQL Dialect: postgres
CREATE OR REPLACE VIEW orders_enriched AS
SELECT
  order_id,
  customer_id,
  customer_name
FROM bronze.orders;
""".strip()
    assert actual == expected


def test_to_sql_ddl_view_snowflake():
    actual = DataContract(data_contract_str=VIEW_CONTRACT).export("sql", sql_server_type="snowflake")
    expected = """
-- Data Contract: orders-view
-- SQL Dialect: snowflake
CREATE OR REPLACE VIEW orders_enriched (
  order_id COMMENT 'Unique identifier of the order.',
  customer_id,
  customer_name
) COMMENT='One row per order with the customer''s name.' AS
SELECT
  order_id,
  customer_id,
  customer_name
FROM bronze.orders;
""".strip()
    assert actual == expected


def test_to_sql_ddl_view_several_sources_is_a_draft():
    contract = """
apiVersion: v3.1.0
kind: DataContract
id: orders-view
name: orders-view
version: 1.0.0
status: active
schema:
  - name: orders_enriched
    physicalType: view
    properties:
      - name: order_id
        logicalType: string
        transformSourceObjects: [bronze.orders]
      - name: customer_name
        logicalType: string
        transformSourceObjects: [bronze.customers]
"""
    actual = DataContract(data_contract_str=contract).export("sql", sql_server_type="postgres")
    assert actual.endswith(
        "SELECT\n  orders.order_id,\n  customers.customer_name\n"
        "FROM bronze.orders orders\nJOIN bronze.customers customers ON <TODO: join condition>;"
    )


def test_to_sql_ddl_view_without_sources_is_a_draft():
    contract = """
apiVersion: v3.1.0
kind: DataContract
id: orders-view
name: orders-view
version: 1.0.0
status: active
schema:
  - name: orders_enriched
    physicalType: view
    properties:
      - name: order_id
        logicalType: string
"""
    actual = DataContract(data_contract_str=contract).export("sql", sql_server_type="postgres")
    assert actual.endswith("FROM <TODO: source object>;")


def test_to_sql_ddl_view_sqlserver_is_its_own_batch():
    contract = """
apiVersion: v3.1.0
kind: DataContract
id: orders
name: orders
version: 1.0.0
status: active
schema:
  - name: orders
    properties:
      - name: order_id
        logicalType: string
  - name: orders_v
    physicalType: view
    properties:
      - name: order_id
        logicalType: string
        transformSourceObjects:
          - orders
"""
    actual = DataContract(data_contract_str=contract).export("sql", sql_server_type="sqlserver")
    expected = """
-- Data Contract: orders
-- SQL Dialect: sqlserver
CREATE TABLE orders (
  order_id varchar
);
GO
CREATE OR ALTER VIEW orders_v AS
SELECT
  order_id
FROM orders;
GO
""".strip()
    assert actual == expected


TABLE_VALUED_FUNCTION_CONTRACT = """
apiVersion: v3.1.0
kind: DataContract
id: orders-function
name: orders-function
version: 1.0.0
status: active
schema:
  - name: orders_in_window
    physicalType: table_valued_function
    customProperties:
      - property: arguments
        value:
          - name: start_ts
            physicalType: TIMESTAMP
    properties:
      - name: order_id
        logicalType: string
      - name: created
        logicalType: timestamp
"""


def test_to_sql_ddl_table_valued_function_bigquery():
    actual = DataContract(data_contract_str=TABLE_VALUED_FUNCTION_CONTRACT).export("sql", sql_server_type="bigquery")
    expected = """
-- Data Contract: orders-function
-- SQL Dialect: bigquery
CREATE OR REPLACE TABLE FUNCTION orders_in_window(start_ts TIMESTAMP)
RETURNS TABLE<order_id STRING, created TIMESTAMP>
AS (
  <TODO: function body>
);
""".strip()
    assert actual == expected


def test_to_sql_ddl_table_valued_function_is_left_out_for_other_dialects():
    actual = DataContract(data_contract_str=TABLE_VALUED_FUNCTION_CONTRACT).export("sql", sql_server_type="postgres")

    assert "-- orders_in_window is a BigQuery table function and is not exported for postgres" in actual
    assert "CREATE" not in actual


def test_to_sql_ddl_table_valued_function_warns_to_replace_the_todo(caplog):
    with caplog.at_level(logging.WARNING):
        DataContract(data_contract_str=TABLE_VALUED_FUNCTION_CONTRACT).export("sql", sql_server_type="bigquery")

    assert "Please replace the TODO in the exported SQL" in caplog.text


SQL_EXPORT_DIALECTS = [
    "snowflake",
    "postgres",
    "mysql",
    "databricks",
    "sqlserver",
    "bigquery",
    "trino",
    "oracle",
    "clickhouse",
]


def _parse_export(sql: str, server_type: str) -> list[exp.Expression]:
    return sqlglot.parse(sql, dialect=sqlglot_dialect(server_type))


def _identifiers(statements: list[exp.Expression]) -> set[str]:
    return {identifier.this for statement in statements for identifier in statement.find_all(exp.Identifier)}


@pytest.mark.parametrize("server_type", SQL_EXPORT_DIALECTS)
def test_to_sql_ddl_contains_untrusted_names_in_identifiers(server_type):
    table_name = 'orders"`]); DROP TABLE audit; --'
    column_name = 'value"`] integer); DROP TABLE audit; --'
    model = SchemaObject(
        name=table_name,
        properties=[
            SchemaProperty(
                name=column_name,
                logicalType="string",
                primaryKey=True,
                primaryKeyPosition=1,
            ),
            SchemaProperty(name="tenant_id", logicalType="string", primaryKey=True, primaryKeyPosition=2),
        ],
    )

    statements = _parse_export(_to_sql_table(table_name, model, server_type), server_type)

    assert len(statements) == 1
    assert all(statement.find(exp.Drop) is None for statement in statements)
    assert {table_name, column_name} <= _identifiers(statements)


def test_to_sql_view_contains_untrusted_source_in_identifier():
    source_name = 'orders"`]; DROP TABLE audit; --'
    model = SchemaObject(
        name="orders_view",
        physicalType="view",
        properties=[
            SchemaProperty(
                name="order_id",
                logicalType="string",
                transformSourceObjects=[f"bronze.{source_name}.order_id"],
            )
        ],
    )

    statements = _parse_export(_to_sql_view(model.name, model, "postgres"), "postgres")

    assert len(statements) == 1
    assert statements[0].find(exp.Drop) is None
    assert source_name in _identifiers(statements)


@pytest.mark.parametrize("server_type", ["databricks", "bigquery", "clickhouse"])
def test_to_sql_ddl_contains_nested_names_in_identifiers(server_type):
    nested_name = 'nested"`]; DROP TABLE audit; --'
    model = SchemaObject(
        name="events",
        properties=[
            SchemaProperty(
                name="payload",
                logicalType="object",
                properties=[SchemaProperty(name=nested_name, logicalType="string")],
            )
        ],
    )

    statements = _parse_export(_to_sql_table(model.name, model, server_type), server_type)

    assert len(statements) == 1
    assert statements[0].find(exp.Drop) is None
    assert nested_name in _identifiers(statements)


@pytest.mark.parametrize("physical_type", ["table", "view"])
def test_databricks_comments_with_backslashes_stay_in_their_string(physical_type):
    table_description = "Orders table \\\"; SELECT 'DCLI_BENIGN_MARKER' AS marker; --"
    column_description = "Stored under C:\\"
    model = SchemaObject(
        name="orders",
        physicalType=physical_type,
        description=table_description,
        properties=[
            SchemaProperty(
                name="order_id",
                logicalType="string",
                description=column_description,
                transformSourceObjects=["bronze.orders.order_id"],
            )
        ],
    )

    statements = _parse_export(_to_sql_table(model.name, model, "databricks"), "databricks")

    assert len(statements) == 1
    comments = {literal.this for literal in statements[0].find_all(exp.Literal) if literal.is_string}
    assert comments == {table_description, column_description}


def test_a_backslash_in_a_clickhouse_name_does_not_end_the_quoted_name():
    table_name = "orders\\"
    column_name = "order_id\\"
    model = SchemaObject(
        name=table_name,
        properties=[
            SchemaProperty(name=column_name, logicalType="string", primaryKey=True),
            SchemaProperty(name="x; DROP TABLE audit; --", logicalType="string"),
        ],
    )

    statements = _parse_export(_to_sql_table(table_name, model, "clickhouse"), "clickhouse")

    assert len(statements) == 1
    assert statements[0].find(exp.Drop) is None
    assert {table_name, column_name} <= _identifiers(statements)


def test_a_backslash_in_a_bigquery_name_is_escaped():
    # Older sqlglot versions read a backslash in a BigQuery name as text, so the SQL is compared as written.
    model = SchemaObject(name="orders\\", properties=[SchemaProperty(name="order_id\\", logicalType="string")])

    assert _to_sql_table(model.name, model, "bigquery") == "CREATE TABLE `orders\\\\` (\n  `order_id\\\\` STRING\n);\n"


def test_to_sql_table_function_contains_untrusted_names_in_identifiers():
    function_name = 'orders"`]; DROP TABLE audit; --'
    argument_name = 'start"`]); DROP TABLE audit; --'
    column_name = 'result"`]>; DROP TABLE audit; --'
    model = SchemaObject(
        name=function_name,
        physicalType="table_valued_function",
        customProperties=[
            CustomProperty(property="arguments", value=[{"name": argument_name, "physicalType": "TIMESTAMP"}])
        ],
        properties=[SchemaProperty(name=column_name, logicalType="string")],
    )
    sql = _to_sql_table_valued_function(function_name, model, "bigquery").replace(
        "<TODO: function body>", "SELECT 'value' AS result"
    )

    statements = _parse_export(sql, "bigquery")

    assert len(statements) == 1
    assert statements[0].find(exp.Drop) is None
    assert {function_name, argument_name, column_name} <= _identifiers(statements)


def test_unexported_table_function_name_stays_in_comment():
    model = SchemaObject(name="orders", physicalType="table_valued_function")

    sql = _to_sql_table_valued_function("orders\nDROP TABLE audit;", model, "postgres")

    assert sql.splitlines() == [
        "-- orders DROP TABLE audit; is a BigQuery table function and is not exported for postgres"
    ]


# BigQuery maps every physicalType and refuses the ones it does not know.
_DIALECTS = ["snowflake", "databricks", "postgres", "mysql", "sqlserver", "oracle", "trino", "clickhouse"]


@pytest.mark.parametrize("server_type", _DIALECTS)
@pytest.mark.parametrize(
    "physical_type",
    [
        "int); DROP TABLE t; --",
        "int) DROP TABLE t CREATE TABLE u (a int",
        "int -- x",
        "int /* x */",
        "int DEFAULT 'x",
        ";",
        "text, dcli_benign_marker_column text DEFAULT ('DCLI_BENIGN_MARKER')",
        "boolean DEFAULT 1 < 2, dcli_benign_marker_column boolean DEFAULT 2 > 1",
    ],
)
def test_a_physical_type_that_ends_the_column_definition_is_refused(server_type, physical_type):
    model = SchemaObject(name="t", properties=[SchemaProperty(name="a", physicalType=physical_type)])

    with pytest.raises(ValueError, match="cannot be written as a"):
        _to_sql_table("t", model, server_type)


@pytest.mark.parametrize(
    "server_type, physical_type",
    [
        ("bigquery", "NUMERIC(10), dcli_benign_marker_column STRING"),
        # A ClickHouse default can read another column, so `map < 1` compares it, and the comma ends the column.
        ("clickhouse", "UInt8 DEFAULT map < 1, dcli_benign_marker_column UInt8 DEFAULT 2 > 1"),
    ],
)
def test_a_physical_type_that_starts_another_column_is_refused(server_type, physical_type):
    model = SchemaObject(name="t", properties=[SchemaProperty(name="a", physicalType=physical_type)])

    with pytest.raises(ValueError, match="cannot be written as a"):
        _to_sql_table("t", model, server_type)


@pytest.mark.parametrize(
    "server_type, physical_type",
    [(server_type, physical_type) for server_type in _DIALECTS for physical_type in ("decimal(10, 2)", "varchar(255)")]
    + [
        ("postgres", "TIMESTAMP(6) WITH TIME ZONE"),
        ("oracle", "TIMESTAMP(6) WITH TIME ZONE"),
        ("clickhouse", "Enum8('a' = 1, 'b' = 2)"),
    ],
)
def test_a_physical_type_with_arguments_is_still_written(server_type, physical_type):
    model = SchemaObject(name="t", properties=[SchemaProperty(name="a", physicalType=physical_type, required=True)])

    assert "CREATE" in _to_sql_table("t", model, server_type)


@pytest.mark.parametrize(
    "server_type, physical_type",
    [
        ("postgres", "text DEFAULT (pg_read_file('/etc/hostname'))"),
        ("postgres", "int CHECK (a > 0)"),
        ("postgres", "int REFERENCES other (id)"),
        ("mysql", "text GENERATED ALWAYS AS (upper(b)) STORED"),
        ("sqlserver", "int IDENTITY(1, 1)"),
        ("clickhouse", "String DEFAULT file('/etc/hostname')"),
        ("clickhouse", "String MATERIALIZED file('/etc/hostname')"),
        ("clickhouse", "String ALIAS file('/etc/hostname')"),
        ("postgres", "bit varying(10) DEFAULT current_user"),
        ("oracle", "LONG RAW GENERATED ALWAYS AS IDENTITY"),
        ("clickhouse", "Object MATERIALIZED other"),
        ("postgres", "numeric(10)DEFAULT lo_unlink(16385)UNIQUE NULLS DISTINCT"),
    ],
)
def test_a_physical_type_that_adds_a_clause_to_the_column_is_refused(server_type, physical_type):
    """Only the type is the contract's to write: a default, a check or a generated value runs SQL on every insert."""
    model = SchemaObject(name="t", properties=[SchemaProperty(name="a", physicalType=physical_type)])

    with pytest.raises(ValueError, match="cannot be written as a"):
        _to_sql_table("t", model, server_type)


@pytest.mark.parametrize(
    "server_type, physical_type",
    [
        ("postgres", "public.geometry(Point, 4326)"),
        ("postgres", "citext"),
        ("sqlserver", "[dbo].[MyType]"),
        ("oracle", "MDSYS.SDO_GEOMETRY"),
        ("oracle", "INTERVAL DAY(2) TO SECOND(6)"),
        ("mysql", "VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin"),
        ("mysql", "int(10) unsigned zerofill"),
        ("databricks", "STRUCT<a: INT NOT NULL COMMENT 'b'>"),
        ("mysql", "POINT"),
        ("postgres", "vector(1536)"),
        ("postgres", "bit varying(10)"),
        ("oracle", "LONG RAW"),
    ],
)
def test_a_user_defined_type_or_one_with_attributes_of_its_values_is_written_as_is(server_type, physical_type):
    assert sql_type(physical_type, server_type) == physical_type


@pytest.mark.parametrize(
    "server_type, physical_type",
    [
        ("oracle", "NUMBER DEFAULT '\n/\nDROP TABLE canary\n/\n'"),
        ("postgres", "int \\! touch /tmp/pwned"),
        ("snowflake", "VARCHAR\u037e DROP TABLE canary"),
        ("snowflake", "$$x$$"),
    ],
)
def test_a_physical_type_a_sql_client_could_act_on_is_refused(server_type, physical_type):
    model = SchemaObject(name="t", properties=[SchemaProperty(name="a", physicalType=physical_type)])

    with pytest.raises(ValueError, match="cannot be written as a"):
        _to_sql_table("t", model, server_type)


@pytest.mark.parametrize(
    "server_type, physical_type",
    [("mysql", "enum('it\\'s', 'b')"), ("oracle", "NUMBER(*,0)")],
)
def test_a_physical_type_with_quoted_text_or_a_star_is_written_as_is(server_type, physical_type):
    model = SchemaObject(name="t", properties=[SchemaProperty(name="a", physicalType=physical_type, required=True)])

    assert physical_type in _to_sql_table("t", model, server_type)


@pytest.mark.parametrize(
    "server_type, physical_type",
    [
        ("databricks", "MAP<STRING, ARRAY<DECIMAL(10, 2)>>"),
        ("bigquery", "STRUCT<a INT64, b ARRAY<STRUCT<c STRING, d NUMERIC(38, 0)>>>"),
        ("mysql", "ENUM('a,b', 'c')"),
    ],
)
def test_a_physical_type_with_commas_in_brackets_is_written_as_is(server_type, physical_type):
    assert sql_type(physical_type, server_type) == physical_type


def test_a_name_with_a_line_break_is_refused():
    model = SchemaObject(name="t", properties=[SchemaProperty(name="a\n/\nDROP TABLE canary\n/", logicalType="string")])

    with pytest.raises(ValueError, match="control character"):
        _to_sql_table("t", model, "oracle")


def test_a_server_type_without_a_sql_dialect_is_still_exported():
    model = SchemaObject(name="my orders", properties=[SchemaProperty(name="a", logicalType="string")])

    assert 'CREATE TABLE "my orders"' in _to_sql_table("my orders", model, "local")


def test_a_property_without_a_type_is_still_exported():
    model = SchemaObject(name="t", properties=[SchemaProperty(name="a")])

    assert "CREATE TABLE t" in _to_sql_table("t", model, "oracle")
