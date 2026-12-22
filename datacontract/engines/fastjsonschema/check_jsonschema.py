import glob
import json
import logging
import os
import re
import threading
from typing import Any, Callable, Generator, List, Optional

import fastjsonschema
import jsonschema
from fastjsonschema import JsonSchemaValueException
from fastjsonschema.draft07 import CodeGeneratorDraft07
from open_data_contract_standard.model import OpenDataContractStandard, Server

from datacontract.config import Config
from datacontract.engines.checks.dimensions import default_dimension
from datacontract.engines.fastjsonschema.s3.s3_read_files import yield_s3_files
from datacontract.export.jsonschema_exporter import to_jsonschema
from datacontract.model.exceptions import DataContractException
from datacontract.model.run import Check, ResultEnum, Run

logger = logging.getLogger(__name__)

_UUID = r"^[0-9a-fA-F]{8}\b-[0-9a-fA-F]{4}\b-[0-9a-fA-F]{4}\b-[0-9a-fA-F]{4}\b-[0-9a-fA-F]{12}$"

# Thread-safe cache for primaryKey fields.
_primary_key_cache = {}
_cache_lock = threading.Lock()


def get_primary_key_field(schema: dict, model_name: str) -> Optional[str]:
    # Check cache first.
    with _cache_lock:
        cached_value = _primary_key_cache.get(model_name)
        if cached_value is not None:
            return cached_value

    # Find primaryKey field.
    fields = schema.get("properties", {})
    for field_name, attributes in fields.items():
        if attributes.get("primaryKey", False):
            # Cache the result before returning.
            with _cache_lock:
                _primary_key_cache[model_name] = field_name
            return field_name

    # Return None if no primary key was found.
    return None


def get_primary_key_value(schema: dict, model_name: str, json_object: dict) -> Optional[str]:
    # Get the `primaryKey` field.
    primary_key_field = get_primary_key_field(schema, model_name)
    if not primary_key_field:
        return None

    # Return the value of the `primaryKey` field in the JSON object.
    return json_object.get(primary_key_field)


def resolve_error_limit(config: Config | None = None) -> int:
    # Define the maximum number of errors to process (can be adjusted via configuration).
    try:
        configured_limit = Config.resolve(config).get_max_errors()
    except DataContractException:
        # Fallback to default if the configured value is invalid.
        return 500
    if configured_limit is None:
        return 500
    if configured_limit < 1:
        raise DataContractException(
            type="configuration",
            name="invalid_DATACONTRACT_MAX_ERRORS",
            reason=f"DATACONTRACT_MAX_ERRORS must be at least 1, got {configured_limit}.",
            engine="datacontract-cli",
        )
    return configured_limit


def process_exceptions(run, exceptions: List[DataContractException], config: Config | None = None) -> bool:
    """Record the validation failures as failed checks, up to the error limit; True when there were any.

    The run goes on, so the other checks still report on the data.
    """
    if not exceptions:
        return False

    limit = min(len(exceptions), resolve_error_limit(config))
    DEFAULT_ERROR_MESSAGE = "An error occurred during validation phase. See the logs for more details."
    run.checks.extend(
        [
            Check(
                type=exception.type,
                dimension=default_dimension(exception.type),
                name=exception.name,
                result=exception.result,
                reason=exception.reason,
                model=exception.model,
                engine=exception.engine,
                message=exception.message or DEFAULT_ERROR_MESSAGE,
            )
            for exception in exceptions[:limit]
        ]
    )
    return True


def validate_json_stream(
    schema: dict, model_name: str, validate: Callable, json_stream: Generator[Any, Any, None]
) -> List[DataContractException]:
    logger.info(f"Validating JSON stream for model: '{model_name}'.")
    exceptions: List[DataContractException] = []
    for json_obj in json_stream:
        try:
            validate(json_obj)
        except JsonSchemaValueException as e:
            logger.warning(f"Validation failed for JSON object with type: '{model_name}'.")
            primary_key_value = get_primary_key_value(schema, model_name, json_obj)
            exceptions.append(
                DataContractException(
                    type="schema",
                    name="Check that JSON has valid schema",
                    result=ResultEnum.failed,
                    reason=f"{f'#{primary_key_value}: ' if primary_key_value is not None else ''}{e.message}",
                    model=model_name,
                    engine="jsonschema",
                    message=e.message,
                )
            )
    if not exceptions:
        logger.info(f"All JSON objects in the stream passed validation for model: '{model_name}'.")
    return exceptions


