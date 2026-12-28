import os
from typing import Dict, List

from open_data_contract_standard.model import OpenDataContractStandard

from datacontract.imports.importer import Importer
from datacontract.imports.odcs_helper import (
    create_odcs,
    create_property,
    create_schema_object,
    create_server,
    report_unmapped_types,
)


class CsvImporter(Importer):
    def import_source(self, source: str, import_args: dict) -> OpenDataContractStandard:
        return import_csv(source)


def import_csv(source: str) -> OpenDataContractStandard:
    """Import a CSV file and create an ODCS data contract."""
    try:
        import duckdb
    except ImportError:
        raise ImportError("duckdb is required for CSV import. Install with: pip install datacontract-cli[duckdb]")

    from datacontract.engines.ibis.connections.duckdb_connection import _quote, _sql_literal

    # use the file name as table name
    table_name = os.path.splitext(os.path.basename(source))[0]
    table, location = _quote(table_name), _sql_literal(source)

    # use duckdb to auto detect format, columns, etc.
    con = duckdb.connect(database=":memory:")
    con.sql(
        f"""CREATE TABLE {table} AS SELECT * FROM read_csv_auto('{location}', hive_partitioning=1, auto_type_candidates = ['BOOLEAN', 'INTEGER', 'BIGINT', 'DOUBLE', 'VARCHAR']);"""
    )
    dialect = con.sql(f"SELECT * FROM sniff_csv('{location}', sample_size = 1000);").fetchnumpy()
    tbl = con.table(table_name)

    odcs = create_odcs()

    delimiter = None if dialect is None else dialect["Delimiter"][0]

    if dialect is not None:
        dc_types = [map_type_from_duckdb(x["type"]) for x in dialect["Columns"][0]]
    else:
        dc_types = [map_type_from_duckdb(str(x)) for x in tbl.dtypes]

    # Add server
    odcs.servers = [
        create_server(
            name="production",
            server_type="local",
            path=source,
            format="csv",
        )
    ]
    # Set delimiter as custom property on server if needed
    if delimiter:
        from open_data_contract_standard.model import CustomProperty

        odcs.servers[0].customProperties = [CustomProperty(property="delimiter", value=delimiter)]

    rowcount = tbl.shape[0]

    tallies = dict()
    for row in tbl.describe().fetchall():
        if row[0] not in ["count", "max", "min"]:
            continue
        for i in range(tbl.shape[1]):
            tallies[(row[0], tbl.columns[i])] = row[i + 1] if row[0] != "count" else int(row[i + 1])

    samples: Dict[str, List] = dict()
    for i in range(tbl.shape[1]):
        field_name = tbl.columns[i]
        if tallies[("count", field_name)] > 0 and tbl.dtypes[i] not in ["BOOLEAN", "BLOB"]:
            sql = f"""SELECT DISTINCT {_quote(field_name)} FROM {table} WHERE {_quote(field_name)} IS NOT NULL USING SAMPLE 5 ROWS;"""
            samples[field_name] = [x[0] for x in con.sql(sql).fetchall()]

    formats: Dict[str, str] = dict()
    for i in range(tbl.shape[1]):
        field_name = tbl.columns[i]
        if tallies[("count", field_name)] > 0 and tbl.dtypes[i] == "VARCHAR":
            sql = f"""SELECT
              count_if({_quote(field_name)} IS NOT NULL) as count,
              count_if(regexp_matches({_quote(field_name)}, '^[\\w-\\.]+@([\\w-]+\\.)+[\\w-]{{2,4}}$')) as email,
              count_if(regexp_matches({_quote(field_name)}, '^[[a-z0-9]{{8}}-?[a-z0-9]{{4}}-?[a-z0-9]{{4}}-?[a-z0-9]{{4}}-?[a-z0-9]{{12}}]')) as uuid
              FROM {table};
              """
            res = con.sql(sql).fetchone()
            if res[1] == res[0]:
                formats[field_name] = "email"
            elif res[2] == res[0]:
                formats[field_name] = "uuid"

    properties = []
    for i in range(tbl.shape[1]):
        field_name = tbl.columns[i]
        dc_type = dc_types[i]

        # specifying "integer" rather than "bigint" looks nicer
        if (
            dc_type == "integer"
            and tallies[("max", field_name)] <= 2147483647
            and tallies[("min", field_name)] >= -2147483648
        ):
            dc_type = "integer"

        format_val = formats.get(field_name, None)
        required = tallies[("count", field_name)] == rowcount

        unique = None
        if dc_type not in ["boolean", "array"]:
            distinct_values = con.sql(f"SELECT count(DISTINCT {_quote(field_name)}) FROM {table}").fetchone()[0]
            if distinct_values > 0 and distinct_values == tallies[("count", field_name)]:
                unique = True

        examples = samples.get(field_name, None)

        minimum = None
        maximum = None
        if dc_type in ["integer", "number"]:
            minimum = tallies[("min", field_name)]
            maximum = tallies[("max", field_name)]

        prop = create_property(
            name=field_name,
            logical_type=dc_type,
            physical_type=str(tbl.dtypes[i]),
            required=required if required else None,
            unique=unique,
            examples=examples,
            minimum=minimum,
            maximum=maximum,
            format=format_val if format_val else None,
        )
        properties.append(prop)

    schema_obj = create_schema_object(
        name=table_name,
        physical_type="table",
        description="Generated model of " + source,
        properties=properties,
    )

    odcs.schema_ = [schema_obj]
    report_unmapped_types(odcs, fallback="string")

    return odcs


_duck_db_types = {
    "BOOLEAN": "boolean",
    "BLOB": "array",
    "TINYINT": "integer",
    "SMALLINT": "integer",
    "INTEGER": "integer",
    "BIGINT": "integer",
    "UTINYINT": "integer",
    "USMALLINT": "integer",
    "UINTEGER": "integer",
    "UBIGINT": "integer",
    "HUGEINT": "integer",
    "UHUGEINT": "integer",
    "FLOAT": "number",
    "DOUBLE": "number",
    "DECIMAL": "number",
    "VARCHAR": "string",
    "UUID": "string",
    "JSON": "object",
    "DATE": "date",
    "TIME": "time",
    "TIME WITH TIME ZONE": "time",
    "TIMESTAMP": "timestamp",
    "TIMESTAMP WITH TIME ZONE": "timestamp",
    "TIMESTAMP_S": "timestamp",
    "TIMESTAMP_MS": "timestamp",
    "TIMESTAMP_NS": "timestamp",
}


def map_type_from_duckdb(sql_type: None | str) -> str | None:
    """Map DuckDB type to ODCS logical type, or None if the type has no mapping."""
    if sql_type is None:
        return None

    # DECIMAL(10,2) -> DECIMAL
    sql_type_normed = sql_type.upper().strip().split("(")[0].strip()
    return _duck_db_types.get(sql_type_normed)
