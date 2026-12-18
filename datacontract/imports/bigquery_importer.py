import json
import logging
from typing import List

from open_data_contract_standard.model import CustomProperty, OpenDataContractStandard, SchemaProperty

from datacontract.imports.importer import Importer
from datacontract.imports.odcs_helper import (
    create_odcs,
    create_property,
    create_schema_object,
    create_server,
)
from datacontract.model.exceptions import DataContractException
from datacontract.model.odcs import ARGUMENTS_PROPERTY, BIGQUERY_TABLE_VALUED_FUNCTION, TABLE_VALUED_FUNCTION


class BigQueryImporter(Importer):
    def import_source(self, source: str, import_args: dict) -> OpenDataContractStandard:
        if source is not None:
            return import_bigquery_from_json(source)
        else:
            return import_bigquery_from_api(
                import_args.get("bigquery_table"),
                import_args.get("bigquery_project"),
                import_args.get("bigquery_dataset"),
                import_args.get("bigquery_table_valued_function"),
                import_args.get("bigquery_include_table_valued_functions", False),
                optional_tables=import_args.get("merge_optional_tables"),
                optional_tvfs=import_args.get("merge_optional_tvfs"),
            )


def import_bigquery_from_json(source: str) -> OpenDataContractStandard:
    try:
        with open(source, "r", encoding="utf-8") as file:
            bigquery_schema = json.loads(file.read())
    except json.JSONDecodeError as e:
        raise DataContractException(
            type="schema",
            name="Parse bigquery schema",
            reason=f"Failed to parse bigquery schema from {source}",
            engine="datacontract-cli",
            original_exception=e,
        )
    return convert_bigquery_schema(bigquery_schema)


def import_bigquery_from_api(
    bigquery_tables: List[str],
    bigquery_project: str,
    bigquery_dataset: str,
    bigquery_table_valued_functions: List[str] = None,
    include_table_valued_functions: bool = False,
    optional_tables: set[str] | None = None,
    optional_tvfs: set[str] | None = None,
) -> OpenDataContractStandard:
    try:
        from google.api_core.exceptions import NotFound
        from google.cloud import bigquery
    except ImportError as e:
        raise DataContractException(
            type="schema",
            result="failed",
            name="bigquery extra missing",
            reason="Install the extra datacontract-cli[bigquery] to use bigquery",
            engine="datacontract-cli",
            original_exception=e,
        )

    client = bigquery.Client(project=bigquery_project)
    optional_table_keys = {t.casefold() for t in (optional_tables or ())}
    optional_tvf_keys = {t.casefold() for t in (optional_tvfs or ())}

    if bigquery_tables is None and bigquery_table_valued_functions is None:
        bigquery_tables = fetch_table_names(client, bigquery_dataset)

    odcs = create_odcs()
    odcs.servers = create_bigquery_servers(bigquery_project, bigquery_dataset)
    odcs.schema_ = []

    for table in bigquery_tables or []:
        try:
            api_table = client.get_table("{}.{}.{}".format(bigquery_project, bigquery_dataset, table))
        except NotFound as e:
            if table.casefold() in optional_table_keys:
                continue
            raise DataContractException(
                type="request",
                result="failed",
                name="Query bigtable Schema from API",
                reason=f"Table {table} not found on bigtable schema Project {bigquery_project}, dataset {bigquery_dataset}.",
                original_exception=e,
                engine="datacontract-cli",
            )
        except ValueError as e:
            raise DataContractException(
                type="schema",
                result="failed",
                name="Invalid table name for bigquery API",
                reason=f"Tablename {table} is invalid for the bigquery API",
                original_exception=e,
                engine="datacontract-cli",
            )

        if api_table is None:
            if table.casefold() in optional_table_keys:
                continue
            raise DataContractException(
                type="request",
                result="failed",
                name="Query bigtable Schema from API",
                reason=f"Table {table} not found on bigtable schema Project {bigquery_project}, dataset {bigquery_dataset}.",
                engine="datacontract-cli",
            )

        schema_obj = convert_bigquery_table_to_schema(api_table.to_api_repr())
        odcs.schema_.append(schema_obj)

    functions = list(bigquery_table_valued_functions or [])
    if include_table_valued_functions:
        functions += [
            name for name in fetch_table_valued_function_names(client, bigquery_dataset) if name not in functions
        ]

    for function in functions:
        try:
            routine = client.get_routine("{}.{}.{}".format(bigquery_project, bigquery_dataset, function)).to_api_repr()
        except NotFound:
            if function.casefold() in optional_tvf_keys:
                continue
            raise
        odcs.schema_.append(convert_bigquery_routine_to_schema(routine, client))

    return odcs


def fetch_table_names(client, dataset: str) -> List[str]:
    table_names = []
    api_tables = client.list_tables(dataset)
    for api_table in api_tables:
        table_names.append(api_table.table_id)

    return table_names


def fetch_table_valued_function_names(client, dataset: str) -> List[str]:
    return [r.routine_id for r in client.list_routines(dataset) if r.type_ == BIGQUERY_TABLE_VALUED_FUNCTION]