# Newline-delimited JSON is often named .jsonl or .ndjson
JSON_SUFFIXES = (".json", ".jsonl", ".ndjson")


def read_json_lines(file):
    file_content = file.read()
    for line in file_content.splitlines():
        yield json.loads(line)


def read_json_lines_content(file_content: str):
    for line in file_content.splitlines():
        yield json.loads(line)


def read_json_array(file):
    data = json.load(file)
    for item in data:
        yield item


def read_json_array_content(file_content: str):
    data = json.loads(file_content)
    for item in data:
        yield item


def read_json_file(file):
    yield from read_json_file_content(file.read())


def read_json_file_content(file_content: str):
    """Without a delimiter, the file holds one record, an array of records, or one record per line,
    as DuckDB detects it too."""
    try:
        data = json.loads(file_content)
    except json.JSONDecodeError:
        yield from (json.loads(line) for line in file_content.splitlines() if line.strip())
        return
    if isinstance(data, list):
        yield from data
    else:
        yield data


def validate_json_file(schema, model_name, validate, file, delimiter) -> List[DataContractException]:
    if delimiter == "new_line":
        json_stream = read_json_lines(file)
    elif delimiter == "array":
        json_stream = read_json_array(file)
    else:
        json_stream = read_json_file(file)
    return validate_json_stream(schema, model_name, validate, json_stream)


def process_local_file(run, server, schema, model_name, validate, config: Config | None = None) -> bool:
    path = server.path
    if not path:
        raise DataContractException(
            type="schema",
            name="Check that JSON has valid schema",
            result=ResultEnum.warning,
            reason="For server with type 'local', a 'path' must be defined.",
            engine="datacontract-cli",
        )
    if "{model}" in path:
        path = path.format(model=model_name)

    all_files = []
    if os.path.isdir(path):
        # Fetch all JSONs in the directory
        for root, _, files in os.walk(path):
            for file in files:
                if file.endswith(JSON_SUFFIXES):
                    all_files.append(os.path.join(root, file))
    else:
        # Use glob to fetch all JSONs
        for file_path in glob.glob(path, recursive=True):
            if os.path.isfile(file_path):
                if file_path.endswith(JSON_SUFFIXES):
                    all_files.append(file_path)

    if not all_files:
        raise DataContractException(
            type="schema",
            name="Check that JSON has valid schema",
            result=ResultEnum.warning,
            reason=f"No files found in '{path}'.",
            engine="datacontract-cli",
        )

    error_limit = resolve_error_limit(config)
    exceptions: List[DataContractException] = []
    for file in all_files:
        logger.info(f"Processing file: {file}")
        with open(file, "r", encoding=getattr(server, "encoding", None) or "utf-8") as f:
            exceptions.extend(validate_json_file(schema, model_name, validate, f, server.delimiter))
        if len(exceptions) >= error_limit:
            break
    return process_exceptions(run, exceptions, config)


def process_s3_file(run, server, schema, model_name, validate, config: Config | None = None) -> bool:
    s3_endpoint_url = server.endpointUrl
    s3_location = server.location
    if "{model}" in s3_location:
        s3_location = s3_location.format(model=model_name)
    error_limit = resolve_error_limit(config)
    found_file = False
    exceptions: List[DataContractException] = []

    for file_content in yield_s3_files(s3_endpoint_url, s3_location, config):
        found_file = True
        if server.delimiter == "new_line":
            json_stream = read_json_lines_content(file_content)
        elif server.delimiter == "array":
            json_stream = read_json_array_content(file_content)
        else:
            json_stream = read_json_file_content(file_content)

        # Validate each file, as a later file must not replace the stream of an earlier one.
        exceptions.extend(validate_json_stream(schema, model_name, validate, json_stream))

        # Stop downloading further files once the error limit is reached.
        if len(exceptions) >= error_limit:
            break

    if not found_file:
        raise DataContractException(
            type="schema",
            name="Check that JSON has valid schema",
            result=ResultEnum.warning,
            reason=f"Cannot find any file in {s3_location}",
            engine="datacontract-cli",
        )

    return process_exceptions(run, exceptions, config)


