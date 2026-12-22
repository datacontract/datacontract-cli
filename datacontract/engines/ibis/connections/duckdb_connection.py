import logging
import re
import socket
import tempfile
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any, List, Optional

from open_data_contract_standard.model import OpenDataContractStandard, SchemaObject, SchemaProperty, Server

from datacontract.config import Config
from datacontract.config.settings import DEFAULT_CONNECT_TIMEOUT
from datacontract.engines.ibis.connections import local_file_metadata
from datacontract.engines.ibis.connections.aws_credentials import resolve_aws_credentials
from datacontract.engines.ibis.connections.s3_object_metadata import list_object_metadata
from datacontract.export.duckdb_type_converter import convert_to_duckdb_csv_type, convert_to_duckdb_json_type
from datacontract.export.sql_type_converter import convert_to_duckdb
from datacontract.model.exceptions import DataContractException
from datacontract.model.run import Run

if TYPE_CHECKING:
    import duckdb

logger = logging.getLogger(__name__)


def _import_duckdb():
    try:
        import duckdb

        return duckdb
    except ImportError:
        raise ImportError("duckdb is required for this server type. Install with: pip install datacontract-cli[duckdb]")


_AZURE_STORAGE_HOST = (
    r"\.(blob|dfs)\.(core\.(windows\.net|chinacloudapi\.cn|usgovcloudapi\.net)|fabric\.microsoft\.com)(/|$)"
)

# The URLs each remote server type is read from. duckdb reads any other location from this machine's disk,
# and takes S3 options such as the endpoint from a query string.
_REMOTE_LOCATION = {
    "s3": re.compile(r"s3[an]?://[^?#]*\Z"),
    "gcs": re.compile(r"(gs|gcs|s3)://[^?#]*\Z"),  # duckdb's S3 reader needs s3:// for GCS
    # The host receives an access token, so it is either an account or container name or one of Microsoft's. DuckDB
    # takes the host of `az://` from its first dot on and that of `abfss://` from after its first `@`, wherever that
    # is, so an `@` may only follow a container name, or the `{model}` that is checked again filled in.
    "azure": re.compile(
        rf"(abfss?|az|azure|wasbs?)://((?:[\w$-]|\{{model\}})+@)?(?![^@]*@)[\w$-]+({_AZURE_STORAGE_HOST}|/|$)"
        r"|https://[a-z0-9]+\.blob\.core\.windows\.net/"
    ),
}


def check_remote_location(server: Server, schemas: List[SchemaObject] | None = None) -> None:
    """Refuse a remote server whose location, also with each schema name filled in, is not a URL of its storage.

    The sandbox lets a contract read its own location, so a local path there would be readable.
    """
    pattern = _REMOTE_LOCATION.get(server.type)
    location = server.location or ""
    locations = [location] + [_model_path(location, schema.name) for schema in schemas or []]
    refused = next((each for each in locations if pattern is not None and not pattern.match(each)), None)
    if refused is None:
        return
    raise DataContractException(
        type="connection",
        name="invalid_location",
        reason=f"The location '{refused}' of the {server.type} server is not a URL of that storage, so it is not read.",
        engine="datacontract-cli",
    )