def create_bigquery_servers(project: str, dataset: str) -> list:
    """Create a testable BigQuery server entry, so `datacontract test` works right after the import."""
    if not project or not dataset:
        return []
    return [create_server(name="bigquery", server_type="bigquery", project=project, dataset=dataset)]


def convert_bigquery_schema(bigquery_schema: dict) -> OpenDataContractStandard:
    """Convert a BigQuery table or table function to ODCS format."""
    odcs = create_odcs()
    if "routineReference" in bigquery_schema:
        reference = bigquery_schema["routineReference"]
        odcs.servers = create_bigquery_servers(reference.get("projectId"), reference.get("datasetId"))
        odcs.schema_ = [convert_bigquery_routine_to_schema(bigquery_schema)]
        return odcs
    table_reference = bigquery_schema.get("tableReference", {})
    odcs.servers = create_bigquery_servers(table_reference.get("projectId"), table_reference.get("datasetId"))
    odcs.schema_ = [convert_bigquery_table_to_schema(bigquery_schema)]
    return odcs


def convert_bigquery_table_to_schema(bigquery_schema: dict):
    """Convert a BigQuery table definition to an ODCS SchemaObject."""
    properties = import_table_fields(bigquery_schema.get("schema", {}).get("fields", []))

    table_id = bigquery_schema.get("tableReference", {}).get("tableId", "unknown")
    description = bigquery_schema.get("description")
    title = bigquery_schema.get("friendlyName")
    table_type = map_bigquery_type(bigquery_schema.get("type", "TABLE"))

    schema_obj = create_schema_object(
        name=table_id,
        physical_type=table_type,
        description=description,
        properties=properties,
    )

    if title:
        schema_obj.businessName = title

    return schema_obj


def convert_bigquery_routine_to_schema(routine: dict, client=None):
    """Convert a BigQuery table function (a routine) to an ODCS SchemaObject.

    Without `RETURNS TABLE` the routine has no columns, so a dry run of a call finds them, if there is a `client`.
    """
    reference = routine["routineReference"]
    arguments = [_argument(a) for a in routine.get("arguments", [])]
    columns = routine.get("returnTableType", {}).get("columns")
    if columns:
        fields = [_table_field(c["name"], c["type"]) for c in columns]
    elif client:
        fields = _dry_run_fields(client, reference, arguments)
    else:
        logging.getLogger(__name__).warning(
            "Table function %s has no RETURNS TABLE, so its columns can't be read from the JSON file; "
            "import it from the BigQuery API with --table-valued-function to infer them.",
            reference["routineId"],
        )
        fields = []

    schema_obj = create_schema_object(
        name=reference["routineId"],
        physical_type=TABLE_VALUED_FUNCTION,
        description=routine.get("description"),
        properties=import_table_fields(fields),
    )
    schema_obj.customProperties = [CustomProperty(property=ARGUMENTS_PROPERTY, value=arguments)]
    return schema_obj


def _argument(argument: dict) -> dict:
    """An argument is described like a column. `ANY TYPE` has no `logicalType`."""
    if "dataType" not in argument:
        return {"name": argument["name"], "physicalType": "ANY TYPE"}
    logical_type = import_table_fields([_table_field(argument["name"], argument["dataType"])])[0].logicalType
    return {"name": argument["name"], "logicalType": logical_type, "physicalType": _type_string(argument["dataType"])}


def _dry_run_fields(client, reference: dict, arguments: List[dict]) -> List[dict]:
    from google.cloud import bigquery

    types = [a["physicalType"] for a in arguments]
    if "ANY TYPE" in types:
        logging.getLogger(__name__).warning(
            "Table function %s has no RETURNS TABLE and an ANY TYPE argument, so its columns can't be inferred.",
            reference["routineId"],
        )
        return []
    values = ", ".join(f"CAST(NULL AS {t})" for t in types)
    query = f"SELECT * FROM `{reference['projectId']}.{reference['datasetId']}.{reference['routineId']}`({values})"
    job = client.query(query, job_config=bigquery.QueryJobConfig(dry_run=True))
    return [field.to_api_repr() for field in job.schema]


def _type_string(data_type: dict) -> str:
    """A BigQuery `StandardSqlDataType` as SQL, e.g. `STRUCT<a INT64, b ARRAY<STRING>>`."""
    kind = data_type["typeKind"]
    if kind == "ARRAY":
        return f"ARRAY<{_type_string(data_type['arrayElementType'])}>"
    if kind == "STRUCT":
        fields = ", ".join(f"{f['name']} {_type_string(f['type'])}" for f in data_type["structType"]["fields"])
        return f"STRUCT<{fields}>"
    return kind


