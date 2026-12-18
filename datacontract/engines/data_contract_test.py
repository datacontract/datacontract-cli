import json
import tempfile
import typing
from typing import Mapping
from urllib.parse import parse_qsl, urlsplit

import requests
import yaml
from open_data_contract_standard.model import OpenDataContractStandard, Server

from datacontract.config import Config
from datacontract.engines.checks.check_spec import MetricType
from datacontract.engines.checks.create_checks import create_checks, to_schema_name
from datacontract.engines.checks.custom_quality_check import CustomQualityChecks
from datacontract.engines.checks.dimensions import default_dimension
from datacontract.engines.checks.sql_guard import dialect_for_server_type, refusal_reason

if typing.TYPE_CHECKING:
    from duckdb.duckdb import DuckDBPyConnection
    from pyspark.sql import SparkSession

from datacontract.config.variables import (
    VariableError,
    allowed_environment,
    resolve_runtime_variables,
    resolve_server_variables,
)
from datacontract.engines.datacontract.check_azure_blob_file import check_azure_blob_file
from datacontract.engines.datacontract.check_that_datacontract_contains_valid_servers_configuration import (
    check_that_datacontract_contains_valid_server_configuration,
)
from datacontract.engines.fastjsonschema.check_jsonschema import check_jsonschema
from datacontract.engines.http_api import (
    ApiSession,
    api_headers,
    bounded_request,
    confine_to_public_addresses,
    private_address_refusal,
)
from datacontract.engines.ibis.ibis_check_execute import build_check_stubs, execute_ibis_checks, set_result
from datacontract.lint.resolve import _SafeLoaderNoTimestamp
from datacontract.model.exceptions import DataContractException
from datacontract.model.run import Check, ResultEnum, Run
from datacontract.model.server import get_server_type, normalize_server_format, resolve_server_overrides

MAX_API_RESPONSE_BYTES = 10 * 1024 * 1024