def get_duckdb_connection(
    data_contract: OpenDataContractStandard,
    server: Server,
    run: Run,
    duckdb_connection: "duckdb.DuckDBPyConnection | None" = None,
    schema_name: str = "all",
    config: Config | None = None,
    untrusted_contract: bool = False,
) -> "duckdb.DuckDBPyConnection":
    duckdb = _import_duckdb()
    config = Config.resolve(config)
    if untrusted_contract:
        check_remote_location(server, data_contract.schema_)
    own_connection = duckdb_connection is None
    if own_connection:
        con = duckdb.connect(database=":memory:")
    else:
        con = duckdb_connection

    path: str = ""
    if server.type == "local":
        path = server.path
    if server.type == "s3":
        path = server.location
        if server.format != "metadata":  # the objects are listed with boto3, not read by duckdb
            setup_s3_connection(con, server, config)
    if server.type == "gcs":
        path = server.location
        setup_gcs_connection(con, server, config)
    if server.type == "azure":
        path = server.location
        setup_azure_connection(con, server, config, untrusted_contract)

    if server.format == "delta":
        # Updating an extension reaches the network and the extension directory,
        # both of which the sandbox below takes away -- so do it first, and once
        # for the whole connection rather than once per model.
        con.sql("update extensions;")  # Make sure we have the latest delta extension
    if server.format == "xml":
        try:
            con.install_extension("webbed", repository="community")
            con.load_extension("webbed")
        except Exception as e:
            raise RuntimeError("Failed to install the 'webbed' DuckDB community extension to read XML files.") from e
    if server.format == "xlsx":
        check_xlsx_locations(data_contract, path)
        _load_extension(con, "excel", "xlsx")

    model_paths = _model_paths(data_contract, path, schema_name)
    if untrusted_contract and own_connection:
        # After the extensions are loaded and the secrets created -- both need
        # access the sandbox takes away -- and before any contract-supplied SQL
        # can run. Not applied to a connection the caller handed us: that one is
        # theirs to configure.
        restrict_to_paths(con, model_paths)

    if data_contract.schema_:
        for schema_obj in data_contract.schema_:
            model_name = schema_obj.name
            if schema_name != "all" and model_name != schema_name:
                continue
            model_path = _model_path(path, model_name)
            run.log_info(f"Creating table {model_name} for {model_path}")
            view, raw_view, location = _quote(model_name), _quote(f"{model_name}__raw__"), _sql_literal(model_path)

            if server.format == "metadata":
                if server.type == "s3":
                    columns, rows = list_object_metadata(server, schema_obj, model_path, config)
                else:
                    columns, rows = local_file_metadata.COLUMNS, local_file_metadata.list_file_metadata(model_path)
                create_metadata_table(con, schema_obj.name, columns, rows)
            elif server.format == "json":
                encoding = _duckdb_encoding(server)
                if encoding and encoding != "utf-8":
                    run.log_warn(
                        f"Server '{server.server}' declares encoding '{server.encoding}', but JSON files are read as UTF-8."
                    )
                json_format = "auto"
                if server.delimiter == "new_line":
                    json_format = "newline_delimited"
                elif server.delimiter == "array":
                    json_format = "array"
                columns = to_json_types(schema_obj)
                if columns is None:
                    con.sql(f"""
                            CREATE VIEW {view} AS SELECT * FROM read_json_auto('{location}', format='{json_format}', hive_partitioning=1);
                            """)
                else:
                    con.sql(
                        # A value of the wrong type reads as NULL, so the other checks on its column still run;
                        # the JSON Schema check reports the value itself
                        f"""CREATE VIEW {view} AS SELECT * FROM read_json_auto('{location}', format='{json_format}', columns={_sql_struct(columns)}, hive_partitioning=1, ignore_errors=true);"""
                    )
                    add_nested_views(con, model_name, schema_obj.properties)
                # Raw view without the columns= projection to check for absent columns (check_property_is_present)
                con.sql(
                    f"""CREATE VIEW {raw_view} AS SELECT * FROM read_json_auto('{location}', format='{json_format}', hive_partitioning=1);"""
                )
            elif server.format == "parquet":
                create_view_with_schema_union(con, schema_obj, model_path, "read_parquet", to_parquet_types)
            elif server.format == "csv":
                create_view_with_schema_union(
                    con, schema_obj, model_path, "read_csv", to_csv_types, read_options=_csv_encoding_options(server)
                )
            elif server.format == "delta":
                con.sql(f"""CREATE VIEW {view} AS SELECT * FROM delta_scan('{location}');""")
            elif server.format == "xml":
                create_xml_views(con, schema_obj, model_path)
            elif server.format == "xlsx":
                create_xlsx_views(con, schema_obj, model_path)
            table_info = con.sql(f"DESCRIBE {view}").fetchall()
            if table_info:
                run.log_info(f"DuckDB Table Info: {table_info}")
    return con


def create_metadata_table(con, model_name: str, columns: dict[str, str], rows: list[list[Any]]) -> None:
    """A table of the files of a model, one row each, instead of a view of their contents."""
    table = _quote(model_name)
    con.sql(f"CREATE TABLE {table} ({', '.join(f'{_quote(name)} {t}' for name, t in columns.items())})")
    if rows:
        con.executemany(f"INSERT INTO {table} VALUES ({', '.join('?' for _ in columns)})", rows)
    # the presence checks of file servers read the raw view, which here is the table itself
    con.sql(f"CREATE VIEW {_quote(model_name + '__raw__')} AS SELECT * FROM {table}")


def _model_path(path: str, model_name: str) -> str:
    """The data location of one model: the server path with `{model}` filled in."""
    return path.format(model=model_name) if "{model}" in path else path


def _model_paths(data_contract: OpenDataContractStandard, path: str, schema_name: str) -> list[str]:
    """Every location this connection is going to read, one per model under test."""
    if not path or not data_contract.schema_:
        return []
    return [
        _model_path(path, schema_obj.name)
        for schema_obj in data_contract.schema_
        if schema_name == "all" or schema_obj.name == schema_name
    ]


# duckdb globs against the filesystem, so a location holding one of these has to be
# allowed as a directory prefix rather than as an exact file.
_GLOB_CHARACTERS = ("*", "?", "[")


def restrict_to_paths(con, paths: list[str]) -> None:
    """Confine the connection to `paths` and nothing else.

    A data contract carries SQL (`quality.type: sql`) that runs on this
    connection, and for a file server type that connection is duckdb -- which
    reads and writes the local filesystem. So the contract's own data locations
    are the only ones it may touch: `read_text('/etc/passwd')` and `COPY ... TO`
    alike are then refused by duckdb itself.

    `enable_external_access = false` is one-way -- duckdb refuses to re-enable it,
    and refuses to widen `allowed_paths`/`allowed_directories` once it is off --
    so the restriction holds without `lock_configuration`, which would also stop
    ibis from setting the session timezone.

    Must run after the extensions are loaded (installing one needs access this
    takes away) and before any contract-supplied SQL.
    """
    # httpfs copies the AWS variables of the environment into these settings, where a query can read them.
    # The S3 secret holds the credentials a read needs.
    for (name,) in con.sql(
        "SELECT name FROM duckdb_settings() "
        "WHERE name IN ('s3_access_key_id', 's3_secret_access_key', 's3_session_token')"
    ).fetchall():
        con.sql(f"RESET {name}")
    # duckdb allows its temporary directory on its own, and by default every in-memory connection of this
    # process spills into the same `.tmp`. duckdb creates this one when it spills and removes it on close.
    temp_directory = Path(tempfile.gettempdir()) / f"datacontract-duckdb-{uuid.uuid4().hex}"
    con.sql(f"SET temp_directory = '{_sql_literal(temp_directory)}'")
    directories = sorted({_glob_root(p) for p in paths if _is_glob(p)})
    files = sorted({p for p in paths if not _is_glob(p)})
    if directories:
        con.sql(f"SET allowed_directories = {_sql_list(directories)}")
    if files:
        con.sql(f"SET allowed_paths = {_sql_list(files)}")
    con.sql("SET enable_external_access = false")