def _table_field(name: str, data_type: dict) -> dict:
    """A `StandardSqlDataType` as a table field, for `import_table_fields`."""
    kind = data_type["typeKind"]
    if kind == "ARRAY":
        return {**_table_field(name, data_type["arrayElementType"]), "mode": "REPEATED"}
    field = {"name": name, "type": kind, "mode": "NULLABLE"}
    if kind == "STRUCT":
        field["fields"] = [_table_field(f["name"], f["type"]) for f in data_type["structType"]["fields"]]
    return field


def import_table_fields(table_fields) -> List[SchemaProperty]:
    """Import BigQuery table fields as ODCS SchemaProperties."""
    properties = []

    for field in table_fields:
        field_name = field.get("name")
        required = field.get("mode") == "REQUIRED"
        description = field.get("description")
        field_type = field.get("type")
        repeated = field.get("mode") == "REPEATED"

        if field_type == "RECORD":
            nested_properties = import_table_fields(field.get("fields", []))
            if repeated:
                items_prop = create_property(
                    name="items",
                    logical_type="object",
                    physical_type="RECORD",
                    properties=nested_properties,
                )
                prop = create_property(
                    name=field_name,
                    logical_type="array",
                    description=description,
                    required=None,
                    items=items_prop,
                )
            else:
                prop = create_property(
                    name=field_name,
                    logical_type="object",
                    physical_type="RECORD",
                    description=description,
                    required=required if required else None,
                    properties=nested_properties,
                )
        elif field_type == "STRUCT":
            nested_properties = import_table_fields(field.get("fields", []))
            if repeated:
                items_prop = create_property(
                    name="items",
                    logical_type="object",
                    physical_type="STRUCT",
                    properties=nested_properties,
                )
                prop = create_property(
                    name=field_name,
                    logical_type="array",
                    description=description,
                    required=None,
                    items=items_prop,
                )
            else:
                prop = create_property(
                    name=field_name,
                    logical_type="object",
                    physical_type="STRUCT",
                    description=description,
                    required=required if required else None,
                    properties=nested_properties,
                )
        elif field_type == "RANGE":
            # Range of date/datetime/timestamp - multiple values, map to array
            items_prop = create_property(
                name="items",
                logical_type=map_type_from_bigquery(field.get("rangeElementType", {}).get("type", "STRING")),
                physical_type=field.get("rangeElementType", {}).get("type", "STRING"),
            )
            prop = create_property(
                name=field_name,
                logical_type="array",
                physical_type="RANGE",
                description=description,
                required=required if required else None,
                items=items_prop,
            )
        else:
            logical_type = map_type_from_bigquery(field_type)
            max_length = None
            precision = None
            scale = None

            if field_type == "STRING" and field.get("maxLength") is not None:
                max_length = int(field.get("maxLength"))

            if field_type in ("NUMERIC", "BIGNUMERIC"):
                if field.get("precision") is not None:
                    precision = int(field.get("precision"))
                if field.get("scale") is not None:
                    scale = int(field.get("scale"))

            if repeated:
                items_prop = create_property(
                    name="items",
                    logical_type=logical_type,
                    physical_type=field_type,
                    max_length=max_length,
                    precision=precision,
                    scale=scale,
                )
                prop = create_property(
                    name=field_name,
                    logical_type="array",
                    description=description,
                    required=None,
                    items=items_prop,
                )
            else:
                prop = create_property(
                    name=field_name,
                    logical_type=logical_type,
                    physical_type=field_type,
                    description=description,
                    required=required if required else None,
                    max_length=max_length,
                    precision=precision,
                    scale=scale,
                )
        properties.append(prop)

    return properties


def map_type_from_bigquery(bigquery_type_str: str) -> str:
    """Map BigQuery type to ODCS logical type."""
    type_mapping = {
        "STRING": "string",
        "BYTES": "array",
        "INTEGER": "integer",
        "INT64": "integer",  # for dbt-bigquery
        "FLOAT": "number",
        "FLOAT64": "number",  # for dbt-bigquery
        "BOOLEAN": "boolean",
        "BOOL": "boolean",
        "TIMESTAMP": "timestamp",
        "DATE": "date",
        "TIME": "time",
        "DATETIME": "timestamp",
        "NUMERIC": "number",
        "BIGNUMERIC": "number",
        "GEOGRAPHY": "object",
        "JSON": "object",
        "INTERVAL": "string",
    }

    if bigquery_type_str in type_mapping:
        return type_mapping[bigquery_type_str]

    raise DataContractException(
        type="schema",
        result="failed",
        name="Map bigquery type to data contract type",
        reason=f"Unsupported type {bigquery_type_str} in bigquery json definition.",
        engine="datacontract-cli",
    )


def map_bigquery_type(bigquery_type: str) -> str:
    """Map BigQuery table type to ODCS physical type."""
    if bigquery_type in ("TABLE", "EXTERNAL", "SNAPSHOT"):
        return "table"
    elif bigquery_type in ("VIEW", "MATERIALIZED_VIEW"):
        return "view"
    else:
        logger = logging.getLogger(__name__)
        logger.info(
            f"Can't properly map bigquery table type '{bigquery_type}' to datacontracts model types. Mapping it to table."
        )
        return "table"
