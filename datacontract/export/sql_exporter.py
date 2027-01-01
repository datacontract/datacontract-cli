import logging

from open_data_contract_standard.model import OpenDataContractStandard, SchemaObject

from datacontract.export.exporter import Exporter, _check_schema_name_for_export, _determine_sql_server_type
from datacontract.export.sql_identifier import sql_identifier, sql_qualified_identifier, sql_type
from datacontract.export.sql_type_converter import convert_to_sql_type
from datacontract.model.odcs import foreign_keys, is_key, is_table_valued_function, table_function_arguments

logger = logging.getLogger(__name__)


class SqlExporter(Exporter):
    def export(self, data_contract, schema_name, server, sql_server_type, export_args) -> str:
        server_type = _determine_sql_server_type(
            data_contract,
            sql_server_type,
        )
        return to_sql_ddl(
            data_contract,
            server_type,
            server=export_args.get("server"),
            clickhouse_engine=export_args.get("clickhouse_engine"),
            clickhouse_order_by=export_args.get("clickhouse_order_by"),
        )


class SqlQueryExporter(Exporter):
    def export(self, data_contract, schema_name, server, sql_server_type, export_args) -> str:
        model_name, model_value = _check_schema_name_for_export(data_contract, schema_name, self.export_format)
        server_type = _determine_sql_server_type(data_contract, sql_server_type, export_args.get("server"))
        return to_sql_query(
            data_contract,
            model_name,
            model_value,
            server_type,
        )


def to_sql_query(
    data_contract: OpenDataContractStandard, model_name: str, model_value: SchemaObject, server_type: str = "snowflake"
) -> str:
    if data_contract is None:
        return ""
    if data_contract.schema_ is None or len(data_contract.schema_) == 0:
        return ""

    result = ""
    result += f"-- Data Contract: {_sql_comment(data_contract.id)}\n"
    result += f"-- SQL Dialect: {server_type}\n"
    result += _to_sql_query(model_name, model_value, server_type)

    return result


def _to_sql_query(model_name: str, model_value: SchemaObject, server_type: str) -> str:
    columns = []
    if model_value.properties:
        for prop in model_value.properties:
            columns.append(sql_identifier(prop.physicalName or prop.name, server_type))

    result = "select\n"
    current_column_index = 1
    number_of_columns = len(columns)
    for column in columns:
        result += f"    {column}"
        if current_column_index < number_of_columns:
            result += ","
        result += "\n"
        current_column_index += 1
    result += f"from {sql_qualified_identifier(model_name, server_type)}\n"
    return result


def to_sql_ddl(
    data_contract: OpenDataContractStandard,
    server_type: str = "snowflake",
    server: str = None,
    **kwargs,
) -> str:
    if data_contract is None:
        return ""
    if data_contract.schema_ is None or len(data_contract.schema_) == 0:
        return ""

    table_prefix = ""

    # Get servers list
    servers = data_contract.servers or []
    if server is not None:
        # Filter to just the requested server
        servers = [s for s in servers if s.server == server]

    for srv in servers:
        if srv.type == "databricks" and server_type == "databricks":
            if srv.catalog is not None and srv.schema_ is not None:
                table_prefix = srv.catalog + "." + srv.schema_ + "."
            break

    result = ""
    result += f"-- Data Contract: {_sql_comment(data_contract.id)}\n"
    result += f"-- SQL Dialect: {server_type}\n"

    for schema_obj in data_contract.schema_:
        result += _to_sql_table(
            table_prefix + schema_obj.name,
            schema_obj,
            server_type,
            **kwargs,
        )
    if server_type in ("mysql", "postgres"):
        result += _to_sql_foreign_keys(data_contract, server_type)

    return result.strip()