def execute_data_contract_test(
    data_contract: OpenDataContractStandard,
    run: Run,
    server_name: str = None,
    spark: "SparkSession" = None,
    duckdb_connection: "DuckDBPyConnection" = None,
    schema_name: str = "all",
    check_categories: set[str] | None = None,
    dimensions: set[str] | None = None,
    quality_ids: set[str] | None = None,
    tags: set[str] | None = None,
    include_failed_samples: bool = False,
    filter: str | None = None,
    filters: dict[str, str] | None = None,
    metadata_only: bool = False,
    dry_run: bool = False,
    config: Config | None = None,
    untrusted_contract: bool = False,
    allowed_variables: list[str] | None = None,
    allow_private_network: bool = False,
):
    config = Config.resolve(config)
    # An untrusted contract reads only the allow-listed variables.
    variables = allowed_environment(allowed_variables or []) if untrusted_contract else None
    if not data_contract.schema_:
        run.log_warn("The data contract declares no schema.")
        return
    if server_name is None and data_contract.servers is not None and len(data_contract.servers) > 0:
        server_name = data_contract.servers[0].server
    server = resolve_server(data_contract, server_name, config, run, variables)
    try:
        # Leave unselected schemas untouched: their variables need not be set.
        runtime_schemas = [
            resolve_runtime_variables(schema, f"schema[{index}]", variables)
            if schema_name == "all" or schema.name == schema_name
            else schema
            for index, schema in enumerate(data_contract.schema_)
        ]
        data_contract = resolve_runtime_variables(
            data_contract.model_copy(update={"schema_": None}), variables=variables
        ).model_copy(update={"schema_": runtime_schemas})
    except VariableError as e:
        raise DataContractException(
            type="schema",
            name="Resolve contract variables",
            result=ResultEnum.failed,
            reason=str(e),
            engine="datacontract-cli",
            original_exception=e,
        ) from e
    run.log_info(f"Running tests for data contract {data_contract.id} with server {server_name}")
    run.dataContractId = data_contract.id
    run.dataContractVersion = data_contract.version
    run.dataProductId = data_contract.dataProduct
    run.outputPortId = None  # ODCS doesn't have outputPortId
    run.server = server_name

    if schema_name != "all":
        schema_names = {s.name for s in data_contract.schema_} if data_contract.schema_ else set()
        if schema_name not in schema_names:
            raise DataContractException(
                type="lint",
                name="Check that schema name exists",
                result=ResultEnum.failed,
                reason=f"Schema '{schema_name}' not found in data contract. Available schemas: {sorted(schema_names)}",
                engine="datacontract-cli",
            )

    if quality_ids is not None:
        # A quality rule id is a precise reference, like --schema-name: an id that
        # matches nothing is a typo, and silently testing nothing would pass.
        check_that_quality_ids_exist(data_contract, quality_ids, schema_name)

    if server.type == "api":
        server = process_api_response(
            run,
            data_contract,
            server,
            schema_name,
            config,
            dry_run=dry_run,
            public_addresses_only=untrusted_contract and not allow_private_network,
        )

    model_filters = resolve_row_filters(data_contract, server, run, filter, filters, schema_name, untrusted_contract)
    custom_quality_checks = CustomQualityChecks(config, untrusted_contract)

    if server.type == "hana":
        from datacontract.engines.hana.check_hana_execute import check_hana_execute

        check_hana_execute(
            run,
            data_contract,
            server,
            schema_name=schema_name,
            check_categories=check_categories,
            dry_run=dry_run,
            metadata_only=metadata_only,
            model_filters=model_filters,
            dimensions=dimensions,
            quality_ids=quality_ids,
            tags=tags,
            config=config,
            custom_quality_checks=custom_quality_checks,
        )
        return

    specs = create_checks(
        data_contract,
        server,
        schema_name=schema_name,
        variables=variables,
        custom_quality_checks=custom_quality_checks,
    )
    if check_categories is not None:
        specs = [s for s in specs if s.category in check_categories]
        if not specs:
            run.log_warn(f"No checks found for categories: {', '.join(sorted(check_categories))}")
    # Every check carries a dimension: the rule's own ODCS `quality.dimension`,
    # or the one the built-in check measures (see checks/dimensions.py).
    if dimensions is not None:
        specs = [s for s in specs if s.dimension in dimensions]
        if not specs:
            run.log_warn(f"No checks found for dimensions: {', '.join(sorted(dimensions))}")
    # Service level checks carry neither a quality id nor tags, so these filters always exclude them.
    if quality_ids is not None:
        specs = [s for s in specs if s.quality_id in quality_ids]
        if not specs:
            run.log_warn(f"No checks found for quality rule ids: {', '.join(sorted(quality_ids))}")
    if tags is not None:
        specs = [s for s in specs if not tags.isdisjoint([*(s.tags or []), *(s.scope_tags or [])])]
        if not specs:
            run.log_warn(f"No checks found for tags: {', '.join(sorted(tags))}")
    for warning in dict.fromkeys(warning for spec in specs for warning in spec.warnings or []):
        run.log_warn(warning)
    run.checks.extend(build_check_stubs(specs))

    if metadata_only:
        executable = []
        for spec in specs:
            if spec.requires_data_read:
                set_result(run, spec.key, ResultEnum.skipped, "Row-value check disabled by --metadata-only")
            else:
                executable.append(spec)
        specs = executable

    if dry_run:
        _report_dry_run(
            run,
            data_contract,
            server,
            specs,
            schema_name=schema_name,
            check_categories=check_categories,
            dimensions=dimensions,
            quality_ids=quality_ids,
            tags=tags,
            config=config,
        )
        return

    # TODO check server is supported type for nicer error messages
    # TODO check server credentials are complete for nicer error messages
    if _runs_jsonschema_checks(server, check_categories, dimensions, quality_ids):
        check_jsonschema(run, data_contract, server, schema_name=schema_name, config=config, tags=tags)
    # Azure Blob / ADLS Gen2 file-metadata checks (servers with format: metadata)
    if server.type == "azure" and server.format == "metadata":
        check_azure_blob_file(
            run,
            data_contract,
            server,
            schema_name=schema_name,
            check_categories=check_categories,
            dimensions=dimensions,
            quality_ids=quality_ids,
            tags=tags,
            config=config,
            untrusted_contract=untrusted_contract,
        )
    execute_ibis_checks(
        run,
        data_contract,
        server,
        specs,
        spark,
        duckdb_connection,
        schema_name=schema_name,
        include_failed_samples=include_failed_samples,
        model_filters=model_filters,
        config=config,
        untrusted_contract=untrusted_contract,
    )