def _interpreted_validator(schema: dict) -> Callable:
    """Validate against `schema` without generating code, raising fastjsonschema's error like its validators."""
    validator_class = jsonschema.validators.validator_for(schema)
    validator_class.check_schema(schema)
    # The formats as fastjsonschema checks them for a trusted contract, so that data is judged the same either way.
    format_checker = jsonschema.FormatChecker(formats=["regex"])
    for name, pattern in {**CodeGeneratorDraft07.FORMAT_REGEXS, "uuid": _UUID}.items():
        format_checker.checks(name)(
            lambda value, regex=re.compile(pattern): not isinstance(value, str) or regex.match(value) is not None
        )
    validator = validator_class(schema, format_checker=format_checker)

    def validate(value):
        error = jsonschema.exceptions.best_match(validator.iter_errors(value))
        if error is not None:
            path = "".join(f".{part}" if isinstance(part, str) else f"[{part}]" for part in error.absolute_path)
            raise JsonSchemaValueException(f"data{path}: {error.message}")

    return validate


def check_jsonschema(
    run: Run,
    data_contract: OpenDataContractStandard,
    server: Server,
    schema_name: str = "all",
    config: Config | None = None,
    dry_run: bool = False,
    tags: set[str] | None = None,
    untrusted_contract: bool = False,
):
    run.log_info("Running engine jsonschema")

    # Early exit conditions
    if server.format != "json":
        run.checks.append(
            Check(
                type="schema",
                dimension=default_dimension("schema"),
                name="Check that JSON has valid schema",
                result=ResultEnum.warning,
                reason="Server format is not 'json'. Skip validating jsonschema.",
                engine="jsonschema",
            )
        )
        run.log_warn("jsonschema: Server format is not 'json'. Skip jsonschema checks.")
        return

    if not data_contract.schema_:
        run.log_warn("jsonschema: No schema found. Skip jsonschema checks.")
        return

    for schema_obj in data_contract.schema_:
        if schema_name != "all" and schema_obj.name != schema_name:
            continue
        # The validation covers whole documents, so only the tags of the schema select it
        if tags is not None and tags.isdisjoint(schema_obj.tags or []):
            continue
        model_name = schema_obj.name
        # Process the model
        run.log_info(f"jsonschema: Converting model {model_name} to JSON Schema")
        schema = to_jsonschema(model_name, schema_obj)
        run.log_info(f"jsonschema: {schema}")

        if untrusted_contract:
            # fastjsonschema writes the schema, property names included, into Python source that it runs.
            validate = _interpreted_validator(schema)
        else:
            validate = fastjsonschema.compile(schema, formats={"uuid": _UUID})

        if dry_run:
            # The schema was still built and compiled above, so a contract that
            # could never validate fails here; only the file read is skipped.
            run.checks.append(
                Check(
                    type="schema",
                    name="Check that JSON has valid schema",
                    model=model_name,
                    result=ResultEnum.skipped,
                    reason="Dry run: check not executed",
                    engine="jsonschema",
                )
            )
            continue

        # Process files based on server type
        if server.type == "local":
            failed = process_local_file(run, server, schema, model_name, validate, config)
        elif server.type == "s3":
            failed = process_s3_file(run, server, schema, model_name, validate, config)
        elif server.type == "gcs":
            run.checks.append(
                Check(
                    type="schema",
                    dimension=default_dimension("schema"),
                    name="Check that JSON has valid schema",
                    model=model_name,
                    result=ResultEnum.skipped,
                    reason="JSON Schema check skipped for GCS, as GCS is currently not supported",
                    engine="jsonschema",
                )
            )
        elif server.type == "azure":
            run.checks.append(
                Check(
                    type="schema",
                    dimension=default_dimension("schema"),
                    name="Check that JSON has valid schema",
                    model=model_name,
                    result=ResultEnum.skipped,
                    reason="JSON Schema check skipped for azure, as azure is currently not supported",
                    engine="jsonschema",
                )
            )
        else:
            run.checks.append(
                Check(
                    type="schema",
                    dimension=default_dimension("schema"),
                    name="Check that JSON has valid schema",
                    model=model_name,
                    result=ResultEnum.warning,
                    reason=f"Server type {server.type} not supported",
                    engine="jsonschema",
                )
            )
            return

        if server.type in ("local", "s3") and not failed:
            run.checks.append(
                Check(
                    type="schema",
                    dimension=default_dimension("schema"),
                    name="Check that JSON has valid schema",
                    model=model_name,
                    result=ResultEnum.passed,
                    reason="All JSON entries are valid.",
                    engine="jsonschema",
                )
            )
