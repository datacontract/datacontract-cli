import sys
from pathlib import Path
from typing import List, Optional

import typer
from rich.console import Console
from rich.prompt import Prompt
from typing_extensions import Annotated

from datacontract.cli import OrderedCommandsWithMigrationHints, debug_option, enable_debug_logging
from datacontract.config import cli_config
from datacontract.data_contract import DataContract
from datacontract.imports.sql_importer import SqlDialect

console = Console()

import_app = typer.Typer(cls=OrderedCommandsWithMigrationHints, no_args_is_help=True)

# ---------------------------------------------------------------------------
# Shared option type aliases
# ---------------------------------------------------------------------------
output_option = Annotated[
    Optional[Path],
    typer.Option(
        help="File path where the Data Contract will be saved. If not provided, it will be printed to stdout."
    ),
]
database_option = Annotated[
    Optional[str],
    typer.Option("--database", help="The database name."),
]
schema_option = Annotated[
    Optional[str],
    typer.Option("--json-schema", help="The location (url or path) of the ODCS JSON Schema"),
]
owner_option = Annotated[
    Optional[str], typer.Option(help="The owner or team responsible for managing the data contract.")
]
id_option = Annotated[Optional[str], typer.Option(help="The identifier for the data contract.")]
examples_option = Annotated[
    bool,
    typer.Option("--examples/--no-examples", help="Include example values in the data contract."),
]
data_examples_option = Annotated[
    bool,
    typer.Option("--examples/--no-examples", help="Include example values from the file in the data contract."),
]
merge_option = Annotated[
    Optional[str],
    typer.Option(
        help="Path or URL to an existing data contract to merge with. "
        "Existing tables are re-imported with up-to-date structure from the source while preserving metadata, "
        "and any additional tables specified via --table are added.",
    ),
]


def _write_result(result, output: Optional[Path]):
    if output is None:
        console.print(result.to_yaml(), markup=False, soft_wrap=True)
    else:
        with output.open(mode="w", encoding="utf-8") as f:
            f.write(result.to_yaml())
        console.print(f"Written result to {output}")


# ---------------------------------------------------------------------------
# Import subcommands
# ---------------------------------------------------------------------------


