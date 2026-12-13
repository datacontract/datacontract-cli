import ast
from textwrap import dedent

import pytest
from open_data_contract_standard.model import Description, OpenDataContractStandard, SchemaObject, SchemaProperty

import datacontract.export.sqlalchemy_exporter as conv
from datacontract.data_contract import DataContract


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