def _is_glob(path: str) -> bool:
    return any(character in path for character in _GLOB_CHARACTERS) or path.endswith("/")


def _glob_root(path: str) -> str:
    """The fixed prefix of a glob, which is the directory duckdb has to be allowed into."""
    cut = min((path.find(c) for c in _GLOB_CHARACTERS if c in path), default=len(path))
    root = path[:cut].rstrip("/")
    return root or "/"


def _sql_struct(values: dict[str, str]) -> str:
    return "{" + ", ".join(f"'{_sql_literal(k)}': '{_sql_literal(v)}'" for k, v in values.items()) + "}"


def _sql_list(values: list[str]) -> str:
    return "[" + ", ".join(f"'{_sql_literal(value)}'" for value in values) + "]"


# ODCS `encoding` values (IANA names) DuckDB's CSV reader understands
_DUCKDB_ENCODINGS = {
    "utf-8": "utf-8",
    "utf8": "utf-8",
    "utf-16": "utf-16",
    "utf16": "utf-16",
    "iso-8859-1": "latin-1",
    "iso8859-1": "latin-1",
    "latin-1": "latin-1",
    "latin1": "latin-1",
}


def _duckdb_encoding(server: Server) -> str | None:
    """The DuckDB spelling of the server's declared payload encoding, or ``None`` if not declared."""
    declared = getattr(server, "encoding", None)
    if not declared:
        return None
    return _DUCKDB_ENCODINGS.get(declared.strip().lower(), declared.strip().lower())


def _csv_encoding_options(server: Server) -> str:
    """Extra ``read_csv`` arguments for the server's encoding (ODCS v3.2.0); empty for UTF-8."""
    encoding = _duckdb_encoding(server)
    if not encoding or encoding == "utf-8":
        return ""
    return f", encoding='{_sql_literal(encoding)}'"


def create_view_with_schema_union(
    con, schema_obj: SchemaObject, model_path: str, read_function: str, type_converter, read_options: str = ""
):
    """Create a view by unioning empty schema table with data files using union_by_name"""
    converted_types = type_converter(schema_obj)
    view, raw_view = _quote(schema_obj.name), _quote(f"{schema_obj.name}__raw__")
    source = f"{read_function}('{_sql_literal(model_path)}', union_by_name=true, hive_partitioning=1{read_options})"

    # Raw view to check for absent columns (check_property_is_present)
    con.sql(f"CREATE VIEW {raw_view} AS SELECT * FROM {source};")

    if converted_types:
        # Create empty table with contract schema
        # con.type() only parses, so a type that carries more than a type is an error instead of SQL
        columns_def = [
            f"{_quote(col_name)} {con.type(str(col_type))}" for col_name, col_type in converted_types.items()
        ]
        con.sql(f"CREATE TABLE {view} ({', '.join(columns_def)});")

        # Like DuckDB's own identifiers, a column in the data answers to its name in any case
        headers = {row[0].lower(): row[0] for row in con.sql(f"DESCRIBE SELECT * FROM {source}").fetchall()}
        selected_columns = ", ".join(
            f"{_quote(headers[name.lower()])} AS {_quote(name)}" for name in converted_types if name.lower() in headers
        )

        # Insert data into table by name, but only columns existing in contract and data
        if selected_columns:
            con.sql(f"INSERT INTO {view} BY NAME (SELECT {selected_columns} FROM {source});")
    else:
        # Fallback
        con.sql(f"CREATE VIEW {view} AS SELECT * FROM {source};")


# read_xml refuses files above 16 MB by default, with a SAX parsing error; a file is read whole either way
XML_MAXIMUM_FILE_SIZE = 2**40


def create_xml_views(con, schema_obj: SchemaObject, model_path: str):
    """Views over the records of XML documents: every element named like the schema's physical name is one.

    The checks address a schema by its physical name, quality SQL often by its name, so both name the view.
    """
    record_element = schema_obj.physicalName or schema_obj.name
    read_xml = (
        f"read_xml('{_sql_literal(model_path)}', record_element='{_sql_literal(record_element)}', "
        f"union_by_name=true, maximum_file_size={XML_MAXIMUM_FILE_SIZE}"
    )
    columns = to_json_types(_as_read_by_read_xml(schema_obj))
    if columns:
        typed = f"{read_xml}, columns={_sql_struct(columns)})"
    else:
        typed = f"{read_xml})"
    con.sql(f"CREATE VIEW {_quote(record_element)} AS {_xml_as_contract(con, typed, schema_obj)};")
    if columns:
        add_nested_views(con, record_element, schema_obj.properties)
    # Raw view without the columns= projection to check for absent columns (check_property_is_present);
    # as text, so that a value of the wrong type fails the checks of its column, not the presence of all
    raw = f"{read_xml}, all_varchar=true)"
    con.sql(f"CREATE VIEW {_quote(record_element + '__raw__')} AS {_xml_as_contract(con, raw, schema_obj)};")
    if schema_obj.name != record_element:
        con.sql(f"CREATE VIEW {_quote(schema_obj.name)} AS SELECT * FROM {_quote(record_element)};")