@import_app.command(
    name="sql",
    epilog="Example: datacontract import sql --source ddl.sql --dialect postgres --output datacontract.yaml",
)
def import_sql(
    source: Annotated[Optional[str], typer.Option(help="Path to the SQL DDL file.")] = None,
    dialect: Annotated[
        Optional[SqlDialect],
        typer.Option(help="The SQL dialect."),
    ] = None,
    merge: merge_option = None,
    output: output_option = None,
    schema: schema_option = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import a data contract from a SQL DDL file."""
    enable_debug_logging(debug)
    result = DataContract.import_from_source(
        config=cli_config(),
        format="sql",
        source=source,
        merge=merge,
        schema=schema,
        dialect=dialect.value if dialect is not None else None,
        owner=owner,
        id=id,
    )
    _write_result(result, output)


@import_app.command(
    name="avro",
    epilog="Example: datacontract import avro --source schema.avsc --output datacontract.yaml",
)
def import_avro(
    source: Annotated[Optional[str], typer.Option(help="Path to the Avro schema file.")] = None,
    merge: merge_option = None,
    output: output_option = None,
    schema: schema_option = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import a data contract from an Avro schema file."""
    enable_debug_logging(debug)
    result = DataContract.import_from_source(
        config=cli_config(), format="avro", source=source, merge=merge, schema=schema, owner=owner, id=id
    )
    _write_result(result, output)


@import_app.command(
    name="dbt",
    epilog="Example: datacontract import dbt --source manifest.json --output datacontract.yaml",
)
def import_dbt(
    source: Annotated[Optional[str], typer.Option(help="Path to the dbt manifest.json file.")] = None,
    model: Annotated[
        Optional[List[str]],
        typer.Option(
            help="List of models names to import from the dbt manifest file (repeat for multiple models names, leave empty for all models in the dataset)."
        ),
    ] = None,
    merge: merge_option = None,
    output: output_option = None,
    schema: schema_option = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import a data contract from a dbt manifest file."""
    enable_debug_logging(debug)
    result = DataContract.import_from_source(
        config=cli_config(),
        format="dbt",
        source=source,
        merge=merge,
        schema=schema,
        dbt_model=model,
        owner=owner,
        id=id,
    )
    _write_result(result, output)


@import_app.command(
    name="dbml",
    epilog="Example: datacontract import dbml --source schema.dbml --output datacontract.yaml",
)
def import_dbml(
    source: Annotated[Optional[str], typer.Option(help="Path to the DBML file.")] = None,
    schema: Annotated[
        Optional[List[str]],
        typer.Option(
            "--dbml-schema",
            help="List of schema names to import from the DBML file (repeat for multiple schema names, leave empty for all tables in the file).",
        ),
    ] = None,
    table: Annotated[
        Optional[List[str]],
        typer.Option(
            "--dbml-table",
            help="List of table names to import from the DBML file (repeat for multiple table names, leave empty for all tables in the file).",
        ),
    ] = None,
    merge: merge_option = None,
    output: output_option = None,
    odcs_schema: Annotated[
        Optional[str], typer.Option("--json-schema", help="The location (url or path) of the ODCS JSON Schema")
    ] = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import a data contract from a DBML file."""
    enable_debug_logging(debug)
    result = DataContract.import_from_source(
        config=cli_config(),
        format="dbml",
        source=source,
        merge=merge,
        schema=odcs_schema,
        dbml_schema=schema,
        dbml_table=table,
        owner=owner,
        id=id,
    )
    _write_result(result, output)


@import_app.command(
    name="glue",
    epilog="Example: datacontract import glue --database my_database --table orders --output datacontract.yaml",
)
def import_glue(
    database: Annotated[Optional[str], typer.Option(help="Name of the AWS Glue database.")] = None,
    table: Annotated[
        Optional[List[str]],
        typer.Option(
            help="List of table ids to import from the Glue Database (repeat for multiple table ids, leave empty for all tables in the dataset)."
        ),
    ] = None,
    merge: merge_option = None,
    output: output_option = None,
    schema: schema_option = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import a data contract from AWS Glue."""
    enable_debug_logging(debug)
    result = DataContract.import_from_source(
        config=cli_config(),
        format="glue",
        source=database,
        merge=merge,
        schema=schema,
        glue_table=table,
        owner=owner,
        id=id,
    )
    _write_result(result, output)


@import_app.command(
    name="bigquery",
    epilog="Example: datacontract import bigquery --project my-project --dataset my_dataset --output datacontract.yaml",
)
def import_bigquery(
    source: Annotated[
        Optional[str],
        typer.Option(
            help="Path to a BigQuery schema JSON file. If omitted, imports from the BigQuery API using --project/--dataset/--table."
        ),
    ] = None,
    project: Annotated[Optional[str], typer.Option(help="The BigQuery project id.")] = None,
    dataset: Annotated[Optional[str], typer.Option(help="The BigQuery dataset id.")] = None,
    table: Annotated[
        Optional[List[str]],
        typer.Option(
            help="List of table ids to import from the BigQuery API (repeat for multiple table ids, leave empty for all tables in the dataset)."
        ),
    ] = None,
    table_valued_function: Annotated[
        Optional[List[str]],
        typer.Option(
            help="List of table function ids to import from the BigQuery API (repeat for multiple table function ids)."
        ),
    ] = None,
    include_table_valued_functions: Annotated[
        bool,
        typer.Option(help="Also import all table functions of the dataset from the BigQuery API."),
    ] = False,
    merge: merge_option = None,
    output: output_option = None,
    schema: schema_option = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import a data contract from BigQuery."""
    enable_debug_logging(debug)
    if table_valued_function and include_table_valued_functions:
        raise typer.BadParameter("Use either --table-valued-function or --include-table-valued-functions, not both.")
    result = DataContract.import_from_source(
        config=cli_config(),
        format="bigquery",
        source=source,
        merge=merge,
        schema=schema,
        bigquery_project=project,
        bigquery_dataset=dataset,
        bigquery_table=table,
        bigquery_table_valued_function=table_valued_function,
        bigquery_include_table_valued_functions=include_table_valued_functions,
        owner=owner,
        id=id,
    )
    _write_result(result, output)


databricks_source_option = Annotated[
    Optional[str],
    typer.Option(
        help="Path to a Unity Catalog TableInfo JSON file. If omitted, imports from the Unity API using --table."
    ),
]
databricks_table_option = Annotated[
    Optional[List[str]],
    typer.Option(help="Full name of a table in the Unity Catalog (repeat for multiple tables)."),
]


@import_app.command(
    name="databricks",
    epilog="Example: datacontract import databricks --table catalog.schema.my_table --output datacontract.yaml",
)
def import_databricks(
    source: databricks_source_option = None,
    table: databricks_table_option = None,
    merge: merge_option = None,
    output: output_option = None,
    schema: schema_option = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import a data contract from Databricks Unity Catalog."""
    enable_debug_logging(debug)
    result = DataContract.import_from_source(
        config=cli_config(),
        format="databricks",
        source=source,
        merge=merge,
        schema=schema,
        unity_table_full_name=table,
        owner=owner,
        id=id,
    )
    _write_result(result, output)


# `unity` predates the `databricks` name and stays working; hidden so the help
# lists one name for one importer.
@import_app.command(
    name="unity",
    hidden=True,
    epilog="Example: datacontract import databricks --table catalog.schema.my_table --output datacontract.yaml",
)
def import_unity(
    source: databricks_source_option = None,
    table: databricks_table_option = None,
    merge: merge_option = None,
    output: output_option = None,
    schema: schema_option = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import a data contract from Databricks Unity Catalog (alias of `import databricks`)."""
    import_databricks(
        source=source, table=table, merge=merge, output=output, schema=schema, owner=owner, id=id, debug=debug
    )


@import_app.command(
    name="jsonschema",
    epilog="Example: datacontract import jsonschema --source schema.json --output datacontract.yaml",
)
def import_jsonschema(
    source: Annotated[Optional[str], typer.Option(help="Path to the JSON Schema file.")] = None,
    examples: examples_option = True,
    merge: merge_option = None,
    output: output_option = None,
    schema: schema_option = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import a data contract from a JSON Schema file."""
    enable_debug_logging(debug)
    result = DataContract.import_from_source(
        config=cli_config(),
        format="jsonschema",
        source=source,
        merge=merge,
        schema=schema,
        owner=owner,
        id=id,
        examples=examples,
    )
    _write_result(result, output)


@import_app.command(
    name="xsd",
    epilog="Example: datacontract import xsd --source schema.xsd --output datacontract.yaml",
)
def import_xsd(
    source: Annotated[Optional[str], typer.Option(help="Path to the XML Schema (XSD) file.")] = None,
    merge: merge_option = None,
    output: output_option = None,
    schema: schema_option = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import a data contract from an XML Schema (XSD) file."""
    enable_debug_logging(debug)
    result = DataContract.import_from_source(
        config=cli_config(), format="xsd", source=source, merge=merge, schema=schema, owner=owner, id=id
    )
    _write_result(result, output)


@import_app.command(
    name="json",
    epilog="Example: datacontract import json --source data.json --output datacontract.yaml",
)
def import_json(
    source: Annotated[Optional[str], typer.Option(help="Path to the JSON data file.")] = None,
    examples: data_examples_option = True,
    merge: merge_option = None,
    output: output_option = None,
    schema: schema_option = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import a data contract from a JSON file."""
    enable_debug_logging(debug)
    result = DataContract.import_from_source(
        config=cli_config(),
        format="json",
        source=source,
        merge=merge,
        schema=schema,
        owner=owner,
        id=id,
        examples=examples,
    )
    _write_result(result, output)


@import_app.command(
    name="odcs",
    epilog="Example: datacontract import odcs --source odcs-contract.yaml --output datacontract.yaml",
)
def import_odcs(
    source: Annotated[Optional[str], typer.Option(help="Path to the ODCS data contract file.")] = None,
    examples: examples_option = True,
    merge: merge_option = None,
    output: output_option = None,
    schema: schema_option = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import a data contract from an ODCS file."""
    enable_debug_logging(debug)
    result = DataContract.import_from_source(
        config=cli_config(),
        format="odcs",
        source=source,
        merge=merge,
        schema=schema,
        owner=owner,
        id=id,
        examples=examples,
    )
    _write_result(result, output)


@import_app.command(
    name="parquet",
    epilog="Example: datacontract import parquet --source data.parquet --output datacontract.yaml",
)
def import_parquet(
    source: Annotated[Optional[str], typer.Option(help="Path to the Parquet file.")] = None,
    merge: merge_option = None,
    output: output_option = None,
    schema: schema_option = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import a data contract from a Parquet file."""
    enable_debug_logging(debug)
    result = DataContract.import_from_source(
        config=cli_config(), format="parquet", source=source, merge=merge, schema=schema, owner=owner, id=id
    )
    _write_result(result, output)


@import_app.command(
    name="csv",
    epilog="Example: datacontract import csv --source data.csv --output datacontract.yaml",
)
def import_csv(
    source: Annotated[Optional[str], typer.Option(help="Path to the CSV file.")] = None,
    examples: data_examples_option = True,
    merge: merge_option = None,
    output: output_option = None,
    schema: schema_option = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import a data contract from a CSV file."""
    enable_debug_logging(debug)
    result = DataContract.import_from_source(
        config=cli_config(),
        format="csv",
        source=source,
        merge=merge,
        schema=schema,
        owner=owner,
        id=id,
        examples=examples,
    )
    _write_result(result, output)


@import_app.command(
    name="protobuf",
    epilog="Example: datacontract import protobuf --source schema.proto --output datacontract.yaml",
)
def import_protobuf(
    source: Annotated[Optional[str], typer.Option(help="Path to the Protobuf .proto file.")] = None,
    merge: merge_option = None,
    output: output_option = None,
    schema: schema_option = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import a data contract from a Protobuf schema file."""
    enable_debug_logging(debug)
    result = DataContract.import_from_source(
        config=cli_config(), format="protobuf", source=source, merge=merge, schema=schema, owner=owner, id=id
    )
    _write_result(result, output)


@import_app.command(
    name="pydantic-model",
    epilog="Example: datacontract import pydantic-model --source models.py --output datacontract.yaml",
)
def import_pydantic_model(
    source: Annotated[Optional[str], typer.Option(help="Path to the Python file defining the Pydantic models.")] = None,
    examples: examples_option = True,
    merge: merge_option = None,
    output: output_option = None,
    schema: schema_option = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import a data contract from Pydantic models."""
    enable_debug_logging(debug)
    result = DataContract.import_from_source(
        config=cli_config(),
        format="pydantic-model",
        source=source,
        merge=merge,
        schema=schema,
        owner=owner,
        id=id,
        examples=examples,
    )
    _write_result(result, output)


@import_app.command(
    name="spark",
    epilog="Example: datacontract import spark --tables orders,customers --output datacontract.yaml",
)
def import_spark(
    tables: Annotated[
        Optional[str],
        typer.Option(help="Comma-separated list of Spark table names to import from the current Spark session."),
    ] = None,
    merge: merge_option = None,
    output: output_option = None,
    schema: schema_option = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import a data contract from a Spark schema."""
    enable_debug_logging(debug)
    result = DataContract.import_from_source(
        config=cli_config(), format="spark", source=tables, merge=merge, schema=schema, owner=owner, id=id
    )
    _write_result(result, output)


@import_app.command(
    name="iceberg",
    epilog="Examples: datacontract import iceberg --source schema.json --table orders --output datacontract.yaml; "
    "datacontract import iceberg --catalog-url https://polaris.example.com/api/catalog --namespace sales --table orders",
)
def import_iceberg(
    source: Annotated[
        Optional[str], typer.Option(help="Path to the Iceberg schema JSON file. Omit to read from a REST catalog.")
    ] = None,
    table: Annotated[
        Optional[str],
        typer.Option(
            help="Table name to assign to the model created from the Iceberg schema, or the table to load from the catalog."
        ),
    ] = None,
    catalog_url: Annotated[
        Optional[str],
        typer.Option(help="REST catalog endpoint to load the table from (DATACONTRACT_ICEBERG_CATALOG_URL)."),
    ] = None,
    catalog: Annotated[Optional[str], typer.Option(help="Name of the catalog (DATACONTRACT_ICEBERG_CATALOG).")] = None,
    namespace: Annotated[
        Optional[str], typer.Option(help="Namespace of the table in the catalog (DATACONTRACT_ICEBERG_NAMESPACE).")
    ] = None,
    warehouse: Annotated[
        Optional[str], typer.Option(help="Warehouse passed to the catalog (DATACONTRACT_ICEBERG_WAREHOUSE).")
    ] = None,
    merge: merge_option = None,
    output: output_option = None,
    schema: schema_option = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import a data contract from an Iceberg schema file or a REST catalog."""
    enable_debug_logging(debug)
    result = DataContract.import_from_source(
        config=cli_config(),
        format="iceberg",
        source=source,
        merge=merge,
        schema=schema,
        iceberg_table=table,
        iceberg_catalog_url=catalog_url,
        iceberg_catalog=catalog,
        iceberg_namespace=namespace,
        iceberg_warehouse=warehouse,
        owner=owner,
        id=id,
    )
    _write_result(result, output)


@import_app.command(
    name="excel",
    epilog="Example: datacontract import excel --source datacontract.xlsx --output datacontract.yaml",
)
def import_excel(
    source: Annotated[Optional[str], typer.Option(help="Path to the Excel file.")] = None,
    examples: examples_option = True,
    merge: merge_option = None,
    output: output_option = None,
    schema: schema_option = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import a data contract from an Excel file."""
    enable_debug_logging(debug)
    result = DataContract.import_from_source(
        config=cli_config(),
        format="excel",
        source=source,
        merge=merge,
        schema=schema,
        owner=owner,
        id=id,
        examples=examples,
    )
    _write_result(result, output)


@import_app.command(
    name="powerbi",
    epilog="Example: datacontract import powerbi --source SemanticModel.pbit --output datacontract.yaml",
)
def import_powerbi(
    source: Annotated[
        Optional[str], typer.Option(help="Path to a Power BI .pbit, .bim, or .json semantic model file.")
    ] = None,
    merge: merge_option = None,
    output: output_option = None,
    schema: schema_option = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import a data contract from a Power BI semantic model (.pbit, .bim, or .json) file."""
    enable_debug_logging(debug)
    result = DataContract.import_from_source(
        config=cli_config(), format="powerbi", source=source, merge=merge, schema=schema, owner=owner, id=id
    )
    _write_result(result, output)


@import_app.command(
    name="snowflake",
    epilog="Example: datacontract import snowflake --source account --database DEMO_DB --schema PUBLIC --output datacontract.yaml",
)
def import_snowflake(
    source: Annotated[Optional[str], typer.Option(help="Snowflake account name.")] = None,
    merge: merge_option = None,
    output: output_option = None,
    database: database_option = None,
    schema: Annotated[Optional[str], typer.Option("--schema", help="Snowflake schema name.")] = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import a data contract from a Snowflake workspace."""
    enable_debug_logging(debug)
    result = DataContract.import_from_source(
        config=cli_config(),
        format="snowflake",
        source=source,
        merge=merge,
        database=database,
        schema=schema,
        owner=owner,
        id=id,
    )
    _write_result(result, output)


@import_app.command(
    name="redshift",
    epilog="Example: datacontract import redshift --source my-cluster.abc123.us-east-1.redshift.amazonaws.com --database dev --schema public --output datacontract.yaml",
)
def import_redshift(
    source: Annotated[
        Optional[str], typer.Option(help="The Redshift endpoint host of the cluster or serverless workgroup.")
    ] = None,
    port: Annotated[Optional[int], typer.Option(help="The Redshift port (default 5439).")] = None,
    database: database_option = None,
    schema: Annotated[Optional[str], typer.Option("--schema", help="The Redshift schema name.")] = None,
    table: Annotated[
        Optional[List[str]],
        typer.Option(help="Name of a table to import (repeat for multiple tables, omit for all tables in the schema)."),
    ] = None,
    merge: merge_option = None,
    output: output_option = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import a data contract from an Amazon Redshift schema."""
    enable_debug_logging(debug)
    result = DataContract.import_from_source(
        config=cli_config(),
        format="redshift",
        source=source,
        merge=merge,
        port=port,
        database=database,
        schema=schema,
        redshift_table=table,
        owner=owner,
        id=id,
    )
    _write_result(result, output)


@import_app.command(
    name="postgres",
    epilog="Example: datacontract import postgres --source localhost --database postgres --schema public --output datacontract.yaml",
)
def import_postgres(
    source: Annotated[Optional[str], typer.Option(help="The host of the Postgres server.")] = None,
    port: Annotated[Optional[int], typer.Option(help="The Postgres port (default 5432).")] = None,
    database: database_option = None,
    schema: Annotated[
        Optional[str], typer.Option("--schema", help="The Postgres schema name (default public).")
    ] = None,
    table: Annotated[
        Optional[List[str]],
        typer.Option(help="Name of a table to import (repeat for multiple tables, omit for all tables in the schema)."),
    ] = None,
    merge: merge_option = None,
    output: output_option = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import a data contract from a Postgres schema."""
    enable_debug_logging(debug)
    result = DataContract.import_from_source(
        config=cli_config(),
        format="postgres",
        source=source,
        merge=merge,
        port=port,
        database=database,
        schema=schema,
        postgres_table=table,
        owner=owner,
        id=id,
    )
    _write_result(result, output)


@import_app.command(
    name="gcs",
    epilog="Example: datacontract import gcs --source s3://my-bucket/orders/*.json --output datacontract.yaml",
)
def import_gcs(
    source: Annotated[
        Optional[str],
        typer.Option(help="The location of the files. duckdb reads GCS over the S3-compatible endpoint, so use s3://."),
    ] = None,
    format: Annotated[
        Optional[str], typer.Option(help="File format: json, csv, parquet or delta (inferred from the suffix).")
    ] = None,
    delimiter: Annotated[
        Optional[str], typer.Option(help="For JSON: new_line, array or none. Detected automatically when omitted.")
    ] = None,
    merge: merge_option = None,
    output: output_option = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import a data contract from files in Google Cloud Storage."""
    enable_debug_logging(debug)
    result = DataContract.import_from_source(
        config=cli_config(),
        format="gcs",
        source=source,
        merge=merge,
        file_format=format,
        delimiter=delimiter,
        owner=owner,
        id=id,
    )
    _write_result(result, output)


@import_app.command(
    name="adls",
    epilog="Example: datacontract import adls --source abfss://my-container/orders/*.json --output datacontract.yaml",
)
def import_adls(
    source: Annotated[
        Optional[str], typer.Option(help="The location of the files, e.g. abfss://my-container/orders/*.json.")
    ] = None,
    format: Annotated[
        Optional[str], typer.Option(help="File format: json, csv, parquet or delta (inferred from the suffix).")
    ] = None,
    delimiter: Annotated[
        Optional[str], typer.Option(help="For JSON: new_line, array or none. Detected automatically when omitted.")
    ] = None,
    merge: merge_option = None,
    output: output_option = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import a data contract from files in Azure Blob Storage / ADLS."""
    enable_debug_logging(debug)
    result = DataContract.import_from_source(
        config=cli_config(),
        format="adls",
        source=source,
        merge=merge,
        file_format=format,
        delimiter=delimiter,
        owner=owner,
        id=id,
    )
    _write_result(result, output)


@import_app.command(
    name="trino",
    epilog="Example: datacontract import trino --source localhost --catalog my_catalog --schema my_schema --output datacontract.yaml",
)
def import_trino(
    source: Annotated[Optional[str], typer.Option(help="The host of the Trino coordinator.")] = None,
    port: Annotated[Optional[int], typer.Option(help="The Trino port (default 8080).")] = None,
    catalog: Annotated[Optional[str], typer.Option(help="The Trino catalog.")] = None,
    schema: Annotated[Optional[str], typer.Option("--schema", help="The Trino schema.")] = None,
    table: Annotated[
        Optional[List[str]],
        typer.Option(help="Name of a table to import (repeat for multiple tables, omit for all tables)."),
    ] = None,
    merge: merge_option = None,
    output: output_option = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import a data contract from a Trino catalog."""
    enable_debug_logging(debug)
    result = DataContract.import_from_source(
        config=cli_config(),
        format="trino",
        source=source,
        merge=merge,
        port=port,
        catalog=catalog,
        schema=schema,
        trino_table=table,
        owner=owner,
        id=id,
    )
    _write_result(result, output)


@import_app.command(
    name="oracle",
    epilog="Example: datacontract import oracle --source localhost --service-name XEPDB1 --schema ADMIN --output datacontract.yaml",
)
def import_oracle(
    source: Annotated[Optional[str], typer.Option(help="The host of the Oracle database.")] = None,
    port: Annotated[Optional[int], typer.Option(help="The Oracle port (default 1521).")] = None,
    service_name: Annotated[Optional[str], typer.Option(help="The Oracle service name, e.g. XEPDB1.")] = None,
    schema: Annotated[
        Optional[str], typer.Option("--schema", help="The owning schema, e.g. ADMIN (Oracle upper-cases it).")
    ] = None,
    table: Annotated[
        Optional[List[str]],
        typer.Option(help="Name of a table to import (repeat for multiple tables, omit for all tables)."),
    ] = None,
    merge: merge_option = None,
    output: output_option = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import a data contract from an Oracle database."""
    enable_debug_logging(debug)
    result = DataContract.import_from_source(
        config=cli_config(),
        format="oracle",
        source=source,
        merge=merge,
        port=port,
        service_name=service_name,
        schema=schema,
        oracle_table=table,
        owner=owner,
        id=id,
    )
    _write_result(result, output)


@import_app.command(
    name="sqlserver",
    epilog="Example: datacontract import sqlserver --source localhost --database mydb --output datacontract.yaml",
)
def import_sqlserver(
    source: Annotated[Optional[str], typer.Option(help="The host of the SQL Server instance.")] = None,
    port: Annotated[Optional[int], typer.Option(help="The SQL Server port (default 1433).")] = None,
    database: database_option = None,
    schema: Annotated[Optional[str], typer.Option("--schema", help="The schema name (default dbo).")] = None,
    table: Annotated[
        Optional[List[str]],
        typer.Option(help="Name of a table to import (repeat for multiple tables, omit for all tables)."),
    ] = None,
    merge: merge_option = None,
    output: output_option = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import a data contract from a SQL Server database."""
    enable_debug_logging(debug)
    result = DataContract.import_from_source(
        config=cli_config(),
        format="sqlserver",
        source=source,
        merge=merge,
        port=port,
        database=database,
        schema=schema,
        sqlserver_table=table,
        owner=owner,
        id=id,
    )
    _write_result(result, output)


@import_app.command(
    name="mysql",
    epilog="Example: datacontract import mysql --source localhost --database mydb --output datacontract.yaml",
)
def import_mysql(
    source: Annotated[Optional[str], typer.Option(help="The host of the MySQL server.")] = None,
    port: Annotated[Optional[int], typer.Option(help="The MySQL port (default 3306).")] = None,
    database: database_option = None,
    table: Annotated[
        Optional[List[str]],
        typer.Option(help="Name of a table to import (repeat for multiple tables, omit for all tables)."),
    ] = None,
    merge: merge_option = None,
    output: output_option = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import a data contract from a MySQL database."""
    enable_debug_logging(debug)
    result = DataContract.import_from_source(
        config=cli_config(),
        format="mysql",
        source=source,
        merge=merge,
        port=port,
        database=database,
        mysql_table=table,
        owner=owner,
        id=id,
    )
    _write_result(result, output)


@import_app.command(
    name="clickhouse",
    epilog="Example: datacontract import clickhouse --source localhost --database default --output datacontract.yaml",
)
def import_clickhouse(
    source: Annotated[Optional[str], typer.Option(help="The host of the ClickHouse server.")] = None,
    port: Annotated[Optional[int], typer.Option(help="The ClickHouse HTTP port (default 8123).")] = None,
    database: database_option = None,
    table: Annotated[
        Optional[List[str]],
        typer.Option(help="Name of a table to import (repeat for multiple tables, omit for all tables)."),
    ] = None,
    merge: merge_option = None,
    output: output_option = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import a data contract from a ClickHouse database."""
    enable_debug_logging(debug)
    result = DataContract.import_from_source(
        config=cli_config(),
        format="clickhouse",
        source=source,
        merge=merge,
        port=port,
        database=database,
        clickhouse_table=table,
        owner=owner,
        id=id,
    )
    _write_result(result, output)


@import_app.command(
    name="hive",
    epilog="Example: datacontract import hive --source localhost --database default --output datacontract.yaml",
)
def import_hive(
    source: Annotated[Optional[str], typer.Option(help="The host of the HiveServer2.")] = None,
    port: Annotated[Optional[int], typer.Option(help="The HiveServer2 port (default 10000).")] = None,
    database: database_option = None,
    table: Annotated[
        Optional[List[str]],
        typer.Option(help="Name of a table to import (repeat for multiple tables, omit for all tables)."),
    ] = None,
    merge: merge_option = None,
    output: output_option = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import a data contract from a Hive database."""
    enable_debug_logging(debug)
    result = DataContract.import_from_source(
        config=cli_config(),
        format="hive",
        source=source,
        merge=merge,
        port=port,
        database=database,
        hive_table=table,
        owner=owner,
        id=id,
    )
    _write_result(result, output)


@import_app.command(
    name="dremio",
    epilog="Example: datacontract import dremio --source localhost --schema lake.sales.marts --output datacontract.yaml",
)
def import_dremio(
    source: Annotated[Optional[str], typer.Option(help="The host of the Dremio web console and REST API.")] = None,
    port: Annotated[Optional[int], typer.Option(help="The port of the Dremio REST API (default 9047).")] = None,
    schema: Annotated[
        Optional[str],
        typer.Option(
            "--schema",
            help="The path of the source, space or folder, its names separated by periods, e.g. lake.sales.marts. "
            'A name with a period of its own goes in double quotes: $scratch."bucket.v1".raw',
        ),
    ] = None,
    table: Annotated[
        Optional[List[str]],
        typer.Option(help="Name of a table or view to import (repeat for multiple, omit for all in the path)."),
    ] = None,
    merge: merge_option = None,
    output: output_option = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import a data contract from the tables and views in a Dremio source, space or folder."""
    enable_debug_logging(debug)
    result = DataContract.import_from_source(
        config=cli_config(),
        format="dremio",
        source=source,
        merge=merge,
        port=port,
        schema=schema,
        dremio_table=table,
        owner=owner,
        id=id,
    )
    _write_result(result, output)


@import_app.command(
    name="s3",
    epilog="Example: datacontract import s3 --source s3://my-bucket/orders/*.json --output datacontract.yaml",
)
def import_s3(
    source: Annotated[
        Optional[str], typer.Option(help="The S3 location of the files, e.g. s3://my-bucket/orders/*.json.")
    ] = None,
    format: Annotated[
        Optional[str], typer.Option(help="File format: json, csv, parquet or delta (inferred from the suffix).")
    ] = None,
    delimiter: Annotated[
        Optional[str], typer.Option(help="For JSON: new_line, array or none. Detected automatically when omitted.")
    ] = None,
    endpoint_url: Annotated[
        Optional[str], typer.Option(help="Endpoint of an S3-compatible store, e.g. http://localhost:9000.")
    ] = None,
    merge: merge_option = None,
    output: output_option = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import a data contract from files in S3."""
    enable_debug_logging(debug)
    result = DataContract.import_from_source(
        config=cli_config(),
        format="s3",
        source=source,
        merge=merge,
        file_format=format,
        delimiter=delimiter,
        endpoint_url=endpoint_url,
        owner=owner,
        id=id,
    )
    _write_result(result, output)


@import_app.command(
    name="athena",
    epilog="Example: datacontract import athena --schema my_database --staging-dir s3://my-bucket/athena-results/ --output datacontract.yaml",
)
def import_athena(
    schema: Annotated[
        Optional[str], typer.Option("--schema", help="The Athena database name (called schema in the contract).")
    ] = None,
    staging_dir: Annotated[
        Optional[str],
        typer.Option(help="S3 location where Athena writes query results, e.g. s3://my-bucket/athena-results/."),
    ] = None,
    region: Annotated[Optional[str], typer.Option(help="The AWS region the Glue Data Catalog lives in.")] = None,
    catalog: Annotated[Optional[str], typer.Option(help="The Athena catalog (default awsdatacatalog).")] = None,
    table: Annotated[
        Optional[List[str]],
        typer.Option(help="Name of a table to import (repeat for multiple tables, omit for all tables in the schema)."),
    ] = None,
    merge: merge_option = None,
    output: output_option = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import a data contract from an Amazon Athena database."""
    enable_debug_logging(debug)
    result = DataContract.import_from_source(
        config=cli_config(),
        format="athena",
        merge=merge,
        schema=schema,
        staging_dir=staging_dir,
        region=region,
        catalog=catalog,
        athena_table=table,
        owner=owner,
        id=id,
    )
    _write_result(result, output)


@import_app.command(
    name="odata",
    epilog="Example: datacontract import odata --service-root-url https://example.com/odata/ --resource Products --output datacontract.yaml",
)
def import_odata(
    service_root_url: Annotated[Optional[str], typer.Option(help="HTTP(S) root URL of the OData service.")] = None,
    service_document_file: Annotated[
        Optional[Path],
        typer.Option(help="Local JSON service document. Ignored when --resource is supplied."),
    ] = None,
    resource: Annotated[
        Optional[List[str]],
        typer.Option(
            help="Entity set or singleton to import (repeat for multiple resources). Without a selection, import all advertised sets and singletons."
        ),
    ] = None,
    entity_set: Annotated[
        Optional[List[str]],
        typer.Option(hidden=True, help="Compatibility alias for --resource."),
    ] = None,
    metadata_url: Annotated[
        Optional[str],
        typer.Option(
            help="CSDL XML or JSON URL. Defaults to SERVICE_ROOT_URL/$metadata.",
        ),
    ] = None,
    metadata_file: Annotated[
        Optional[Path],
        typer.Option(
            help="Path to a local OData CSDL XML or JSON file. Use either --metadata-file or --metadata-url.",
        ),
    ] = None,
    merge: merge_option = None,
    output: output_option = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import entity sets and singletons from OData 4.x CSDL XML or JSON metadata, using a URL or local file."""
    enable_debug_logging(debug)
    result = DataContract.import_from_source(
        config=cli_config(),
        format="odata",
        source=service_root_url,
        merge=merge,
        odata_service_document_file=service_document_file,
        odata_resource=(resource or []) + (entity_set or []) or None,
        odata_metadata_url=metadata_url,
        odata_metadata_file=metadata_file,
        owner=owner,
        id=id,
    )
    _write_result(result, output)


@import_app.command(
    name="openapi",
    epilog="Example: datacontract import openapi --source openapi.yaml --operation listCustomers "
    "--operation listOrders --output datacontract.yaml",
)
def import_openapi(
    source: Annotated[
        Optional[str], typer.Option(help="Path to the OpenAPI 3.x or Swagger 2.0 document (YAML or JSON).")
    ] = None,
    operation: Annotated[
        Optional[List[str]],
        typer.Option(
            help="The GET or POST operation to import, by operationId, method and path, or a GET operation's path "
            "(e.g. listOrders, 'POST /orders/search', or /orders). Repeat for several operations, each becoming a "
            "schema served by its own endpoint. Without it, a terminal asks which operations to import; otherwise "
            "it is required unless the document has exactly one GET operation."
        ),
    ] = None,
    examples: examples_option = True,
    merge: merge_option = None,
    output: output_option = None,
    owner: owner_option = None,
    id: id_option = None,
    debug: debug_option = None,
):
    """Import a data contract from the responses of GET or POST operations in an OpenAPI 3.x or Swagger 2.0 document."""
    enable_debug_logging(debug)
    if not operation and source is not None and _interactive():
        operation = _ask_openapi_operations(source)
    result = DataContract.import_from_source(
        config=cli_config(),
        format="openapi",
        source=source,
        merge=merge,
        openapi_operation=operation,
        owner=owner,
        id=id,
        examples=examples,
    )
    _write_result(result, output)


def _interactive() -> bool:
    return sys.stdin.isatty()


def _ask_openapi_operations(source: str) -> list[str] | None:
    """The operations the user picks from the document's GET and POST operations, as `METHOD path`."""
    from datacontract.imports.jsonschema_importer import SchemaResolver
    from datacontract.imports.openapi_importer import _response_schema, operation_label, operations, read_openapi
    from datacontract.model.exceptions import DataContractException

    spec = read_openapi(source)
    resolver = SchemaResolver(spec)
    available = []
    # only the operations whose response can be imported
    for candidate in operations(spec):
        try:
            _response_schema(resolver, operation_label(candidate), candidate[3])
            available.append(candidate)
        except DataContractException:
            pass
    if len(available) < 2:
        return None
    # the prompt goes to stderr, as stdout may receive the contract
    prompt_console = Console(stderr=True)
    prompt_console.print("Operations in the OpenAPI document:")
    for number, candidate in enumerate(available, start=1):
        # testing a POST operation sends the request, so it should only read
        note = "  (POST: import it only if it reads data)" if candidate[2] == "POST" else ""
        prompt_console.print(f"  {number}. {operation_label(candidate)}{note}", markup=False)
    while True:
        answer = Prompt.ask(
            "Operations to import (numbers or ranges separated by commas, or 'all')", console=prompt_console
        )
        if answer.strip().lower() == "all":
            return [f"{method} {path}" for path, _, method, _ in available]
        numbers = []
        try:
            for part in filter(None, (p.strip() for p in answer.split(","))):
                first, _, last = part.partition("-")
                numbers += range(int(first), int(last or first) + 1)
        except ValueError:
            numbers = []
        if numbers and all(1 <= n <= len(available) for n in numbers):
            return [f"{available[n - 1][2]} {available[n - 1][0]}" for n in dict.fromkeys(numbers)]
        prompt_console.print(f"Enter numbers between 1 and {len(available)}, such as 1,3 or 1-2, or 'all'.")