def resolve_row_filters(
    data_contract: OpenDataContractStandard,
    server: Server,
    run: Run,
    filter: str | None,
    filters: dict[str, str] | None,
    schema_name: str = "all",
    untrusted_contract: bool = False,
) -> dict[str, str] | None:
    """Normalize --filter/--filters into a mapping of physical model name to predicate.

    Filters are given per contract schema name; the engine addresses tables by
    their physical name. Records the applied filters on the run.
    """
    if filter is not None and filter.strip() == "":
        filter = None
    if filter is not None and filters:
        raise DataContractException(
            type="lint",
            name="Check row filter arguments",
            result=ResultEnum.failed,
            reason="Use either a single filter predicate or per-schema filters, not both.",
            engine="datacontract-cli",
        )
    schema_objects = data_contract.schema_ or []
    if filter is not None:
        candidates = [s for s in schema_objects if schema_name == "all" or s.name == schema_name]
        if len(candidates) != 1:
            raise DataContractException(
                type="lint",
                name="Check row filter arguments",
                result=ResultEnum.failed,
                reason=f"--filter is ambiguous, as the data contract has multiple schemas: "
                f"{sorted(s.name for s in candidates)}. "
                f'Use --filters \'{{"<schema>": "<predicate>"}}\' or select a single schema with --schema-name.',
                engine="datacontract-cli",
            )
        filters = {candidates[0].name: filter.strip()}
    if not filters:
        return None
    schema_by_name = {s.name: s for s in schema_objects}
    unknown = sorted(set(filters) - set(schema_by_name))
    if unknown:
        raise DataContractException(
            type="lint",
            name="Check that filter schema exists",
            result=ResultEnum.failed,
            reason=f"Filter schema(s) not found in data contract: {', '.join(unknown)}. "
            f"Available schemas: {sorted(schema_by_name)}",
            engine="datacontract-cli",
        )
    if untrusted_contract:
        dialect = dialect_for_server_type(get_server_type(server))
        for name, predicate in filters.items():
            refusal = refusal_reason(f"SELECT * FROM filtered_rows WHERE {predicate}", dialect)
            if refusal:
                raise DataContractException(
                    type="lint",
                    name="Check row filter arguments",
                    result=ResultEnum.failed,
                    reason=f"The row filter of schema {name} is not applied. {refusal}",
                    engine="datacontract-cli",
                )
    run.filters = dict(filters)
    for name, predicate in filters.items():
        run.log_info(f"Applying row filter to schema {name}: {predicate}")
    server_type = server.type if server else None
    return {to_schema_name(schema_by_name[name], server_type): predicate for name, predicate in filters.items()}


def quality_rule_ids(data_contract: OpenDataContractStandard, schema_name: str = "all") -> set[str]:
    """The ids declared by the quality rules of the contract, on schemas and properties."""
    ids: set[str] = set()

    def collect(quality_list) -> None:
        for quality in quality_list or []:
            if quality.id is not None:
                ids.add(quality.id)

    for schema_object in data_contract.schema_ or []:
        if schema_name != "all" and schema_object.name != schema_name:
            continue
        collect(schema_object.quality)
        for prop in schema_object.properties or []:
            collect(prop.quality)
    return ids


def check_that_quality_ids_exist(
    data_contract: OpenDataContractStandard, quality_ids: set[str], schema_name: str = "all"
) -> None:
    available = quality_rule_ids(data_contract, schema_name)
    unknown = sorted(quality_ids - available)
    if not unknown:
        return
    raise DataContractException(
        type="lint",
        name="Check that quality rule id exists",
        result=ResultEnum.failed,
        reason=(
            f"Quality rule id(s) not found in data contract: {', '.join(unknown)}. "
            f"Available quality rule ids: {sorted(available)}"
        ),
        engine="datacontract-cli",
    )