def _as_read_by_read_xml(schema_obj: SchemaObject) -> SchemaObject:
    """The schema with the names read_xml gives: #text for the text of an element with attributes, and an
    attribute named like a child element (@id) under its own name, which read_xml reads instead of the element's."""

    def rename(properties: List[SchemaProperty]) -> List[SchemaProperty]:
        attributes = {_xml_name(p).removeprefix("@") for p in properties if _is_xml_attribute(p)}
        renamed = []
        for prop in properties:
            if not _is_xml_attribute(prop) and not _is_xml_text(prop) and _xml_name(prop) in attributes:
                logger.warning(
                    f"The XML element {_xml_name(prop)} is named like an attribute; read_xml reads only the attribute"
                )
                continue
            physical_name = (
                "#text"
                if _is_xml_text(prop)
                else _xml_name(prop).removeprefix("@")
                if _is_xml_attribute(prop)
                else prop.physicalName
            )
            renamed.append(
                prop.model_copy(
                    update={
                        "physicalName": physical_name,
                        "properties": rename(prop.properties) if prop.properties else prop.properties,
                        "items": rename([prop.items])[0] if prop.items else prop.items,
                    }
                )
            )
        return renamed

    return schema_obj.model_copy(update={"properties": rename(schema_obj.properties or [])})


def _xml_as_contract(con, read_xml: str, schema_obj: SchemaObject) -> str:
    """A query that names and shapes what read_xml reads as the contract does.

    The text of an element with attributes is read as #text, where read_xml's own text_key option leaves it
    empty; it gets the name of the contract's xmlNode: text property. An attribute named like a child element
    gets its @ name.
    """
    relation = con.sql(f"SELECT * FROM {read_xml}")
    properties = schema_obj.properties or []
    keys = _xml_keys(properties)
    by_name = {_xml_name(p): p for p in properties}
    columns = []
    for name, dtype in zip(relation.columns, relation.types):
        target = keys.get(name, name)
        columns.append(f"{_xml_value(_quote(name), dtype, by_name.get(target))} AS {_quote(target)}")
    return f"SELECT {', '.join(columns)} FROM {read_xml}"


def _xml_value(expression: str, dtype, prop: Optional[SchemaProperty], depth: int = 0) -> str:
    """The expression named and shaped as the contract expects."""
    children = (prop.properties if prop else None) or []
    if dtype.id == "list":
        variable = f"x{depth}"
        value = _xml_value(variable, dtype.child, prop.items if prop else None, depth + 1)
        return expression if value == variable else f"list_transform({expression}, lambda {variable}: {value})"
    if prop is not None and prop.logicalType == "array":
        # An element that occurs once in every document is inferred as one value, not as a list of one
        return f"CASE WHEN {expression} IS NULL THEN NULL ELSE [{_xml_value(expression, dtype, prop.items, depth)}] END"
    if dtype.id != "struct":
        text = next((child for child in children if _is_xml_text(child)), None)
        if text is None:
            return expression
        # Inferred as plain text where some of the elements carry none of their attributes
        fields = ", ".join(f"{_quote(_xml_name(c))} := {expression if c is text else 'NULL'}" for c in children)
        return f"CASE WHEN {expression} IS NULL THEN NULL ELSE struct_pack({fields}) END"

    keys = _xml_keys(children)
    by_name = {_xml_name(child): child for child in children}
    fields = []
    changed = False
    for name, child_type in dtype.children:
        target = keys.get(name, name)
        source = f"struct_extract({expression}, '{_sql_literal(name)}')"
        value = _xml_value(source, child_type, by_name.get(target), depth)
        changed = changed or target != name or value != source
        fields.append(f"{_quote(target)} := {value}")
    if not changed:
        return expression
    # An absent object stays NULL, rather than becoming one whose fields are all NULL
    return f"CASE WHEN {expression} IS NULL THEN NULL ELSE struct_pack({', '.join(fields)}) END"


def _xml_keys(properties: List[SchemaProperty]) -> dict[str, str]:
    """The contract name of each key read_xml reads; for a name shared with an element, it reads the attribute."""
    keys = {_xml_name(p): _xml_name(p) for p in properties if not _is_xml_attribute(p) and not _is_xml_text(p)}
    keys |= {_xml_name(p).removeprefix("@"): _xml_name(p) for p in properties if _is_xml_attribute(p)}
    keys |= {"#text": _xml_name(p) for p in properties if _is_xml_text(p)}
    return keys


def _xml_node(prop: SchemaProperty) -> Optional[str]:
    return next((c.value for c in prop.customProperties or [] if c.property == "xmlNode"), None)


def _is_xml_text(prop: SchemaProperty) -> bool:
    return _xml_node(prop) == "text"


def _is_xml_attribute(prop: SchemaProperty) -> bool:
    return _xml_node(prop) == "attribute"


def _xml_name(prop: SchemaProperty) -> str:
    return prop.physicalName or prop.name


