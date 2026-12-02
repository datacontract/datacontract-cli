import json
import logging
from typing import List, Optional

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
) -> OpenDataContractStandard:
    try:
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

    if bigquery_tables is None and bigquery_table_valued_functions is None:
        bigquery_tables = fetch_table_names(client, bigquery_dataset)

    odcs = create_odcs()
    odcs.servers = create_bigquery_servers(bigquery_project, bigquery_dataset)
    odcs.schema_ = []

    for table in bigquery_tables or []:
        try:
            api_table = client.get_table("{}.{}.{}".format(bigquery_project, bigquery_dataset, table))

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
        routine = client.get_routine("{}.{}.{}".format(bigquery_project, bigquery_dataset, function)).to_api_repr()
        # `RETURNS TABLE` is optional; without it BigQuery infers the columns, which a dry run reports
        fields = None if routine.get("returnTableType", {}).get("columns") else dry_run_fields(client, routine)
        odcs.schema_.append(convert_bigquery_routine_to_schema(routine, fields))

    return odcs


def fetch_table_names(client, dataset: str) -> List[str]:
    table_names = []
    api_tables = client.list_tables(dataset)
    for api_table in api_tables:
        table_names.append(api_table.table_id)

    return table_names


def fetch_table_valued_function_names(client, dataset: str) -> List[str]:
    return [
        routine.routine_id
        for routine in client.list_routines(dataset)
        if routine.type_ == BIGQUERY_TABLE_VALUED_FUNCTION
    ]


def dry_run_fields(client, routine: dict) -> Optional[List[dict]]:
    """The columns of a table function without `RETURNS TABLE`, as the fields of a dry run of a call with NULLs."""
    from google.cloud import bigquery

    reference = routine["routineReference"]
    types = [argument_type_string(a) for a in routine.get("arguments", [])]
    logger = logging.getLogger(__name__)
    if "ANY TYPE" in types:
        logger.warning(
            "Table function %s has no RETURNS TABLE and an ANY TYPE argument, so its columns can't be inferred.",
            reference["routineId"],
        )
        return None
    values = ", ".join(f"CAST(NULL AS {t})" for t in types)
    query = f"SELECT * FROM `{reference['projectId']}.{reference['datasetId']}.{reference['routineId']}`({values})"
    job = client.query(query, job_config=bigquery.QueryJobConfig(dry_run=True))
    return [field.to_api_repr() for field in job.schema]


def create_bigquery_servers(project: str, dataset: str) -> list:
    """Create a testable BigQuery server entry, so `datacontract test` works right after the import."""
    if not project or not dataset:
        return []
    return [create_server(name="bigquery", server_type="bigquery", project=project, dataset=dataset)]


def convert_bigquery_schema(bigquery_schema: dict) -> OpenDataContractStandard:
    """Convert a BigQuery table or table function (routine) to ODCS format."""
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


def convert_bigquery_routine_to_schema(routine: dict, fields: Optional[List[dict]] = None):
    """Convert a BigQuery table function (a routine resource) to an ODCS SchemaObject.

    `fields` are the columns when the routine does not list them (see `dry_run_fields`).
    """
    routine_type = routine.get("routineType")
    routine_id = routine.get("routineReference", {}).get("routineId", "unknown")
    if routine_type != BIGQUERY_TABLE_VALUED_FUNCTION:
        raise DataContractException(
            type="schema",
            result="failed",
            name="Import bigquery routine",
            reason=f"Routine {routine_id} is a {routine_type}, only table functions can be imported.",
            engine="datacontract-cli",
        )
    if fields is None:
        fields = [
            type_to_table_field(column["name"], column["type"])
            for column in routine.get("returnTableType", {}).get("columns", [])
        ]

    schema_obj = create_schema_object(
        name=routine_id,
        physical_type=TABLE_VALUED_FUNCTION,
        description=routine.get("description"),
        properties=import_table_fields(fields),
    )
    arguments = [{"name": a["name"], "physicalType": argument_type_string(a)} for a in routine.get("arguments", [])]
    schema_obj.customProperties = [CustomProperty(property=ARGUMENTS_PROPERTY, value=arguments)]
    return schema_obj


def argument_type_string(argument: dict) -> str:
    """The type of a routine argument as SQL, e.g. `ARRAY<STRING>`; `ANY TYPE` for a templated argument."""
    if argument.get("argumentKind") == "ANY_TYPE" or "dataType" not in argument:
        return "ANY TYPE"
    return type_to_string(argument["dataType"])


def type_to_string(data_type: dict) -> str:
    """A BigQuery `StandardSqlDataType` as SQL, e.g. `STRUCT<a INT64, b ARRAY<STRING>>`."""
    kind = data_type["typeKind"]
    if kind == "ARRAY":
        return f"ARRAY<{type_to_string(data_type['arrayElementType'])}>"
    if kind == "STRUCT":
        fields = ", ".join(f"{f['name']} {type_to_string(f['type'])}" for f in data_type["structType"]["fields"])
        return f"STRUCT<{fields}>"
    if kind == "RANGE":
        return f"RANGE<{type_to_string(data_type['rangeElementType'])}>"
    return kind


def type_to_table_field(name: str, data_type: dict) -> dict:
    """A BigQuery `StandardSqlDataType` as the field of a table schema, which `import_table_fields` reads."""
    kind = data_type["typeKind"]
    if kind == "ARRAY":
        return {**type_to_table_field(name, data_type["arrayElementType"]), "mode": "REPEATED"}
    field = {"name": name, "type": kind, "mode": "NULLABLE"}
    if kind == "STRUCT":
        field["fields"] = [type_to_table_field(f["name"], f["type"]) for f in data_type["structType"]["fields"]]
    elif kind == "RANGE":
        field["rangeElementType"] = {"type": data_type["rangeElementType"]["typeKind"]}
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