def resolve_server(
    data_contract: OpenDataContractStandard,
    server_name: str | None,
    config: Config,
    run: Run,
    variables: Mapping[str, str] | None,
) -> Server | None:
    """The server a run connects to: the contract's, with overrides and variables applied.

    The API's guards judge this same server. Resolved in another order there, a contract could
    fail in the guard and still run.
    """
    server = resolve_server_overrides(get_server(data_contract, server_name), config, run)
    return normalize_server_format(_resolve_server_variables(server, variables))


def _resolve_server_variables(server: Server | None, variables: Mapping[str, str] | None) -> Server | None:
    """Resolve ``${VAR}`` references in the server's fields, now that it is about to be used.

    Overrides from the configuration were applied first, so they win over a
    reference in the contract. An unresolvable reference fails the run with a
    message naming the variable instead of surfacing later as a connection error.
    """
    if server is None:
        return None
    try:
        return resolve_server_variables(server, variables)
    except VariableError as e:
        raise DataContractException(
            type="general",
            name="Resolve variables in server configuration",
            result=ResultEnum.failed,
            reason=str(e),
            engine="datacontract-cli",
        )


def get_server(data_contract: OpenDataContractStandard, server_name: str = None) -> Server | None:
    """Get the server configuration from the data contract.

    Args:
        data_contract: The data contract
        server_name: Optional name of the server to use. If not provided, uses the first server.

    Returns:
        The selected server configuration
    """

    check_that_datacontract_contains_valid_server_configuration(data_contract, server_name)

    if data_contract.servers is None:
        return None

    if server_name is not None:
        server = next((s for s in data_contract.servers if s.server == server_name), None)
    else:
        server = data_contract.servers[0] if data_contract.servers else None
    return server


def _runs_jsonschema_checks(
    server: Server,
    check_categories: set[str] | None,
    dimensions: set[str] | None,
    quality_ids: set[str] | None,
) -> bool:
    """Whether the JSON Schema validation applies to this run.

    Shared by the execution path and the dry run so a plan cannot disagree with
    what actually runs. The JSON Schema validation emits checks of type "schema"
    throughout, so it is out of scope once a quality rule is selected by id;
    --tag selects it for the tagged schemas (see check_jsonschema).
    """
    if server.format != "json" or server.type == "kafka":
        return False
    return (
        (check_categories is None or "schema" in check_categories)
        and (dimensions is None or default_dimension("schema") in dimensions)
        and quality_ids is None
    )


def _report_dry_run(
    run,
    data_contract: OpenDataContractStandard,
    server: Server,
    specs,
    schema_name: str = "all",
    check_categories: set[str] | None = None,
    dimensions: set[str] | None = None,
    quality_ids: set[str] | None = None,
    tags: set[str] | None = None,
    config: Config | None = None,
) -> None:
    """Report the checks a run would execute, without reading any data.

    Every check is already registered as a stub by this point, so the plan is
    the stub list with a result. The JSON Schema checks are added here too: the
    schema is still built and compiled, which is what makes a dry run able to
    catch a contract that could never validate, but no file is read.
    """
    run.dryRun = True
    for spec in specs:
        # Whether the contract can be evaluated at all is what a dry run answers,
        # so a check that could not be planned keeps its own result.
        if spec.metric == MetricType.UNSUPPORTED:
            set_result(run, spec.key, ResultEnum(spec.preset_result or "warning"), spec.preset_reason)
        else:
            set_result(run, spec.key, ResultEnum.skipped, "Dry run: check not executed")

    if _runs_jsonschema_checks(server, check_categories, dimensions, quality_ids):
        check_jsonschema(run, data_contract, server, schema_name=schema_name, config=config, dry_run=True, tags=tags)

    # The blob checks read file metadata to decide which checks exist at all,
    # so they cannot be planned without reading. Say so rather than reporting a
    # plan that is quietly missing them.
    if server.type == "azure" and server.format == "metadata":
        run.checks.append(
            Check(
                type="schema",
                name="Check that blob files match the contract",
                result=ResultEnum.warning,
                reason="Checks for Azure Blob storage are not considered in dry runs.",
                engine="datacontract-cli",
            )
        )
        run.log_warn("dry run: file-metadata checks for Azure Blob storage are not included in the plan")


