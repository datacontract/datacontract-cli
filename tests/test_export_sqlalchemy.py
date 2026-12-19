import ast
from textwrap import dedent

import pytest
from open_data_contract_standard.model import Description, OpenDataContractStandard, SchemaObject, SchemaProperty

import datacontract.export.sqlalchemy_exporter as conv
from datacontract.data_contract import DataContract

INJECTED_IDENTIFIER = 'x:\n    pass\n__import__("os").system("id")\nclass y'


# These tests would be easier if AST nodes were comparable.
# Current string comparisons are very brittle.
def test_simple_model_export():
    schema = SchemaObject(
        name="Test", properties=[SchemaProperty(name="f", logicalType="string", primaryKey=True, primaryKeyPosition=1)]
    )
    ast_class = conv.generate_model_class("Test", schema)
    assert (
        ast.unparse(ast_class)
        == dedent(
            """
    class Test(Base):
        __tablename__ = 'Test'
        __table_args__ = {'comment': None, 'schema': None}
        f = Column(String(None), nullable=True, comment=None, primary_key=True)
    """
        ).strip()
    )


def test_simple_model_export_with_primary_key():
    schema = SchemaObject(
        name="Test", properties=[SchemaProperty(name="f", logicalType="string", primaryKey=True, primaryKeyPosition=1)]
    )
    ast_class = conv.generate_model_class("Test", schema)
    assert (
        ast.unparse(ast_class)
        == dedent(
            """
    class Test(Base):
        __tablename__ = 'Test'
        __table_args__ = {'comment': None, 'schema': None}
        f = Column(String(None), nullable=True, comment=None, primary_key=True)
    """
        ).strip()
    )


def test_array_model_export():
    schema = SchemaObject(
        name="Test",
        properties=[
            SchemaProperty(
                name="f",
                logicalType="array",
                items=SchemaProperty(name="item", logicalType="string", required=True),
            )
        ],
    )
    ast_class = conv.generate_model_class("Test", schema)
    assert (
        ast.unparse(ast_class)
        == dedent(
            """
        class Test(Base):
            __tablename__ = 'Test'
            __table_args__ = {'comment': None, 'schema': None}
            f = Column(ARRAY(String(None)), nullable=True, comment=None, primary_key=None)
        """
        ).strip()
    )


def test_object_model_export():
    schema = SchemaObject(
        name="Test",
        properties=[
            SchemaProperty(
                name="f",
                logicalType="object",
                properties=[SchemaProperty(name="f1", logicalType="string", required=True)],
            )
        ],
    )
    # Currently unsupported
    with pytest.raises(Exception):
        conv.generate_model_class("Test", schema)


def test_model_documentation_export():
    schema = SchemaObject(
        name="Test",
        description="A test model",
        properties=[SchemaProperty(name="f", logicalType="string", description="A test field")],
    )
    ast_class = conv.generate_model_class("Test", schema)
    assert (
        ast.unparse(ast_class)
        == dedent(
            """
        class Test(Base):
            \"\"\"A test model\"\"\"
            __tablename__ = 'Test'
            __table_args__ = {'comment': 'A test model', 'schema': None}
            f = Column(String(None), nullable=True, comment='A test field', primary_key=None)
        """
        ).strip()
    )


def test_model_description_export():
    contract = OpenDataContractStandard(
        apiVersion="v3.1.0",
        kind="DataContract",
        description=Description(purpose="Contract description"),
        schema=[SchemaObject(name="test_model", properties=[SchemaProperty(name="f", logicalType="string")])],
    )
    result = conv.to_sqlalchemy_model_str(contract)
    assert result.strip().endswith(
        dedent(
            """
            'Contract description'

            class Base(DeclarativeBase):
                pass

            class Test_model(Base):
                __tablename__ = 'test_model'
                __table_args__ = {'comment': None, 'schema': None}
                f = Column(String(None), nullable=True, comment=None, primary_key=None)
            """
        ).strip()
    )
    compile(result, "<generated SQLAlchemy model>", "exec")