# Day 0 of Excel's 1900 date system; not 1899-12-31, because Excel counts a 29 February 1900 that never was
_EXCEL_EPOCH = "1899-12-30"
_TEMPORAL_TYPES = ("DATE", "TIMESTAMP", "TIME")
_MILLISECONDS_PER_DAY = 86_400_000


def check_xlsx_locations(data_contract: OpenDataContractStandard, path: str) -> None:
    """Refuse locations read_xlsx would read silently wrong.

    read_xlsx reads the first file a glob matches and nothing else, and a model without a physicalName
    reads the first sheet, so in a workbook shared by several models that sheet would be tested for each.
    """
    if _is_glob(path):
        raise DataContractException(
            type="xlsx-connection",
            name="glob_path",
            reason=f"The xlsx path '{path}' is a glob, but Excel workbooks are read one file at a time.",
        )
    by_workbook: dict[str, list[SchemaObject]] = {}
    for schema_obj in data_contract.schema_ or []:
        by_workbook.setdefault(_model_path(path, schema_obj.name), []).append(schema_obj)
    for workbook, schema_objs in by_workbook.items():
        unnamed = [s.name for s in schema_objs if not s.physicalName]
        if len(schema_objs) > 1 and unnamed:
            raise DataContractException(
                type="xlsx-connection",
                name="sheet_not_named",
                reason=(
                    f"The model(s) {', '.join(unnamed)} share the workbook '{workbook}' with other models, "
                    "so each needs the name of its sheet as physicalName."
                ),
            )


def create_xlsx_views(con, schema_obj: SchemaObject, model_path: str):
    """Views over one sheet: the model with the contract's types, its raw text, and its cells of the wrong type.

    The sheet is read twice, lined up row by row: typed, for the dates that only the cell format tells
    apart from numbers, and as text, for the values that the type read_xlsx infers from the first row
    turns into NULL. The checks address a schema by its physical name, quality SQL often by its name,
    so both name the model view.
    """
    sheet = schema_obj.physicalName
    view = sheet or schema_obj.name
    # read_xlsx stops at the first empty row unless told not to, which would leave the rows below unchecked
    stop_at_empty = "true" if _xlsx_stop_at_empty(schema_obj) else "false"
    options = f"'{_sql_literal(model_path)}', header=true, stop_at_empty={stop_at_empty}"
    if sheet:
        options += f", sheet='{_sql_literal(sheet)}'"
    cell_range = _xlsx_range(schema_obj)
    if cell_range:
        options += f", range='{_sql_literal(cell_range)}'"
    typed = f"read_xlsx({options}, ignore_errors=true)"
    text = f"read_xlsx({options}, all_varchar=true)"
    cells = f"(SELECT * FROM {typed}) AS t POSITIONAL JOIN (SELECT * FROM {text}) AS r"

    # Raw view without the contract's columns to check for absent columns (check_property_is_present)
    con.sql(f"CREATE VIEW {_quote(view + '__raw__')} AS SELECT * FROM {text};")

    # Like DuckDB's own identifiers, a header answers to its name in any case
    headers = {row[0].lower(): row for row in con.sql(f"DESCRIBE SELECT * FROM {typed}").fetchall()}
    check_xlsx_header_row(con, model_path, sheet, cell_range, len(headers))
    # A row that is empty in every column is a spacer, not a record
    not_empty = f"coalesce({', '.join(f'r.{_quote(row[0])}' for row in headers.values())}) IS NOT NULL"
    columns, errors = [], []
    for name, sql_type in (to_csv_types(schema_obj) or {}).items():
        sql_type = sql_type or "VARCHAR"
        if name.lower() not in headers:
            columns.append(f"NULL::{sql_type} AS {_quote(name)}")
            continue
        header, inferred_type = headers[name.lower()][:2]
        value = _cell_value(_quote(header), sql_type, inferred_type)
        columns.append(f"{value} AS {_quote(name)}")
        if sql_type != "VARCHAR":
            errors.append(
                f"SELECT '{_sql_literal(name)}' AS field, r.{_quote(header)} AS value FROM {cells} "
                f"WHERE r.{_quote(header)} IS NOT NULL AND {value} IS NULL"
            )
    if columns:
        con.sql(f"CREATE VIEW {_quote(view)} AS SELECT {', '.join(columns)} FROM {cells} WHERE {not_empty};")
    else:
        con.sql(f"CREATE VIEW {_quote(view)} AS SELECT t.* FROM {cells} WHERE {not_empty};")
    if not errors:
        errors.append("SELECT NULL::VARCHAR AS field, NULL::VARCHAR AS value WHERE false")
    con.sql(f"CREATE VIEW {_quote(view + '__type_errors__')} AS {' UNION ALL '.join(errors)};")
    # DuckDB identifiers are case-insensitive, so sheet Orders already answers to orders
    if schema_obj.name.lower() != view.lower():
        con.sql(f"CREATE VIEW {_quote(schema_obj.name)} AS SELECT * FROM {_quote(view)};")


# The first cell of a range, and the last column if it names one: A2:K, A2:K500, B3
_RANGE_START = re.compile(r"([A-Za-z]+)(\d+)(?::([A-Za-z]+)\d*)?")


def _column_number(letters: str) -> int:
    number = 0
    for letter in letters.upper():
        number = number * 26 + ord(letter) - ord("A") + 1
    return number