def process_api_response(
    run,
    data_contract: OpenDataContractStandard,
    server,
    schema_name: str = "all",
    config: Config | None = None,
    dry_run: bool = False,
    public_addresses_only: bool = False,
):
    """Fetch the API response, or with schemas that name their `endpoint` one response per schema, and return the
    local server that reads them."""
    config = Config.resolve(config)
    custom_properties = {prop.property: prop.value for prop in server.customProperties or []}
    schema_properties = {
        schema.name: {prop.property: prop.value for prop in schema.customProperties or []}
        for schema in data_contract.schema_ or []
    }
    endpoints = any("endpoint" in properties for properties in schema_properties.values())
    if endpoints:
        requests_by_file = _endpoint_requests(server, custom_properties, schema_properties, schema_name)
    else:
        for name, properties in schema_properties.items():
            request_properties = sorted({"method", "params", "body"} & set(properties))
            if request_properties:
                raise _api_request_error(
                    f"Schema {name!r} has the {request_properties[0]} custom property, which requires an endpoint "
                    "custom property."
                )
        requests_by_file = {"api_response": _api_request(server.location, custom_properties)}

    if dry_run:
        # A dry run reads nothing, so the response that would become the
        # local file is never fetched; stand in the server it would return.
        return Server(
            server="api_local",
            type="local",
            format="json",
            path="(not fetched: dry run)",
            delimiter=server.delimiter,
        )

    tmp_dir = tempfile.TemporaryDirectory(prefix="datacontract_cli_api_")
    remaining_bytes = MAX_API_RESPONSE_BYTES
    try:
        with ApiSession() as session:
            if public_addresses_only:
                confine_to_public_addresses(session)
            for file_name, (method, url, params, body) in requests_by_file.items():
                content = _fetch_api_response(
                    session, config, method, url, params, body, max_response_bytes=remaining_bytes
                )
                encoded_content = content.encode("utf-8")
                if len(encoded_content) > remaining_bytes:
                    raise DataContractException(
                        type="connection",
                        name="API response too large",
                        result=ResultEnum.error,
                        reason=f"API responses exceed the {MAX_API_RESPONSE_BYTES}-byte limit.",
                        engine="datacontract-cli",
                    )
                with open(f"{tmp_dir.name}/{file_name}.json", "wb") as f:
                    f.write(encoded_content)
                remaining_bytes -= len(encoded_content)
                run.log_info(f"Saved API response of {method} {url} to {tmp_dir.name}/{file_name}.json")
    except Exception:
        tmp_dir.cleanup()
        raise
    run.register_cleanup(tmp_dir.cleanup)
    new_server = Server(
        server="api_local",
        type="local",
        format="json",
        path=f"{tmp_dir.name}/{{model}}.json" if endpoints else f"{tmp_dir.name}/api_response.json",
        delimiter=server.delimiter,
    )
    return new_server


def _endpoint_requests(server, custom_properties: dict, schema_properties: dict, schema_name: str) -> dict[str, tuple]:
    """The request of each schema under test, at its `endpoint` below the server's location."""
    shared = sorted({"method", "params", "body"} & set(custom_properties))
    if shared:
        raise _api_request_error(
            f"The {shared[0]} custom property of the server cannot be combined with schema endpoints; "
            "set it on each schema instead."
        )
    requests_by_schema = {}
    for name, properties in schema_properties.items():
        if schema_name != "all" and name != schema_name:
            continue
        if not isinstance(properties.get("endpoint"), str):
            raise _api_request_error(f"Schema {name!r} needs an endpoint custom property with its path.")
        # the response is saved under the schema's name, which must stay a plain file name
        if name in (".", "..") or any(c in name for c in "/\\'{}\0"):
            raise _api_request_error(f"Schema {name!r} cannot be fetched from an endpoint: its name is no file name.")
        url = f"{server.location.rstrip('/')}/{properties['endpoint'].lstrip('/')}"
        requests_by_schema[name] = _api_request(url, properties)
    return requests_by_schema