def test_names_that_are_not_python_identifiers_keep_their_column_name():
    schema = SchemaObject(
        name="order-items",
        properties=[
            SchemaProperty(name="order-id", logicalType="string", required=True),
            SchemaProperty(name="from", logicalType="string"),
        ],
    )
    ast_class = conv.generate_model_class("order-items", schema)
    assert (
        ast.unparse(ast_class)
        == dedent(
            """
    class Order_items(Base):
        __tablename__ = 'order-items'
        __table_args__ = {'comment': None, 'schema': None}
        order_id = Column('order-id', String(None), nullable=False, comment=None, primary_key=None)
        from_ = Column('from', String(None), nullable=True, comment=None, primary_key=None)
    """
        ).strip()
    )


@pytest.mark.parametrize(("schema_name", "field_name"), [(INJECTED_IDENTIFIER, "f"), ("orders", INJECTED_IDENTIFIER)])
def test_names_cannot_add_code(schema_name, field_name):
    contract = OpenDataContractStandard(
        apiVersion="v3.1.0",
        kind="DataContract",
        schema=[SchemaObject(name=schema_name, properties=[SchemaProperty(name=field_name, logicalType="string")])],
    )
    module = ast.parse(conv.to_sqlalchemy_model_str(contract))
    assert [type(node) for node in module.body[-1].body] == [ast.Assign, ast.Assign, ast.Assign]


def test_names_that_become_the_same_identifier_stay_apart():
    schema = SchemaObject(
        name="orders",
        properties=[
            SchemaProperty(name="order-id", logicalType="string", required=True),
            SchemaProperty(name="order_id", logicalType="integer", required=True),
        ],
    )

    model = ast.unparse(conv.generate_model_class("orders", schema))

    assert "order_id = Column('order-id', String" in model
    assert "order_id_2 = Column('order_id', Integer" in model


MYSQL_CONTRACT = """
apiVersion: v3.1.0
kind: DataContract
id: mysql-orders
version: 1.0.0
status: active
servers:
- server: production
  type: mysql
  host: localhost
  port: 3306
  database: shop
  schema: shop
schema:
- name: customers
  properties:
  - name: id
    logicalType: integer
    primaryKey: true
- name: orders
  properties:
  - name: id
    logicalType: integer
    primaryKey: true
  - name: note
    logicalType: string
    physicalType: LONGTEXT
  - name: placed_at
    logicalType: timestamp
    physicalType: DATETIME(6)
  - name: code
    logicalType: string
    physicalType: varchar(255)
  - name: flags
    logicalType: integer
    physicalType: int unsigned
  - name: customer_id
    logicalType: integer
    relationships:
    - to: customers.id
  - name: region_id
    logicalType: integer
    relationships:
    - to: regions.id
"""


def test_mysql_model_compiles_strings_without_max_length():
    ddl = _mysql_ddl(DataContract(data_contract_str=MYSQL_CONTRACT).export("sqlalchemy"), "Orders")

    assert ddl == [
        "CREATE TABLE orders (",
        "id INTEGER AUTO_INCREMENT,",
        "note TEXT,",
        "placed_at TIMESTAMP NULL,",
        "code TEXT,",
        "flags INTEGER,",
        "customer_id INTEGER,",
        "region_id INTEGER,",
        "PRIMARY KEY (id),",
        "FOREIGN KEY(customer_id) REFERENCES customers (id)",
        ")",
    ]


def test_mysql_model_with_server_uses_physical_types_and_foreign_keys(caplog):
    ddl = _mysql_ddl(DataContract(data_contract_str=MYSQL_CONTRACT, server="production").export("sqlalchemy"), "Orders")

    assert ddl == [
        "CREATE TABLE shop.orders (",
        "id INTEGER AUTO_INCREMENT,",
        "note LONGTEXT,",
        "placed_at DATETIME(6),",
        "code VARCHAR(255),",
        "flags INTEGER,",
        "customer_id INTEGER,",
        "region_id INTEGER,",
        "PRIMARY KEY (id),",
        "FOREIGN KEY(customer_id) REFERENCES shop.customers (id)",
        ")",
    ]
    assert "orders (region_id) to regions (id) is not exported" in caplog.text


def _mysql_ddl(module_code: str, model: str) -> list[str]:
    sqlalchemy_schema = pytest.importorskip("sqlalchemy.schema")
    mysql = pytest.importorskip("sqlalchemy.dialects.mysql")
    namespace = {}
    exec(module_code, namespace)
    ddl = str(sqlalchemy_schema.CreateTable(namespace[model].__table__).compile(dialect=mysql.dialect()))
    return [line.strip() for line in ddl.strip().splitlines()]