def _column_letters(number: int) -> str:
    letters = ""
    while number:
        number, remainder = divmod(number - 1, 26)
        letters = chr(ord("A") + remainder) + letters
    return letters


def check_xlsx_header_row(con, model_path: str, sheet: Optional[str], cell_range: Optional[str], width: int) -> None:
    """Refuse a sheet whose header row is empty.

    read_xlsx skips empty rows before the header, even inside a range, so a sheet with an empty row
    where its header should be would be read from the next row down and pass. The header row is the
    first row of the sheet, or of the schema's xlsxRange; `width` is the number of columns read_xlsx
    found, which bounds the first read (reading a whole row out to column XFD takes over a second).
    Only the whole row can show it is empty, as read_xlsx also skips empty columns before the header.
    """
    match = _RANGE_START.fullmatch(cell_range or "A1")
    if not match:
        # read_xlsx reports a malformed range itself
        return
    first_column, row, last_column = match.groups()
    width_bound = _column_letters(_column_number(first_column) + max(width, 1) - 1)
    for last in [last_column] if last_column else [width_bound, "XFD"]:
        options = (
            f"'{_sql_literal(model_path)}', header=false, all_varchar=true, range='{first_column}{row}:{last}{row}'"
        )
        if sheet:
            options += f", sheet='{_sql_literal(sheet)}'"
        header = con.sql(f"SELECT * FROM read_xlsx({options})").fetchone()
        if header is not None and any(cell is not None for cell in header):
            return
    where = f"row {row} of sheet '{sheet}'" if sheet else f"row {row} of the first sheet"
    raise DataContractException(
        type="xlsx-connection",
        name="empty_header_row",
        reason=(
            f"The header should be on {where}, but that row is empty. "
            "Set the schema's xlsxRange to start at the header row."
        ),
    )


def _xlsx_range(schema_obj: SchemaObject) -> Optional[str]:
    """The cells of the sheet to read, header row first, for a sheet whose header is not in its first row."""
    return next((c.value for c in schema_obj.customProperties or [] if c.property == "xlsxRange"), None)


def _xlsx_stop_at_empty(schema_obj: SchemaObject) -> bool:
    """Whether the table ends at its first empty row, for a sheet with notes or template sections below it.

    Raises:
        DataContractException: If the schema's xlsxStopAtEmpty is neither true nor false.
    """
    value = next((c.value for c in schema_obj.customProperties or [] if c.property == "xlsxStopAtEmpty"), False)
    if isinstance(value, str) and value.lower() in ("true", "false"):
        value = value.lower() == "true"
    if not isinstance(value, bool):
        raise DataContractException(
            type="xlsx-connection",
            name="invalid_xlsx_stop_at_empty",
            reason=f"The xlsxStopAtEmpty of schema '{schema_obj.name}' is '{value}', but must be true or false.",
        )
    return value


def _cell_value(column: str, sql_type: str, inferred_type: str) -> str:
    """The value of a cell as `sql_type`, NULL if it has none of that type.

    A date read as a number is the Excel serial number of its days, with the time of day as fraction.
    """
    typed, text = f"t.{column}", f"r.{column}"
    read_as_temporal = inferred_type in _TEMPORAL_TYPES
    if sql_type == "VARCHAR":
        return f"COALESCE(CAST({typed} AS VARCHAR), {text})" if read_as_temporal else text
    if sql_type == "BIGINT":
        # TRY_CAST rounds '1.5' to 2, which would hide a fraction in an integer column
        number = f"TRY_CAST({text} AS DOUBLE)"
        return f"CASE WHEN {number} = floor({number}) THEN TRY_CAST({number} AS BIGINT) END"
    if sql_type not in _TEMPORAL_TYPES:
        return f"TRY_CAST({text} AS {sql_type})"
    serial = f"TRY_CAST({text} AS DOUBLE)"
    since_epoch = f"to_milliseconds(CAST(round({serial} * {_MILLISECONDS_PER_DAY}) AS BIGINT))"
    from_serial = {
        "DATE": f"CAST(DATE '{_EXCEL_EPOCH}' + CAST(floor({serial}) AS INTEGER) AS DATE)",
        "TIMESTAMP": f"TIMESTAMP '{_EXCEL_EPOCH}' + {since_epoch}",
        "TIME": f"CAST(TIMESTAMP '{_EXCEL_EPOCH}' + {since_epoch} AS TIME)",
    }[sql_type]
    candidates = [f"TRY_CAST({typed} AS {sql_type})"] if read_as_temporal else []
    candidates += [f"TRY_CAST({text} AS {sql_type})", from_serial]
    return f"COALESCE({', '.join(candidates)})"


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def to_csv_types(schema_obj: SchemaObject) -> dict[Any, str | None] | None:
    if schema_obj is None:
        return None
    columns = {}
    if schema_obj.properties:
        for prop in schema_obj.properties:
            columns[prop.physicalName or prop.name] = convert_to_duckdb_csv_type(prop)
    return columns


def to_parquet_types(schema_obj: SchemaObject) -> dict[Any, str | None] | None:
    """Get proper SQL types for Parquet (preserves decimals, etc.)"""
    if schema_obj is None:
        return None
    columns = {}
    if schema_obj.properties:
        for prop in schema_obj.properties:
            columns[prop.physicalName or prop.name] = convert_to_duckdb(prop)
    return columns