def _to_sql_foreign_keys(data_contract: OpenDataContractStandard, server_type: str) -> str:
    """One unnamed ALTER TABLE per foreign key, after all tables, so a table can reference one defined later."""
    tables = {
        schema.name: schema
        for schema in data_contract.schema_
        if (schema.physicalType or "").lower() != "view" and not is_table_valued_function(schema)
    }
    always_quote = server_type == "mysql"

    def table(model: str) -> str:
        return sql_qualified_identifier(model, server_type, always_quote=always_quote)

    def columns(model: str, fields: list[str]) -> str:
        properties = {prop.name: prop for prop in tables[model].properties or []} if model in tables else {}
        return ", ".join(
            sql_identifier(
                getattr(properties.get(field), "physicalName", None) or field, server_type, always_quote=always_quote
            )
            for field in fields
        )

    result = ""
    for from_model, from_fields, to_model, to_fields in foreign_keys(data_contract):
        if from_model not in tables:
            continue
        reference = f"{from_model} ({', '.join(from_fields)}) to {to_model} ({', '.join(to_fields)})"
        if to_model not in tables and any(schema.name == to_model for schema in data_contract.schema_):
            logger.warning(f"The foreign key from {reference} is not exported: it references a view.")
            continue
        if len(from_fields) != len(to_fields):
            logger.warning(f"The foreign key from {reference} is not exported: the number of columns differs.")
            continue
        if to_model in tables and not is_key(tables[to_model], to_fields):
            logger.warning(
                f"The foreign key from {reference} is not exported: it must reference the primary key "
                "or a unique property."
            )
            continue
        result += (
            f"ALTER TABLE {table(from_model)} ADD FOREIGN KEY ({columns(from_model, from_fields)}) "
            f"REFERENCES {table(to_model)} ({columns(to_model, to_fields)});\n"
        )
    return result


def _to_sql_table(
    model_name: str,
    model: SchemaObject,
    server_type: str = "snowflake",
    **kwargs,
) -> str:
    if (model.physicalType or "").lower() == "view":
        return _to_sql_view(model_name, model, server_type)
    if is_table_valued_function(model):
        return _to_sql_table_valued_function(model_name, model, server_type)

    always_quote = server_type in ("clickhouse", "mysql")
    table_name = sql_qualified_identifier(model_name, server_type, always_quote=always_quote)
    if server_type == "databricks":
        # Databricks recommends to use the CREATE OR REPLACE statement for unity managed tables
        # https://docs.databricks.com/en/sql/language-manual/sql-ref-syntax-ddl-create-table-using.html
        result = f"CREATE OR REPLACE TABLE {table_name} (\n"
    elif server_type == "clickhouse":
        result = f"CREATE TABLE IF NOT EXISTS {table_name} (\n"
    else:
        result = f"CREATE TABLE {table_name} (\n"

    properties = model.properties or []
    pk_props = [p for p in properties if p.primaryKey]
    composite_pk = len(pk_props) > 1
    fields = len(properties)
    # When using a table-level composite PK constraint, we need an extra line for it
    total_lines = fields + (1 if composite_pk and server_type != "clickhouse" else 0)
    current_line = 1

    for prop in properties:
        type_str = sql_type(convert_to_sql_type(prop, server_type), server_type)
        column_name = prop.physicalName or prop.name
        quoted_column_name = sql_identifier(column_name, server_type, always_quote=always_quote)
        if server_type == "clickhouse":
            # ClickHouse uses ORDER BY as the sorting/primary key.
            # Inline PRIMARY KEY is not used; see _get_clickhouse_order_by.
            col = f"  {quoted_column_name} "
            if prop.required or type_str.startswith(("Array(", "Map(", "Tuple(")):
                col += type_str
            else:
                col += f"Nullable({type_str})"
            if prop.description is not None:
                col += f" COMMENT '{_escape_single_quoted(prop.description)}'"
        else:
            col = f"  {quoted_column_name} {type_str}"
            if prop.required:
                col += " not null"
            if prop.primaryKey and not composite_pk:
                col += " primary key"
            if server_type == "databricks" and prop.description is not None:
                col += f' COMMENT "{_escape(prop.description)}"'
            if server_type == "snowflake" and prop.description is not None:
                col += f" COMMENT '{_escape_single_quoted(prop.description)}'"
            if server_type == "mysql" and prop.description is not None:
                col += f" COMMENT '{_escape_single_quoted(_truncate_mysql_comment(prop.description, 1024))}'"
        if current_line < total_lines:
            col += ","
        col += "\n"
        result += col
        current_line += 1

    if composite_pk and server_type != "clickhouse":
        # Sort by primaryKeyPosition (treat None as infinity so un-positioned cols go last)
        sorted_pk = sorted(pk_props, key=lambda p: (p.primaryKeyPosition is None, p.primaryKeyPosition))
        pk_columns = ", ".join(
            sql_identifier(p.physicalName or p.name, server_type, always_quote=server_type == "mysql")
            for p in sorted_pk
        )
        # Use the bare table name (strip schema prefix) for the constraint name
        constraint_name = model_name.split(".")[-1]
        constraint_name = sql_identifier(f"pk_{constraint_name}", server_type)
        result += f"  CONSTRAINT {constraint_name} PRIMARY KEY ({pk_columns})\n"

    result += ")"
    if server_type == "clickhouse":
        engine = kwargs.get("clickhouse_engine") or "MergeTree()"
        result += f"\nENGINE = {engine}"
        order_by = kwargs.get("clickhouse_order_by") or _get_clickhouse_order_by(pk_props)
        if order_by:
            result += f"\nORDER BY ({order_by})"
        if model.description is not None:
            result += f"\nCOMMENT '{_escape_single_quoted(model.description)}'"
    elif server_type == "databricks" and model.description is not None:
        result += f' COMMENT "{_escape(model.description)}"'
    elif server_type == "snowflake" and model.description is not None:
        result += f" COMMENT='{_escape_single_quoted(model.description)}'"
    elif server_type == "mysql" and model.description is not None:
        result += f" COMMENT='{_escape_single_quoted(_truncate_mysql_comment(model.description, 2048))}'"
    result += ";\n"
    return result


