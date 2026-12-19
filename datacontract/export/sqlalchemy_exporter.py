import ast
import logging
import re
import typing
from typing import List, Optional

from open_data_contract_standard.model import OpenDataContractStandard, SchemaObject, SchemaProperty, Server

from datacontract.export.exporter import Exporter, _determine_sql_server_type
from datacontract.export.python_identifier import python_identifier, unique_identifier
from datacontract.model.odcs import foreign_keys, is_key


class SQLAlchemyExporter(Exporter):
    def export(self, data_contract: OpenDataContractStandard, schema_name, server, sql_server_type, export_args) -> str:
        sql_server_type = _determine_sql_server_type(data_contract, sql_server_type, server)
        return to_sqlalchemy_model_str(data_contract, sql_server_type, server)


logger = logging.getLogger(__name__)

DECLARATIVE_BASE = "Base"

_SQLALCHEMY_DIALECTS = {"mysql": "mysql", "postgres": "postgresql"}
_PRECISION_KEYWORDS = {"mysql": "fsp", "postgresql": "precision"}
# The types of sqlalchemy.dialects.mysql and .postgresql that a physicalType can name
_DIALECT_TYPES = {
    "mysql": set(
        "TINYINT SMALLINT MEDIUMINT INTEGER BIGINT DECIMAL NUMERIC FLOAT DOUBLE REAL BIT BOOLEAN DATE DATETIME "
        "TIMESTAMP TIME YEAR CHAR VARCHAR NCHAR NVARCHAR BINARY VARBINARY TINYBLOB BLOB MEDIUMBLOB LONGBLOB "
        "TINYTEXT TEXT MEDIUMTEXT LONGTEXT JSON".split()
    ),
    "postgresql": set(
        "SMALLINT INTEGER BIGINT NUMERIC REAL FLOAT CHAR VARCHAR TEXT BYTEA BOOLEAN DATE TIME TIMESTAMP INTERVAL "
        "JSON JSONB UUID INET CIDR MACADDR MONEY".split()
    ),
}


def _get_server_by_name(data_contract: OpenDataContractStandard, name: str) -> Optional[Server]:
    """Get a server by name."""
    if data_contract.servers is None:
        return None
    return next((s for s in data_contract.servers if s.server == name), None)


def _get_type(prop: SchemaProperty) -> Optional[str]:
    """Get the type from a schema property."""
    if prop.logicalType:
        return prop.logicalType
    if prop.physicalType:
        return prop.physicalType
    return None


def _get_logical_type_option(prop: SchemaProperty, key: str):
    """Get a logical type option value."""
    if prop.logicalTypeOptions is None:
        return None
    return prop.logicalTypeOptions.get(key)