def to_json_types(schema_obj: SchemaObject) -> dict[Any, str | None] | None:
    if schema_obj is None:
        return None
    columns = {}
    if schema_obj.properties:
        for prop in schema_obj.properties:
            columns[prop.physicalName or prop.name] = convert_to_duckdb_json_type(prop)
    return columns


def _get_type(prop: SchemaProperty) -> Optional[str]:
    """Get the type from a schema property. Prefers physicalType for accurate type checking."""
    if prop.physicalType:
        return prop.physicalType
    if prop.logicalType:
        return prop.logicalType
    return None


def add_nested_views(con: "duckdb.DuckDBPyConnection", model_name: str, properties: List[SchemaProperty] | None):
    model_name = model_name.strip('"')
    if properties is None:
        return
    for prop in properties:
        prop_type = _get_type(prop)
        if prop_type is None or prop_type.lower() not in ["array", "object"]:
            continue
        field_type = prop_type.lower()
        if field_type == "array" and prop.items is None:
            continue
        elif field_type == "object" and (prop.properties is None or len(prop.properties) == 0):
            continue

        field_name = prop.physicalName or prop.name
        nested_model_name = f"{model_name}__{field_name}"
        max_depth = 2 if field_type == "array" else 1

        ## if parent field is not required, the nested objects may resolve
        ## to a row of NULLs -- but if the objects themselves have required
        ## fields, this will fail the check.
        where = "" if prop.required else f" WHERE {_quote(field_name)} IS NOT NULL"
        con.sql(f"""
            CREATE VIEW IF NOT EXISTS {_quote(nested_model_name)} AS
            SELECT unnest({_quote(field_name)}, max_depth := {max_depth}) as {_quote(field_name)} FROM {_quote(model_name)} {where}
            """)
        if field_type == "array":
            add_nested_views(con, nested_model_name, prop.items.properties if prop.items else None)
        elif field_type == "object":
            add_nested_views(con, nested_model_name, prop.properties)


def _load_extension(con, name: str, extra: str) -> None:
    import importlib.resources
    import pathlib

    # first try to use locally bundled wheel to support air-gapped environments
    try:
        ext_module = importlib.import_module(f"duckdb_extension_{name}")
        module_path = pathlib.Path(str(importlib.resources.files(ext_module)))
        duckdb_version = con.sql("PRAGMA version;").fetchone()[0]
        extension_file = module_path / "extensions" / duckdb_version / f"{name}.duckdb_extension"

        if extension_file.exists():
            con.sql(f"LOAD '{_sql_literal(extension_file)}'")
            return
    except ImportError:
        pass

    try:
        con.install_extension(name)
        con.load_extension(name)
    except Exception as e:
        raise RuntimeError(
            f"Failed to install the '{name}' DuckDB extension. "
            f"Please install the extension wheel via: pip install 'datacontract-cli[{extra}]'"
        ) from e


def _attach_mysql(
    con,
    host: str,
    port: int,
    user: str,
    password: str,
    database: str | None,
    connect_timeout: int = DEFAULT_CONNECT_TIMEOUT,
) -> None:
    """ATTACH MySQL as ``mysqldb``, read-only.

    The parameters go in a secret: DuckDB echoes an ATTACH string in its errors, and in a
    string a host or database name from the contract could add connection options.
    Read-only so a check cannot change the server. The catalog stays attached
    while the checks run, so DuckDB can push them down to MySQL.
    """
    _wait_for_mysql_greeting(host, port, connect_timeout)
    options = {"HOST": host, "PORT": port, "USER": user, "PASSWORD": password}
    if database:
        options["DATABASE"] = database
    parameters = ", ".join(f"{name} ?" for name in options)
    con.execute(f"CREATE TEMPORARY SECRET mysqldb_login (TYPE mysql, {parameters})", list(options.values()))
    try:
        con.execute("ATTACH '' AS mysqldb (TYPE mysql, SECRET mysqldb_login, READ_ONLY)")
    finally:
        con.execute("DROP TEMPORARY SECRET mysqldb_login")


def _wait_for_mysql_greeting(host: str, port: int, timeout: int) -> None:
    """Fail fast on a MySQL server that does not answer.

    DuckDB's mysql extension has no connect timeout and waits forever for a server that
    accepts the connection but never answers, e.g. on a wrong port. A MySQL server sends
    its handshake as soon as the connection is open, so waiting for the first byte tells
    the two apart. ``localhost`` is skipped: the MySQL client connects there over the
    Unix socket, not TCP.
    """
    from datacontract.model.exceptions import DataContractException
    from datacontract.model.run import ResultEnum

    if host == "localhost":
        return
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            if sock.recv(1):
                return
            reason = f"MySQL server {host}:{port} closed the connection without a handshake."
    except TimeoutError:
        reason = f"MySQL server {host}:{port} did not answer within {timeout} seconds."
    except OSError as e:
        reason = f"Could not connect to MySQL server {host}:{port}: {e}"
    raise DataContractException(
        type="connection",
        name="Connect to mysql",
        result=ResultEnum.error,
        reason=reason,
        engine="datacontract-cli",
    )


def _sql_literal(value) -> str:
    """Escape a value for a single-quoted duckdb string literal.

    Several of these come from the contract rather than the environment —
    `endpointUrl` and the storage account derived from `location` — and a
    contract can be a URL someone else published. A quote in one of those
    would otherwise end the literal and let the rest be parsed as SQL.
    """
    return str(value).replace("'", "''") if value is not None else ""