def _to_sql_table_valued_function(model_name: str, model: SchemaObject, server_type: str) -> str:
    """A draft with a TODO as the body. Only BigQuery has table functions."""
    if server_type != "bigquery":
        return f"-- {_sql_comment(model_name)} is a BigQuery table function and is not exported for {server_type}\n"
    logger.warning(
        "Schema '%s' is a table function, whose body is not in the data contract. "
        "Please replace the TODO in the exported SQL.",
        model_name,
    )
    arguments = ", ".join(
        f"{sql_identifier(a['name'], server_type)} {sql_type(a['physicalType'], server_type)}"
        for a in table_function_arguments(model)
    )
    columns = ", ".join(
        f"{sql_identifier(p.physicalName or p.name, server_type)} {sql_type(convert_to_sql_type(p, server_type), server_type)}"
        for p in model.properties or []
    )
    returns = f"RETURNS TABLE<{columns}>\n" if columns else ""
    model_name = sql_qualified_identifier(model_name, server_type)
    return f"CREATE OR REPLACE TABLE FUNCTION {model_name}({arguments})\n{returns}AS (\n  <TODO: function body>\n);\n"


def _to_sql_view(model_name: str, model: SchemaObject, server_type: str) -> str:
    """Select the properties from their transformSourceObjects, as a draft with TODOs unless there is one source."""
    properties = model.properties or []
    column_names = [prop.physicalName or prop.name for prop in properties]

    select = []
    all_sources = []
    for prop, column_name in zip(properties, column_names):
        names = {n.lower() for n in (prop.name, prop.physicalName) if n}
        column = column_name
        first = len(all_sources)
        for entry in prop.transformSourceObjects or []:
            obj, _, col = entry.rpartition(".")
            if obj and col.lower() in names:
                all_sources.append(obj)
                column = col
            else:
                all_sources.append(entry)
        prop_sources = set(all_sources[first:])
        select.append((prop_sources.pop() if len(prop_sources) == 1 else None, column, column_name))
    sources = list(dict.fromkeys(all_sources))
    aliases = {}
    if len(sources) > 1:
        for source in sources:
            base = alias = source.rpartition(".")[2]
            n = 2
            while alias in aliases.values():
                alias, n = f"{base}_{n}", n + 1
            aliases[source] = alias
    select_columns = []
    for source, column, column_name in select:
        source_column = column
        column = sql_identifier(source_column, server_type, always_quote=server_type == "mysql")
        if source in aliases:
            alias = sql_identifier(aliases[source], server_type)
            column = f"{alias}.{column}"
        if source_column != column_name:
            column += f" AS {sql_identifier(column_name, server_type, always_quote=server_type == 'mysql')}"
        select_columns.append(column)
    select = select_columns
    if len(sources) != 1:
        logger.warning(
            "Schema '%s' is a view with %s source objects, which cannot be exported safely. "
            "Please replace the TODOs in the exported SQL.",
            model.name,
            len(sources),
        )

    from_clause = sql_qualified_identifier(sources[0], server_type) if sources else "<TODO: source object>"
    if aliases:
        from_clause += f" {sql_identifier(aliases[sources[0]], server_type)}"
        for source in sources[1:]:
            source_name = sql_qualified_identifier(source, server_type)
            alias = sql_identifier(aliases[source], server_type)
            from_clause += f"\nJOIN {source_name} {alias} ON <TODO: join condition>"

    quoted_model_name = sql_qualified_identifier(
        model_name, server_type, always_quote=server_type in ("clickhouse", "mysql")
    )
    if server_type == "sqlserver":
        result = f"CREATE OR ALTER VIEW {quoted_model_name}"
    elif server_type in ("clickhouse", "mysql"):
        result = f"CREATE OR REPLACE VIEW {quoted_model_name}"
    else:
        result = f"CREATE OR REPLACE VIEW {quoted_model_name}"

    # Snowflake and Databricks take column comments in the view's column list
    if server_type in ("snowflake", "databricks"):
        quote, escape = ('"', _escape) if server_type == "databricks" else ("'", _escape_single_quoted)
        columns = []
        for prop, column_name in zip(properties, column_names):
            column_name = sql_identifier(column_name, server_type)
            if prop.description is not None:
                column_name += f" COMMENT {quote}{escape(prop.description)}{quote}"
            columns.append(f"  {column_name}")
        result += " (\n" + ",\n".join(columns) + "\n)"
        if model.description is not None:
            separator = "=" if server_type == "snowflake" else " "
            result += f" COMMENT{separator}{quote}{escape(model.description)}{quote}"

    result += " AS\nSELECT\n" + ",\n".join(f"  {c}" for c in select)
    result += f"\nFROM {from_clause};\n"
    if server_type == "sqlserver":
        result = f"GO\n{result}GO\n"
    return result


def _get_clickhouse_order_by(pk_props: list) -> str | None:
    """Build the ORDER BY clause for ClickHouse from primary key columns."""
    if not pk_props:
        return None
    sorted_pk = sorted(pk_props, key=lambda p: (p.primaryKeyPosition is None, p.primaryKeyPosition))
    return ", ".join(sql_identifier(p.physicalName or p.name, "clickhouse") for p in sorted_pk)


def _sql_comment(value: object) -> str:
    """Keep contract text inside the single line introduced by ``--``."""
    return " ".join(str(value).splitlines())


def _escape(text: str | None) -> str | None:
    if text is None:
        return None
    return text.replace("\\", "\\\\").replace('"', '\\"')


def _truncate_mysql_comment(comment: str, max_chars: int) -> str:
    """MySQL in strict mode rejects the whole CREATE TABLE when a comment exceeds its limit."""
    if len(comment) <= max_chars:
        return comment
    kept = max_chars - len(f"... ({len(comment)} chars omitted)")
    return f"{comment[:kept]}... ({len(comment) - kept} chars omitted)"


def _escape_single_quoted(text: str | None) -> str | None:
    if text is None:
        return None
    return text.replace("\\", "\\\\").replace("'", "''")