def to_sqlalchemy_model_str(odcs: OpenDataContractStandard, sql_server_type: str = "", server=None) -> str:
    server_obj = _get_server_by_name(odcs, server) if server else None
    dialect = _SQLALCHEMY_DIALECTS.get(sql_server_type) if server_obj else None
    tables = {schema_obj.name: schema_obj for schema_obj in odcs.schema_ or []}
    schema_prefix = f"{server_obj.schema_}." if server_obj is not None and server_obj.schema_ else ""
    references: dict[str, dict[str, str]] = {}
    for from_model, from_fields, to_model, to_fields in foreign_keys(odcs):
        reference = f"{from_model} ({', '.join(from_fields)}) to {to_model} ({', '.join(to_fields)})"
        if len(from_fields) != 1 or len(to_fields) != 1:
            logger.warning(f"The foreign key from {reference} is not exported: a ForeignKey takes one column.")
        elif to_model not in tables or not is_key(tables[to_model], to_fields):
            # A ForeignKey resolves only to a table of the same metadata
            logger.warning(
                f"The foreign key from {reference} is not exported: it must reference the primary key "
                "or a unique property of a schema in the contract."
            )
        else:
            to_table = to_model.lower() if sql_server_type == "databricks" else to_model
            references.setdefault(from_model, {})[from_fields[0]] = f"{schema_prefix}{to_table}.{to_fields[0]}"
    classdefs = []
    if odcs.schema_:
        for schema_obj in odcs.schema_:
            classdefs.append(
                generate_model_class(
                    schema_obj.name, schema_obj, server_obj, sql_server_type, references.get(schema_obj.name), dialect
                )
            )
    taken: set[str] = set()
    for classdef in classdefs:
        classdef.name = unique_identifier(classdef.name, taken)
    dialect_import = [ast.ImportFrom(module="sqlalchemy.dialects", names=[ast.alias(dialect)])] if dialect else []

    description_str = None
    if odcs.description:
        if hasattr(odcs.description, "purpose"):
            description_str = odcs.description.purpose
    documentation = [ast.Expr(ast.Constant(description_str))] if description_str else []

    declarative_base = ast.ClassDef(
        name=DECLARATIVE_BASE,
        bases=[ast.Name(id="DeclarativeBase", ctx=ast.Load())],
        body=[ast.Pass()],
        keywords=[],
        decorator_list=[],
    )

    databricks_timestamp = ast.ImportFrom(
        module="databricks.sqlalchemy", names=[ast.alias("TIMESTAMP"), ast.alias("TIMESTAMP_NTZ")]
    )
    timestamp = ast.ImportFrom(module="sqlalchemy", names=[ast.alias(name="TIMESTAMP")])
    result = ast.Module(
        body=[
            ast.ImportFrom(module="sqlalchemy.orm", names=[ast.alias(name="DeclarativeBase")]),
            ast.ImportFrom(
                module="sqlalchemy",
                names=[
                    ast.alias("Column"),
                    ast.alias("ForeignKey"),
                    ast.alias("Date"),
                    ast.alias("Integer"),
                    ast.alias("Numeric"),
                    ast.alias("String"),
                    ast.alias("Text"),
                    ast.alias("VARCHAR"),
                    ast.alias("BigInteger"),
                    ast.alias("Float"),
                    ast.alias("Double"),
                    ast.alias("Boolean"),
                    ast.alias("Date"),
                    ast.alias("ARRAY"),
                    ast.alias("JSON"),
                    ast.alias("LargeBinary"),
                ],
            ),
            databricks_timestamp if sql_server_type == "databricks" else timestamp,
            *dialect_import,
            *documentation,
            declarative_base,
            *classdefs,
        ],
        type_ignores=[],
    )
    return ast.unparse(result)


def Call(name, *args, **kwargs) -> ast.Call:
    return ast.Call(
        ast.Name(name),
        args=[v for v in args],
        keywords=[ast.keyword(arg=f"{k}", value=ast.Constant(v)) for (k, v) in kwargs.items()],
    )


def Column(*args, **kwargs) -> ast.Call:
    return Call("Column", *args, **kwargs)


def _native_type(physical_type: Optional[str], dialect: str) -> Optional[ast.Call]:
    """The physicalType as a type of the server's SQLAlchemy dialect, e.g. mysql.LONGTEXT(); None if it has none."""
    match = re.fullmatch(r"\s*(\w+)\s*(?:\(\s*(\d+(?:\s*,\s*\d+)*)\s*\))?\s*", physical_type or "")
    if match is None or match.group(1).upper() not in _DIALECT_TYPES[dialect]:
        return None
    name = match.group(1).upper()
    args = [ast.Constant(int(arg)) for arg in (match.group(2) or "").split(",") if arg.strip()]
    keywords = []
    if name in ("DATETIME", "TIMESTAMP", "TIME") and args:
        # Their first argument is a timezone flag, so DATETIME(6) is passed as a precision by name
        keywords, args = [ast.keyword(arg=_PRECISION_KEYWORDS[dialect], value=args[0])], []
    return ast.Call(ast.Attribute(ast.Name(dialect), name), args=args, keywords=keywords)


def sqlalchemy_primitive(prop: SchemaProperty, sql_server_type: str = ""):
    prop_type = _get_type(prop)
    max_length = _get_logical_type_option(prop, "maxLength")
    precision = _get_logical_type_option(prop, "precision")
    scale = _get_logical_type_option(prop, "scale")

    if prop_type is None:
        return None

    prop_type_lower = prop_type.lower()
    # MySQL has no VARCHAR without a length
    unbounded_string = max_length is None and sql_server_type == "mysql"

    sqlalchemy_name = {
        "string": Call("Text", ast.Constant(None)) if unbounded_string else Call("String", ast.Constant(max_length)),
        "text": Call("Text", ast.Constant(max_length)),
        "varchar": Call("VARCHAR", ast.Constant(max_length)),
        "number": Call("Numeric", ast.Constant(precision), ast.Constant(scale)),
        "decimal": Call("Numeric", ast.Constant(precision), ast.Constant(scale)),
        "numeric": Call("Numeric", ast.Constant(precision), ast.Constant(scale)),
        "int": ast.Name("Integer"),
        "integer": ast.Name("Integer"),
        "long": ast.Name("BigInteger"),
        "bigint": ast.Name("BigInteger"),
        "float": ast.Name("Float"),
        "double": ast.Name("Double"),
        "boolean": ast.Name("Boolean"),
        "timestamp": ast.Name("TIMESTAMP"),
        "timestamp_tz": Call("TIMESTAMP", ast.Constant(True)),
        "timestamp_ntz": ast.Name("TIMESTAMP_NTZ"),
        "date": ast.Name("Date"),
        "bytes": Call("LargeBinary", ast.Constant(max_length)),
    }
    return sqlalchemy_name.get(prop_type_lower)