def setup_s3_connection(con, server: Server, config: Config | None = None):
    """boto3 resolves the credentials because duckdb's ``PROVIDER credential_chain`` cannot read an SSO cache."""
    _load_extension(con, "httpfs", "s3")
    s3_endpoint = "s3.amazonaws.com"
    use_ssl = "true"
    url_style = "vhost"
    if server.endpointUrl is not None:
        url_style = "path"
        s3_endpoint = server.endpointUrl.removeprefix("http://").removeprefix("https://")
        if server.endpointUrl.startswith("http://"):
            use_ssl = "false"

    options = {"ENDPOINT": s3_endpoint, "USE_SSL": use_ssl, "URL_STYLE": url_style}
    credentials = resolve_aws_credentials(config)
    if credentials is not None:
        # duckdb reads from `s3.<this region>.amazonaws.com` for every endpoint of that form, so any other text would
        # name another host. No dot either: `x.s3-website-eu-west-1` is a website, which can redirect. For any other
        # endpoint the region is only part of the signature, and an S3-compatible store may call it anything.
        host = s3_endpoint.lower().rstrip("/") or "s3.amazonaws.com"
        region_in_host = host.startswith("s3.") and host.endswith(".amazonaws.com")
        if region_in_host and credentials.region and not re.fullmatch(r"[A-Za-z0-9-]+", credentials.region):
            raise DataContractException(
                type="connection",
                name="invalid_s3_region",
                reason=f"DATACONTRACT_S3_REGION is {credentials.region!r}, which is not the name of an AWS region.",
                engine="datacontract-cli",
            )
        # No PROVIDER: defaults to `config`, which accepts these explicit keys.
        # (duckdb >=1.5 rejects CREDENTIAL_CHAIN combined with explicit credentials.)
        options |= {
            "KEY_ID": credentials.access_key_id,
            "SECRET": credentials.secret_access_key,
            "REGION": credentials.region,
            "SESSION_TOKEN": credentials.session_token,
        }
    clauses = ", ".join(f"{name} '{_sql_literal(value)}'" for name, value in options.items() if value)
    con.sql(f"CREATE OR REPLACE SECRET s3_secret (TYPE S3, {clauses});")


def setup_gcs_connection(con, server: Server, config: Config):
    _load_extension(con, "httpfs", "gcs")
    key_id = config.get_gcs_key_id(required=True)
    secret = config.get_gcs_secret(required=True)

    con.sql(f"""
    CREATE SECRET gcs_secret (
        TYPE GCS,
        KEY_ID '{_sql_literal(key_id)}',
        SECRET '{_sql_literal(secret)}'
    );
    """)


def setup_azure_connection(con, server: Server, config: Config, untrusted_contract: bool = False):
    tenant_id = config.get_azure_tenant_id()
    client_id = config.get_azure_client_id()
    client_secret = config.get_azure_client_secret()
    use_service_principal = bool(tenant_id and client_id and client_secret)

    if not use_service_principal and untrusted_contract:
        # The credential chain would read with the host's own identity from any account an untrusted contract names
        tenant_id = config.get_azure_tenant_id(required=True)
        client_id = config.get_azure_client_id(required=True)
        client_secret = config.get_azure_client_secret(required=True)

    storage_account = (
        to_azure_storage_account(server.location) if server.type == "azure" and "://" in server.location else None
    )

    _load_extension(con, "azure", "azure")

    if use_service_principal:
        provider = "SERVICE_PRINCIPAL"
        options = {"TENANT_ID": tenant_id, "CLIENT_ID": client_id, "CLIENT_SECRET": client_secret}
    else:
        # No service principal configured: resolve credentials through the Azure credential chain
        # (az cli, env, managed identity, workload identity, ...).
        missing = [
            name
            for name, value in [
                ("DATACONTRACT_AZURE_TENANT_ID", tenant_id),
                ("DATACONTRACT_AZURE_CLIENT_ID", client_id),
                ("DATACONTRACT_AZURE_CLIENT_SECRET", client_secret),
            ]
            if not value
        ]
        if len(missing) == 3:
            logger.info("Using the Azure credential chain")
        else:
            logger.info("Using the Azure credential chain: %s not set", " and ".join(missing))
        provider = "CREDENTIAL_CHAIN"
        options = {"CHAIN": config.get_azure_credential_chain()}

    options["ACCOUNT_NAME"] = storage_account
    clauses = [f"PROVIDER {provider}"] + [f"{name} '{_sql_literal(v)}'" for name, v in options.items() if v]
    con.sql(f"CREATE OR REPLACE SECRET azure_spn (TYPE AZURE, {', '.join(clauses)});")


def to_azure_storage_account(location: str) -> str | None:
    """The storage account of a location whose host is one of Azure storage, such as
    `container@account.dfs.core.windows.net`. ODCS has no field for it. DuckDB sends the Azure login to
    `https://<account>.blob.core.windows.net` for a location that names no account, so any other text here would
    send it elsewhere."""
    match = re.match(rf"[a-z]+://([^/@?#]*@)?([a-z0-9]+){_AZURE_STORAGE_HOST}", location, re.IGNORECASE)
    return match.group(2) if match else None