def _api_request(url: str, request: dict) -> tuple[str, str, dict, typing.Any]:
    """The method, URL, query parameters, and body of a request as `method`, `params`, and `body` describe it."""
    method = str(request.get("method", "GET")).upper()
    if method not in ("GET", "POST"):
        raise _api_request_error(f"Method {request['method']!r} is not supported; use GET or POST.")
    if "body" in request and method != "POST":
        raise _api_request_error("A body requires method POST.")
    if not isinstance(request.get("params", {}), dict):
        raise _api_request_error("The params custom property must map each query parameter name to its value.")
    params = {}
    for name, value in request.get("params", {}).items():
        values = value if isinstance(value, list) else [value]
        if not all(isinstance(v, (str, int, float, bool)) for v in values):
            raise _api_request_error(
                f"Query parameter {name!r} must be a string, number, or boolean, or a list of them."
            )
        params[name] = [str(v).lower() if isinstance(v, bool) else v for v in values]
    clashes = sorted(set(params) & {name for name, _ in parse_qsl(urlsplit(url).query, keep_blank_values=True)})
    if clashes:
        raise _api_request_error(
            f"Query parameter {clashes[0]!r} is set both in the location and in the params custom property."
        )
    return method, url, params, request.get("body")


def _fetch_api_response(
    session: ApiSession,
    config: Config,
    method: str,
    url: str,
    params: dict,
    body,
    max_response_bytes: int,
) -> str:
    """The response as JSON text."""
    headers = {"Accept": "application/json, application/yaml;q=0.9, */*;q=0.8", **api_headers(config)}
    # a string is the JSON text as written, anything else is converted to JSON
    if isinstance(body, str):
        headers["Content-Type"] = "application/json"
    try:
        response = bounded_request(
            session,
            method,
            url,
            max_response_bytes=max_response_bytes,
            connect_timeout=config.get_connect_timeout(),
            params=params,
            headers=headers,
            data=body.encode() if isinstance(body, str) else None,
            json=None if isinstance(body, str) else body,
        )
        response.raise_for_status()
    except requests.exceptions.RequestException as e:
        error = private_address_refusal(e) or e
        # the API's own explanation, such as which part of the body it rejected
        answer = f" {e.response.text[:500]}" if e.response is not None and e.response.text else ""
        raise DataContractException(
            type="connection",
            name="API server connection error",
            result=ResultEnum.error,
            reason=f"Failed to fetch API response from {url}: {error}{answer}",
            engine="datacontract-cli",
        )
    content = response.text
    if "yaml" in response.headers.get("Content-Type", "").lower():
        # a YAML response is tested as the JSON it holds
        try:
            if any(isinstance(token, yaml.AliasToken) for token in yaml.scan(content, Loader=_SafeLoaderNoTimestamp)):
                raise DataContractException(
                    type="schema",
                    name="Parse API response",
                    result=ResultEnum.error,
                    reason=f"YAML aliases are not supported in the API response from {url}.",
                    engine="datacontract-cli",
                )
            documents = list(yaml.load_all(content, Loader=_SafeLoaderNoTimestamp))
        except yaml.YAMLError as e:
            raise DataContractException(
                type="schema",
                name="Parse API response",
                result=ResultEnum.error,
                reason=f"Failed to parse the YAML response from {url}: {e}",
                engine="datacontract-cli",
            )
        # a stream of several documents holds one record each
        content = json.dumps(documents[0] if len(documents) == 1 else documents, default=str)
    return content


def _api_request_error(reason: str) -> DataContractException:
    return DataContractException(
        type="general",
        name="Build the API request",
        result=ResultEnum.failed,
        reason=reason,
        engine="datacontract-cli",
    )