def constant_field_value(
    field_name: str,
    prop: SchemaProperty,
    sql_server_type: str = "",
    dialect: Optional[str] = None,
    reference: Optional[str] = None,
) -> tuple[ast.Call, typing.Optional[ast.ClassDef]]:
    new_type = sqlalchemy_primitive(prop, sql_server_type)
    prop_type = _get_type(prop)

    if prop_type and prop_type.lower() == "array":
        if prop.items:
            new_type = Call("ARRAY", sqlalchemy_primitive(prop.items, sql_server_type))
        else:
            new_type = Call("ARRAY", ast.Name("String"))
    elif prop_type and prop_type.lower() == "map":
        new_type = ast.Name("JSON")
    elif prop_type and prop_type.lower() == "vector":
        new_type = Call("ARRAY", ast.Name("Float"))
    if dialect is not None:
        new_type = _native_type(prop.physicalType, dialect) or new_type

    if new_type is None:
        raise RuntimeError(f"Unsupported field type {prop_type}.")

    column_name = [ast.Constant(prop.name)] if field_name != prop.name else []
    return Column(
        *column_name,
        new_type,
        *([Call("ForeignKey", ast.Constant(reference))] if reference else []),
        nullable=not prop.required,
        comment=prop.description,
        primary_key=prop.primaryKey if prop.primaryKey else None,
    ), None


def column_assignment(
    field_name: str,
    prop: SchemaProperty,
    sql_server_type: str = "",
    dialect: Optional[str] = None,
    reference: Optional[str] = None,
) -> tuple[ast.Call, typing.Optional[ast.ClassDef]]:
    return constant_field_value(field_name, prop, sql_server_type, dialect, reference)


def is_simple_field(prop: SchemaProperty) -> bool:
    prop_type = _get_type(prop) or ""
    return prop_type.lower() not in {"object", "record", "struct"}


def field_definitions(
    properties: List[SchemaProperty],
    sql_server_type: str = "",
    dialect: Optional[str] = None,
    references: Optional[dict[str, str]] = None,
) -> tuple[list[ast.Expr], list[ast.ClassDef]]:
    annotations: list[ast.Expr] = []
    classes: list[typing.Any] = []
    taken: set[str] = set()
    for prop in properties:
        field_name = unique_identifier(python_identifier(prop.name), taken)
        (ann, new_class) = column_assignment(
            field_name, prop, sql_server_type, dialect, (references or {}).get(prop.name)
        )
        annotations.append(ast.Assign(targets=[ast.Name(id=field_name, ctx=ast.Store())], value=ann, lineno=0))
    return (annotations, classes)


def generate_model_class(
    name: str,
    schema_obj: SchemaObject,
    server: Optional[Server] = None,
    sql_server_type: str = "",
    references: Optional[dict[str, str]] = None,
    dialect: Optional[str] = None,
) -> ast.ClassDef:
    class_name = python_identifier(name.capitalize())
    (field_assignments, nested_classes) = field_definitions(
        schema_obj.properties or [], sql_server_type, dialect, references
    )
    documentation = [ast.Expr(ast.Constant(schema_obj.description))] if schema_obj.description else []

    schema = None if server is None else server.schema_
    table_name = ast.Constant(name)
    if sql_server_type == "databricks":
        table_name = ast.Constant(name.lower())

    result = ast.ClassDef(
        name=class_name,
        bases=[ast.Name(id=DECLARATIVE_BASE, ctx=ast.Load())],
        body=[
            *documentation,
            ast.Assign(targets=[ast.Name("__tablename__")], value=table_name, lineno=0),
            ast.Assign(
                targets=[ast.Name("__table_args__")],
                value=ast.Dict(
                    keys=[ast.Constant("comment"), ast.Constant("schema")],
                    values=[ast.Constant(schema_obj.description), ast.Constant(schema)],
                ),
                lineno=0,
            ),
            *nested_classes,
            *field_assignments,
        ],
        keywords=[],
        decorator_list=[],
    )
    return result
