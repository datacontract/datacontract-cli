import json
import logging
import os
import re
import secrets
from importlib import metadata
from typing import Annotated, Optional

import pydantic
from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.security.api_key import APIKeyHeader
from pydantic import BaseModel, Field, ValidationError

from datacontract.config import Config, known_env_names
from datacontract.config.variables import CONTRACT_VARIABLES_ENV, allowed_environment
from datacontract.data_contract import DataContract, ExportFormat
from datacontract.model.breaking import BreakingChangeEntry, Perspective
from datacontract.model.changelog import ChangelogEntry
from datacontract.model.exceptions import DataContractException, DefinitionResolutionError
from datacontract.model.run import Check, ResultEnum, Run

logger = logging.getLogger(__name__)

DATA_CONTRACT_EXAMPLE_PAYLOAD = """apiVersion: v3.2.0
kind: DataContract
id: orders
name: Orders
version: 1.0.0
status: active
description:
  purpose: "Provides order and line item data for analytics and reporting"
  usage: "Used by analytics team for sales analysis and business intelligence"
  limitations: "Contains only the last 2 years of data"
  customProperties:
    - property: "sensitivity"
      value: "secret"
      description: "Data contains personally identifiable information"
  authoritativeDefinitions:
    - url: "https://entropy-data.com/policies/gdpr-compliance"
      type: "businessDefinition"
      description: "GDPR compliance policy for handling customer data"
schema:
  - name: orders
    physicalType: TABLE
    description: All historic web shop orders since 2020-01-01. Includes successful and cancelled orders.
    properties:
      - name: order_id
        logicalType: string
        description: The internal order id for every orders. Do not show this to a customer.
        businessName: Internal Order ID
        physicalType: UUID
        examples:
          - 99e8bb10-3785-4634-9664-8dc79eb69d43
        primaryKey: true
        classification: internal
        required: true
        unique: true
      - name: customer_id
        logicalType: string
        description: A reference to the customer number
        businessName: Customer Number
        physicalType: TEXT
        examples:
          - c123456789
        required: true
        unique: false
        logicalTypeOptions:
          minLength: 10
          maxLength: 10
        authoritativeDefinitions:
          - type: definition
            url: https://example.com/definitions/sales/customer/customer_id
        tags:
          - pii:true
        classification: internal
        criticalDataElement: true
      - name: order_total
        logicalType: integer
        description: The order total amount in cents, including tax, after discounts.
          Includes shipping costs.
        physicalType: INTEGER
        examples:
          - "9999"
        quality:
          - type: text
            description: The order_total equals the sum of all related line items.
        required: true
        businessName: Order Amount
      - name: order_timestamp
        logicalType: timestamp
        description: The time including timezone when the order payment was successfully
          confirmed.
        physicalType: TIMESTAMPTZ
        businessName: Order Date
        examples:
          - "2025-03-01 14:30:00+01"
      - name: order_status
        businessName: Status
        description: The business status of the order
        logicalType: string
        physicalType: TEXT
        examples:
          - shipped
        quality:
          - type: library
            description: Ensure that there are no other status values.
            metric: invalidValues
            arguments:
              validValues:
                - pending
                - paid
                - processing
                - shipped
                - delivered
                - cancelled
                - refunded
            mustBe: 0
    quality:
      - type: library
        metric: rowCount
        mustBeGreaterThan: 100000
        description: If there are less than 100k rows, something is wrong.
  - name: line_items
    physicalType: table
    description: Details for each item in an order
    properties:
      - name: line_item_id
        logicalType: string
        description: Unique identifier for the line item
        physicalType: UUID
        examples:
          - 12c9ba21-0c44-4e29-ba72-b8fd01c1be30
        logicalTypeOptions:
          format: uuid
        required: true
        primaryKey: true
      - name: sku
        logicalType: string
        businessName: Stock Keeping Unit
        description: Identifier for the purchased product
        physicalType: TEXT
        examples:
          - 111222333
        required: true
      - name: price
        logicalType: integer
        description: Price in cents for this line item including tax
        physicalType: INTEGER
        examples:
          - 9999
        required: true
      - name: order_id
        required: false
        primaryKey: false
        logicalType: string
        physicalType: UUID
        relationships:
          - type: foreignKey
            to: orders.order_id
servers:
  - server: production
    environment: prod
    type: postgres
    host: aws-1-eu-central-2.pooler.supabase.com
    port: 6543
    database: postgres
    schema: dp_orders_v1
team:
  name: sales
  description: This data product is owned by the "Sales" team
  members:
    - username: john@example.com
      name: John Doe
      role: Owner
  authoritativeDefinitions:
    - type: slack
      url: https://slack.example.com/teams/sales
roles:
  - role: analyst_us
    description: Read access for analytics to US orders
  - role: analyst_eu
    description: Read access for analytics to EU orders
slaProperties:
  - property: availability
    value: 99.9%
    description: Data platform uptime guarantee
  - property: retention
    value: "1"
    unit: year
    description: Data will be deleted after 1 year
  - property: freshness
    value: "24"
    unit: hours
    description: Within 24 hours of order placement
  - property: support
    value: business hours
    description: Support only during business hours
price:
  priceAmount: 0
  priceCurrency: USD
  priceUnit: monthly
tags:
  - e-commerce
  - transactions
  - pii
customProperties:
  - property: dataPlatformRole
    value: role_orders_v1
contractCreatedTs: "2025-01-15T10:00:00Z"
"""


def _require_schema_url(schema: str | None) -> str | None:
    """Reject anything that is not an http(s) URL.

    The parameter is documented as a URL, but `fetch_schema` falls through to the
    filesystem for anything else — so without this a caller could have the server
    open its own files, and tell existing paths from missing ones by the error it
    got back.
    """
    if schema is None:
        return None
    if not schema.startswith(("http://", "https://")):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="The schema parameter must be an http:// or https:// URL.",
        )
    return schema


def _cli_version() -> str:
    try:
        return metadata.version("datacontract-cli")
    except metadata.PackageNotFoundError:
        return "0.0.0"


API_DESCRIPTION = """
The Data Contract CLI as a web server. Every endpoint takes an
[ODCS](https://bitol-io.github.io/open-data-contract-standard/) data contract and runs one of the
CLI commands against it, so anything `datacontract test|lint|export|changelog` can do on the command
line can be done over HTTP.

The data contract is the request body: `POST` it as `application/yaml` (or as a JSON string) —
there is no contract storage, every request is self-contained.

## Authentication

Every endpoint requires the header `x-api-key` with the value of the environment variable
`DATACONTRACT_CLI_API_KEY` the server was started with, and answers `401` when the header is missing
and `403` when it is wrong. The server does not start without that variable.

## Contracts are untrusted

A posted contract carries SQL and names the hosts to connect to, so the server treats it as
untrusted input: a `quality.type: sql` rule must be a read-only query, a credential held in the
server's environment is never sent to a host the contract names, a `publish_url` may only point at
the Entropy Data platform or the host configured via `ENTROPY_DATA_HOST`, and `servers[].type: local`
is refused so a caller cannot read the server's own files, an `api` server's requests may not
reach a private network address, and an `s3` server's `endpointUrl` must be Amazon S3 or Google Cloud
Storage. Set `DATACONTRACT_CLI_API_ALLOW_LOCAL_FILES=true` if the deployment
serves its own files on purpose; the contract is then still confined to the paths it declares. Set
`DATACONTRACT_CLI_API_ALLOW_PRIVATE_NETWORK=true` to test APIs or S3-compatible storage in the
server's own network.

## Connecting to data sources

`POST /test` needs credentials for the server described in the contract's `servers` section. Provide
them either as environment variables when starting the server, or per request as `datacontract-*`
headers, which are matched case-insensitively and map mechanically to the environment variable names
(`datacontract-snowflake-password` sets `DATACONTRACT_SNOWFLAKE_PASSWORD` for that request only).
Per-request headers are never written to the process environment, so one server can serve several
tenants. Send them over HTTPS only.

See [Configuration](https://cli.datacontract.com/configuration) for the full list of options.
"""

API_KEY_ENV = "DATACONTRACT_CLI_API_KEY"

api_key_header = APIKeyHeader(
    name="x-api-key",
    description=f"The secret the server was started with in the environment variable `{API_KEY_ENV}`.",
    auto_error=False,  # check_api_key tells a missing key from a wrong one
)


def check_api_key(api_key: Annotated[str | None, Depends(api_key_header)]) -> None:
    correct_api_key = os.getenv(API_KEY_ENV)
    if not correct_api_key:
        # `datacontract api` refuses to start without a key, but any ASGI server can load this app directly.
        logger.error("Environment variable DATACONTRACT_CLI_API_KEY is not set. Refusing the request.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"This server has no API key configured. Set the environment variable {API_KEY_ENV} "
            "on the server running this API.",
        )
    if not api_key:
        logger.warning("The API key is missing.")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing API key. Use Header 'x-api-key' to provide the API key.",
        )
    if not secrets.compare_digest(api_key.encode(), correct_api_key.encode()):
        logger.warning("The provided API key is not correct.")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="The provided API key is not correct.",
        )
    logger.info("Request authenticated with API key.")


# The endpoints are plain `def`, not `async def`: they block on data sources, and FastAPI runs
# plain functions in a thread pool, so one slow test does not stall every other request.
app = FastAPI(
    # On the app rather than on each endpoint, so that no endpoint can be added without it.
    # The Swagger UI and the OpenAPI document stay public: they are where a browser user enters the key.
    dependencies=[Depends(check_api_key)],
    docs_url="/",
    title="Data Contract CLI API",
    summary="Test, lint, export, and compare data contracts over HTTP.",
    description=API_DESCRIPTION,
    version=_cli_version(),
    license_info={
        "name": "MIT License",
        "identifier": "MIT",
    },
    contact={
        "name": "Data Contract CLI",
        "url": "https://cli.datacontract.com/",
    },
    # Relative, so the document works for any deployment. A second, absolute entry would
    # show up as a target in the Swagger UI dropdown and invite sending contracts there.
    servers=[{"url": "/", "description": "The server this document was loaded from"}],
    openapi_tags=[
        {
            "name": "test",
            "description": "Run the schema and quality tests of a data contract against the actual data.",
            "externalDocs": {
                "description": "Documentation",
                "url": "https://cli.datacontract.com/testing/",
            },
        },
        {
            "name": "lint",
            "description": "Validate that a data contract is syntactically correct and follows the standard.",
            "externalDocs": {
                "description": "Documentation",
                "url": "https://cli.datacontract.com/commands/lint",
            },
        },
        {
            "name": "export",
            "description": "Convert a data contract into another format, such as SQL DDL, Avro, or dbt.",
            "externalDocs": {
                "description": "Documentation",
                "url": "https://cli.datacontract.com/exports/",
            },
        },
        {
            "name": "changelog",
            "description": "Compare two versions of a data contract and list what changed.",
            "externalDocs": {
                "description": "Documentation",
                "url": "https://cli.datacontract.com/commands/changelog",
            },
        },
        {
            "name": "breaking",
            "description": "Compare two versions of a data contract and grade each change by compatibility impact.",
            "externalDocs": {
                "description": "Documentation",
                "url": "https://cli.datacontract.com/commands/breaking",
            },
        },
    ],
)


@app.exception_handler(pydantic.ValidationError)
def _validation_error(request: Request, e: pydantic.ValidationError):
    return JSONResponse(status_code=422, content={"detail": f"Invalid data contract: {e}"})


@app.exception_handler(DataContractException)
def _data_contract_exception(request: Request, e: DataContractException):
    return JSONResponse(status_code=422, content={"detail": f"Data Contract Validation Failure: {e}"})


@app.exception_handler(DefinitionResolutionError)
def _definition_resolution_error(request: Request, e: DefinitionResolutionError):
    # The reason names the host that was contacted and what it answered.
    # Omit for security reasons.
    logger.warning("Definition resolution failed: %s", e)
    return JSONResponse(status_code=422, content={"detail": f"Could not resolve authoritative definition '{e.url}'."})


_fastapi_openapi = app.openapi


def _openapi_with_external_docs() -> dict:
    """Add the document-level `externalDocs`, which FastAPI has no constructor argument for."""
    schema = _fastapi_openapi()
    schema.setdefault(
        "externalDocs",
        {
            "description": "Data Contract CLI documentation",
            "url": "https://cli.datacontract.com/api",
        },
    )
    return schema


app.openapi = _openapi_with_external_docs

# Contracts posted to this server arrive over HTTP from callers we do not trust,
# so a credential the server holds in its environment must never be sent to a
# host the contract names. The `edit` server reuses the `test` handler for a
# local file the user owns, so it does not set this flag and is not guarded.
app.state.untrusted_contracts = True

# No CORS middleware: the only browser client is the Swagger UI served at "/",
# which is same-origin and therefore not subject to CORS. Every other client
# (curl, the SDK, CI) is not a browser and ignores CORS. Allowing arbitrary
# origins would only let a page the operator happens to visit drive this server
# and read its responses, so the safe default is to send no CORS headers at all.


class ErrorResponse(BaseModel):
    """The body returned for a request that could not be handled."""

    detail: str = Field(
        description="A human-readable explanation of why the request failed.",
        examples=["Missing API key. Use Header 'x-api-key' to provide the API key."],
    )


class RequestValidationErrorItem(BaseModel):
    """A single violation found while validating the request itself."""

    loc: list[str | int] = Field(description="The path to the offending part of the request.")
    msg: str = Field(description="What is wrong with it.")
    type: str = Field(description="The machine-readable error type.")


class UnprocessableEntityResponse(BaseModel):
    """The body returned for a request that is well-formed but cannot be processed."""

    detail: str | list[RequestValidationErrorItem] = Field(
        description="A message explaining why the request was rejected, or — when the request itself "
        "failed validation — one entry per violation.",
        examples=["The schema parameter must be an http:// or https:// URL."],
    )


AUTHENTICATION_RESPONSES: dict[int | str, dict] = {
    401: {
        "description": "The API key is missing.",
        "model": ErrorResponse,
        "content": {
            "application/json": {
                "example": {"detail": "Missing API key. Use Header 'x-api-key' to provide the API key."}
            }
        },
    },
    403: {
        "description": "The provided API key is not correct.",
        "model": ErrorResponse,
        "content": {"application/json": {"example": {"detail": "The provided API key is not correct."}}},
    },
}


_CONFIG_HEADER_PREFIX = "datacontract-"

# Options naming a file or folder on the server's disk, the server's own workload identity, or the code that
# connects: the operator's to choose, never the caller's, or a caller could have the server log in as the operator
# to a host of their choosing.
_SERVER_ONLY_OPTIONS = frozenset(
    {
        "DATACONTRACT_CUSTOM_QUALITY_CHECKS",
        "DATACONTRACT_SNOWFLAKE_PRIVATE_KEY_FILE",
        "DATACONTRACT_SNOWFLAKE_PRIVATE_KEY_PATH",
        "DATACONTRACT_SNOWFLAKE_TOKEN_FILE_PATH",
        "DATACONTRACT_SNOWFLAKE_WORKLOAD_IDENTITY_PROVIDER",
        "DATACONTRACT_SQLSERVER_TOKEN_FILE_PATH",
        "DATACONTRACT_BIGQUERY_ACCOUNT_INFO_JSON_PATH",
        "DATACONTRACT_DATABRICKS_PROFILE",
        "DATACONTRACT_ORACLE_CLIENT_DIR",
        "DATACONTRACT_DUCKDB_DATABASE",
        # An Iceberg catalog, its type, its properties and the storage it reads table metadata from name the
        # files to read and the Python classes to load
        "DATACONTRACT_ICEBERG_CATALOG_URL",
        "DATACONTRACT_ICEBERG_CATALOG_TYPE",
        "DATACONTRACT_ICEBERG_PROPERTIES",
        "DATACONTRACT_ICEBERG_S3_ENDPOINT",
    }
)


def config_from_headers(headers) -> "Config | None":
    """Build a per-request Config from configuration option headers.

    Header names are matched case-insensitively and map mechanically to the env
    var names: uppercase, dashes to underscores — ``datacontract-snowflake-password``
    → ``DATACONTRACT_SNOWFLAKE_PASSWORD``, ``entropy-data-api-key`` →
    ``ENTROPY_DATA_API_KEY``. Returns None when no config headers are present,
    so env-var-configured deployments behave exactly as before. Unknown
    ``datacontract-*`` option names are rejected with a 400, and so are options
    only the operator may set.
    """
    known = known_env_names()
    values = {}
    for name, value in headers.items():
        lowered = name.lower()
        env = lowered.upper().replace("-", "_")
        if lowered.startswith(_CONFIG_HEADER_PREFIX) or env in known:
            if env in _SERVER_ONLY_OPTIONS:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"{env} is set on the API server. It is not possible to override it per request.",
                )
            values[env] = value
    if not values:
        return None
    try:
        return Config.resolve(values)
    except (ValueError, ValidationError) as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid datacontract-* configuration header: {e}",
        )


def _parse_filters_query(filters: str | None) -> dict[str, str] | None:
    """Parse the `filters` query parameter (JSON object mapping schema name to predicate)."""
    if filters is None:
        return None
    detail = (
        "The filters parameter must be a JSON object mapping schema name to a SQL predicate, "
        'e.g., {"orders": "ingested_at >= CURRENT_DATE - 1"}.'
    )
    try:
        parsed = json.loads(filters)
    except json.JSONDecodeError:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=detail)
    if (
        not isinstance(parsed, dict)
        or not parsed
        or not all(isinstance(predicate, str) and predicate.strip() for predicate in parsed.values())
    ):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=detail)
    return {schema_name: predicate.strip() for schema_name, predicate in parsed.items()}


# For each server type whose connection host can be taken from the posted
# contract: (the Server attribute that names the connection target, the Config
# field an operator sets to pin that target in the environment or None when the
# type has no such field, the Config fields that hold a connection secret).
# See _reject_environment_credentials_to_untrusted_host.
_ENVIRONMENT_CREDENTIAL_TARGETS: dict[str, tuple[str, str | None, tuple[str, ...]]] = {
    "postgres": ("host", "postgres_host", ("postgres_password",)),
    "mysql": ("host", "mysql_host", ("mysql_password",)),
    "oracle": ("host", "oracle_host", ("oracle_password",)),
    "impala": ("host", "impala_host", ("impala_password",)),
    "trino": ("host", "trino_host", ("trino_password", "trino_jwt_token", "trino_http_headers")),
    "exasol": ("host", "exasol_host", ("exasol_password",)),
    "clickhouse": ("host", "clickhouse_host", ("clickhouse_password",)),
    "hive": ("host", "hive_host", ("hive_password",)),
    "dremio": ("host", "dremio_host", ("dremio_password", "dremio_token")),
    "redshift": ("host", "redshift_host", ("redshift_password",)),
    "sqlserver": (
        "host",
        "sqlserver_host",
        ("sqlserver_password", "sqlserver_client_secret", "sqlserver_token_file_path"),
    ),
    "mssql": ("host", "sqlserver_host", ("sqlserver_password", "sqlserver_client_secret", "sqlserver_token_file_path")),
    "snowflake": (
        "account",
        "snowflake_account",
        (
            "snowflake_password",
            "snowflake_token",
            "snowflake_private_key",
            "snowflake_private_key_file",
            "snowflake_private_key_path",
            "snowflake_token_file_path",
            "snowflake_workload_identity_provider",
        ),
    ),
    "databricks": (
        "host",
        "databricks_server_hostname",
        ("databricks_token", "databricks_client_secret", "databricks_profile"),
    ),
    # Kafka's broker host is always the contract's `server.host` (no environment
    # option pins it), so an environment-held SASL password can never be paired
    # with a posted contract safely -- host_field is None, so it is always rejected.
    "kafka": ("broker host", None, ("kafka_sasl_password",)),
    # Nothing pins an API server's location or a HANA host either.
    "api": ("location", None, ("api_header_authorization", "api_header_x_api_key")),
    "hana": ("host", None, ("hana_password",)),
}


def _own_identity(server_type: str, config) -> tuple[str, tuple[str, ...]] | None:
    """The login of this server itself that a test would use, for which no option holds a secret, and the
    Config fields that select that login or whom it logs in as. None when the test brings a credential."""
    if server_type in ("sqlserver", "mssql"):
        from datacontract.engines.ibis.connections.connect import sqlserver_authentication

        mode = sqlserver_authentication(config)
        if mode in ("cli", "windows"):
            return f"its own {mode} login", ("sqlserver_authentication", "sqlserver_trusted_connection")
    if server_type == "redshift":
        mode = (config.get_redshift_authentication() or "").strip().lower()
        own_keys = all(
            config.option_source(field) == "request" for field in ("s3_access_key_id", "s3_secret_access_key")
        )
        # Without a mode, a missing password selects IAM
        if not own_keys and (mode == "iam" or not mode and not config.get_redshift_password()):
            return "its AWS identity", (
                "redshift_authentication",
                "redshift_cluster_identifier",
                "redshift_workgroup",
                "redshift_username",
                "redshift_db_user",
                "redshift_db_groups",
                "redshift_auto_create",
            )
    return None


def _selected_server(body: str, server_name: str | None, config):
    """The contract and the server the request would test, or (None, None) when it tests no server.

    A contract that cannot be read here is refused, though the run would report it as well: where the two
    read it differently, a guard that passed on a failure would let the run go ahead unchecked.
    """
    from datacontract.engines.data_contract_test import resolve_server
    from datacontract.lint import resolve
    from datacontract.model.server import get_server_type

    try:
        data_contract = resolve.resolve_data_contract(data_contract_str=body, config=config, configured_host_only=True)
        if not data_contract.servers:
            return None, None
        # Guard the server type the test will connect to: references like ${VAR:-local} resolved, and
        # `custom` + customType or an ODCS synonym such as `postgresql` mapped to the type the CLI dispatches on.
        variables = allowed_environment(_allowed_contract_variables())
        server = resolve_server(data_contract, server_name, config, Run.create_run(), variables)
        if server is None:
            return None, None
        return data_contract, server.model_copy(update={"type": get_server_type(server)})
    except Exception as e:
        reason = e.reason if isinstance(e, DataContractException) else "It could not be read."
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"The data contract was not tested: {reason}"
        ) from e


# Server types that read their data through the local filesystem of the machine
# running the test, rather than from a remote data source.
_LOCAL_SERVER_TYPES = frozenset({"local", "duckdb"})

ALLOW_LOCAL_FILES_ENV = "DATACONTRACT_CLI_API_ALLOW_LOCAL_FILES"
ALLOW_PRIVATE_NETWORK_ENV = "DATACONTRACT_CLI_API_ALLOW_PRIVATE_NETWORK"
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def _allowed_contract_variables() -> list[str]:
    """The variable-name globs a posted contract may resolve; none by default."""
    return (os.getenv(CONTRACT_VARIABLES_ENV) or "").split(",")


def _local_files_allowed() -> bool:
    """Whether the operator opted in to serving data from the server's own disk.

    Off by default. A deployment that mounts the data next to the API -- the data
    directory in the container, say -- turns it on, accepting that a caller then
    picks the path.
    """
    return (os.getenv(ALLOW_LOCAL_FILES_ENV) or "").strip().lower() in _TRUTHY


def _private_network_allowed() -> bool:
    """Whether the operator lets a posted contract reach private network addresses."""
    return (os.getenv(ALLOW_PRIVATE_NETWORK_ENV) or "").strip().lower() in _TRUTHY


def _reject_local_server_type(body: str, server_name: str | None, config) -> None:
    """Keep a posted contract from reading the server's own disk.

    `type: local` points the test at a path on the machine running it. For the
    API server that machine is not the caller's, so the path is not theirs to
    name -- and the result would tell them what is in it.
    """
    from datacontract.config import Config
    from datacontract.engines.ibis.connections.duckdb_connection import check_remote_location

    if _local_files_allowed():
        return
    data_contract, server = _selected_server(body, server_name, Config.resolve(config))
    if server is None:
        return
    check_remote_location(server, data_contract.schema_)
    if server.type not in _LOCAL_SERVER_TYPES:
        return
    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail=(
            f"Server type '{server.type}' reads from the file system of the server running this API, "
            f"so it is refused. Use a server type that names a data source, such as s3, gcs, azure, "
            f"postgres, or snowflake — or start the API server with --allow-local-files if this deployment serves "
            f"its own files on purpose."
        ),
    )


# The S3 endpoints that neither are on the private network nor redirect there. Website endpoints can redirect.
_PUBLIC_S3_ENDPOINT = re.compile(
    r"(https?://)?(s3([.-](dualstack|fips|accelerate|[a-z]{2}(-[a-z]+)+-\d))*\.amazonaws\.com(\.cn)?"
    r"|storage\.googleapis\.com)/?",
    re.IGNORECASE,
)


def _reject_private_network_endpoint(body: str, server_name: str | None, config) -> None:
    """Keep a posted contract from reading HTTP services in the server's own network as if they were S3.

    An address check is not enough: duckdb follows redirects, so a public endpoint can lead to a private address.
    """
    from datacontract.config import Config

    if _private_network_allowed():
        return
    _, server = _selected_server(body, server_name, Config.resolve(config))
    if server is None or server.type != "s3" or not server.endpointUrl:
        return
    if _PUBLIC_S3_ENDPOINT.fullmatch(server.endpointUrl):
        return
    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail="The endpointUrl of the s3 server is neither Amazon S3 nor Google Cloud Storage, so it may lead into the "
        "network of the server running this API. Start the API server with --allow-private-network to allow it.",
    )


def _reject_unpinned_iceberg_catalog(body: str, server_name: str | None, config) -> None:
    """Keep a posted contract from choosing the Iceberg catalog.

    The catalog answers with the locations of the data files, which may be on this server's disk,
    and with the Python class that reads them. So only the operator's catalog is opened.
    """
    from datacontract.config import Config

    resolved = Config.resolve(config)
    _, server = _selected_server(body, server_name, resolved)
    if server is None or server.type != "iceberg" or resolved.option_source("iceberg_catalog_url") == "env":
        return
    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail="This server tests Iceberg tables only in the catalog set in its environment, not in one a posted "
        "data contract names. Set DATACONTRACT_ICEBERG_CATALOG_URL on the server.",
    )


def _reject_environment_credentials_to_untrusted_host(body: str, server_name: str | None, config) -> None:
    """Keep an environment-held data-source credential from reaching a host the
    posted contract chose.

    A contract that arrives over HTTP is untrusted. If it could name the
    connection host (its ``servers`` section) while the server supplies the
    password from its own environment, an attacker could point the host at their
    own machine and capture that password. So when a credential for the selected
    server's type resolves from the environment, the connection target must
    resolve from the environment too -- not from the contract, and not from a
    per-request header (a caller who brings the whole credential set may still
    aim it wherever they like; only the server's environment secret is pinned).
    """
    from datacontract.config import Config
    from datacontract.config.settings import env_name

    resolved = Config.resolve(config)
    _, server = _selected_server(body, server_name, resolved)
    if server is None:
        return
    guard = _ENVIRONMENT_CREDENTIAL_TARGETS.get(server.type)
    if guard is None:
        return
    target_attr, host_field, secret_fields = guard
    held = [
        env_name(field, Config.model_fields[field]) for field in secret_fields if resolved.option_source(field) == "env"
    ]
    # Snowflake's host and port override the address the pinned account resolves to.
    pinned_fields = ("snowflake_host", "snowflake_port") if server.type == "snowflake" else ()
    if identity := _own_identity(server.type, resolved):
        label, pinned_fields = identity
        held.append(label)
    if (
        server.type == "kafka"
        and resolved.option_source("kafka_schema_registry_password") == "env"
        and resolved.option_source("kafka_schema_registry_url") == "request"
    ):
        held.append("DATACONTRACT_KAFKA_SCHEMA_REGISTRY_PASSWORD")
        pinned_fields = ("kafka_schema_registry_url",)
    if not held:
        return  # this server adds no credential of its own; nothing to protect
    overrides = [
        env_name(field, Config.model_fields[field])
        for field in pinned_fields
        if resolved.option_source(field) == "request"
    ]
    host_is_pinned = host_field is not None and resolved.option_source(host_field) == "env"
    if overrides and (host_is_pinned or server.type == "kafka"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"{', '.join(overrides)} cannot be set per request while the API server uses its own {server.type} "
            f"credential ({', '.join(held)}). Remove it, or send all credentials with the request.",
        )
    if host_is_pinned:
        return  # the operator pinned the target host; the contract's host is ignored
    if host_field is not None:
        env_var = env_name(host_field, Config.model_fields[host_field])
        detail = (
            f"This server holds a credential for {server.type} servers in its environment ({', '.join(held)}), so the "
            f"connection {target_attr} must also come from the server's environment ({env_var}); it will not "
            f"be taken from the posted data contract. Set {env_var}, or send the full set of credentials with "
            f"the request instead of relying on the server's environment."
        )
    else:
        detail = (
            f"This server holds a credential for {server.type} servers in its environment ({', '.join(held)}), but "
            f"their {target_attr} can only come from the posted data contract, so the credential cannot be pinned to "
            f"a trusted target. Send the credentials as request headers instead "
            f"({', '.join(name.lower().replace('_', '-') for name in held)})."
        )
    raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=detail)


# The fields backing the platform API key and host, in the fallback order
# _get_api_key / _get_host read them (current name first, deprecated synonyms after).
_PLATFORM_KEY_FIELDS = ("entropy_data_api_key", "datamesh_manager_api_key", "datacontract_manager_api_key")
_PLATFORM_HOST_FIELDS = ("entropy_data_host", "datamesh_manager_host", "datacontract_manager_host")


def _reject_unpinned_publish_url(publish_url: str | None) -> None:
    """Keep the API server from POSTing test results to a caller-chosen host.

    `publish_url` names where the finished run — check details, failed-row
    samples — is POSTed, so an arbitrary URL would let a caller aim a blind
    POST into the operator's network and exfiltrate the results. The target
    must be a platform URL as the server's own environment sees it: a
    per-request `entropy-data-host` header does not widen the set, or the
    guard would be the caller's to configure.
    """
    from datacontract.integration.entropy_data import is_platform_url

    if publish_url is None or is_platform_url(publish_url, None):
        return
    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail=(
            "The publish_url must point at the Entropy Data platform. To publish to a self-hosted "
            "deployment, set the environment variable ENTROPY_DATA_HOST on the server running this "
            "API to that host."
        ),
    )


def _reject_request_platform_host_with_environment_key(config) -> None:
    """Keep the environment-held platform API key from following a request-chosen host.

    The platform host decides where the Entropy Data API key travels, and it can
    be set per request (`entropy-data-host` header). A request that supplies the
    host while the key resolves from the server's environment could therefore
    aim that key at its own machine — same rule as the data sources: an
    environment credential goes only to an environment-pinned destination. A
    caller who brings the key itself may aim it wherever they like.
    """
    from datacontract.config import Config

    resolved = Config.resolve(config)
    key_source = next(
        (source for field in _PLATFORM_KEY_FIELDS if (source := resolved.option_source(field)) is not None), None
    )
    if key_source != "env":
        return
    if not any(resolved.option_source(field) == "request" for field in _PLATFORM_HOST_FIELDS):
        return
    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail=(
            "This server holds an Entropy Data API key in its environment, so the platform host must "
            "also come from the server's environment (ENTROPY_DATA_HOST); it will not be taken from a "
            "request header. Remove the entropy-data-host header, or send the API key with the request "
            "instead of relying on the server's environment."
        ),
    )


@app.post(
    "/test",
    tags=["test"],
    operation_id="testDataContract",
    summary="Run the tests of a data contract",
    description="""
Run the schema and quality tests of a data contract against the actual data. The Data Contract CLI
connects to the data source described by the contract's `servers` section, so this usually requires
credentials — set them as environment variables when starting the server, or send them per request
as `datacontract-*` headers (see the API description).

`POST` the data contract as `application/yaml`. The response is a test run with one check per
executed test; `result` is `passed` only if every check passed. Note that a failed test is a
`200 OK` with `"result": "failed"` — a non-2xx status means the request itself could not be
handled. A contract that cannot be read, or a `server` that it does not list, gets a `422`.
            """,
    response_description="The test run, with one check per executed test.",
    responses={
        **AUTHENTICATION_RESPONSES,
        400: {
            "description": "A `datacontract-*` header does not name a known configuration option, "
            "or its value is not valid for that option.",
            "model": ErrorResponse,
            "content": {
                "application/json": {
                    "example": {
                        "detail": "Invalid datacontract-* configuration header: "
                        "DATACONTRACT_SNOWFLAKE_LOGIN_TIMEOUT: input should be a valid integer"
                    }
                }
            },
        },
        422: {
            "description": "The data contract cannot be read, `server` names a server it does not list, "
            "`filter` and `filters` were both given, `filters` is not a JSON object "
            "mapping schema name to a SQL predicate, or `publish_url` does not point at the Entropy "
            "Data platform or the host configured via `ENTROPY_DATA_HOST`.",
            "model": UnprocessableEntityResponse,
        },
    },
    response_model_exclude_none=True,
    response_model_exclude_unset=True,
)
def test(
    request: Request,
    body: Annotated[
        str,
        Body(
            title="Data Contract YAML",
            media_type="application/yaml",
            examples=[DATA_CONTRACT_EXAMPLE_PAYLOAD],
        ),
    ],
    server: Annotated[
        str | None,
        Query(
            description="The server name to test. Optional, if there is only one server.",
            examples=["production"],
        ),
    ] = None,
    publish_url: Annotated[
        str | None,
        Query(
            description="URL to publish test results. Optional, if you want to publish the test results to a Data Mesh Manager or Data Contract Manager. Example: https://api.datamesh-manager.com/api/test-results. "
            "Must point at the Entropy Data platform, or at the host configured on this server "
            "via the environment variable ENTROPY_DATA_HOST — other hosts are refused with 422.",
            examples=["https://api.datamesh-manager.com/api/test-results"],
        ),
    ] = None,
    filter: Annotated[
        str | None,
        Query(
            description="A SQL predicate to filter the rows under test, in the dialect of the server. "
            "Only works if a single schema is tested; for contracts with multiple schemas, use filters. "
            "Schema checks and custom SQL queries are not filtered.",
            examples=["ingested_at >= CURRENT_DATE - 1"],
        ),
    ] = None,
    filters: Annotated[
        str | None,
        Query(
            description="Row filters per schema, as a JSON object mapping schema name to SQL predicate. "
            "Schema checks and custom SQL queries are not filtered.",
            examples=['{"orders": "ingested_at >= CURRENT_DATE - 1"}'],
        ),
    ] = None,
) -> Run:
    parsed_filters = _parse_filters_query(filters)
    if filter is not None and parsed_filters is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Use either the filter or the filters parameter, not both.",
        )
    logger.info("Testing data contract...")
    config = config_from_headers(request.headers)
    untrusted_contract = getattr(request.app.state, "untrusted_contracts", False)
    if untrusted_contract:
        _reject_unpinned_publish_url(publish_url)
        _reject_request_platform_host_with_environment_key(config)
        _reject_environment_credentials_to_untrusted_host(body, server, config)
        _reject_unpinned_iceberg_catalog(body, server, config)
        _reject_private_network_endpoint(body, server, config)
        _reject_local_server_type(body, server, config)
    return DataContract(
        data_contract_str=body,
        server=server,
        publish_url=publish_url,
        fastapi_url=str(request.url),
        config=config,
        filter=filter,
        filters=parsed_filters,
        untrusted_contract=untrusted_contract,
        allowed_variables=_allowed_contract_variables(),
        allow_private_network=_private_network_allowed(),
    ).test()


class LintResponse(BaseModel):
    """The outcome of validating a data contract against the schema."""

    result: ResultEnum = Field(
        description="`passed` if the data contract is valid, otherwise the most severe check result.",
        examples=["passed"],
    )
    checks: list[Check] = Field(
        description="One entry per validation performed. A valid contract yields a single passed check; "
        "an invalid one yields a failed check per schema violation.",
    )


@app.post(
    "/lint",
    tags=["lint"],
    operation_id="lintDataContract",
    summary="Validate that a data contract is correctly formatted",
    description="""
Validate that the data contract is syntactically correct and conforms to the Open Data Contract
Standard. No data source is contacted, so no credentials are needed.

An invalid contract is reported as a `200 OK` with `"result": "failed"` and one check per schema
violation — not as an error status. A `schema` that is not an `http(s)` URL is rejected with `422`.
            """,
    response_description="The lint result, with one check per validation performed.",
    responses={
        **AUTHENTICATION_RESPONSES,
        422: {
            "description": "The `schema` parameter is not an `http(s)` URL.",
            "model": UnprocessableEntityResponse,
        },
    },
)
def lint(
    body: Annotated[
        str,
        Body(
            title="Data Contract YAML",
            media_type="application/yaml",
            examples=[DATA_CONTRACT_EXAMPLE_PAYLOAD],
        ),
    ],
    schema: Annotated[
        str | None,
        Query(
            examples=["https://datacontract.com/datacontract.schema.json"],
            description="The JSON Schema to validate against, as an `http(s)` URL. "
            "Defaults to the schema for the contract's `apiVersion`.",
        ),
    ] = None,
    all_errors: Annotated[
        bool,
        Query(description="Report all JSON Schema validation errors instead of only the first one."),
    ] = False,
) -> LintResponse:
    from datacontract.integration.entropy_data import is_platform_url

    data_contract = DataContract(
        data_contract_str=body,
        schema_location=_require_schema_url(schema),
        all_errors=all_errors,
        untrusted_contract=True,
        # the operator's own platform may well be in the private network
        allow_private_network=_private_network_allowed() or (schema is not None and is_platform_url(schema, None)),
    )
    lint_result = data_contract.lint()
    return LintResponse(result=lint_result.result, checks=lint_result.checks)


class ChangelogRequest(BaseModel):
    """The two data contract versions to compare."""

    v1: str = Field(
        default=DATA_CONTRACT_EXAMPLE_PAYLOAD,
        title="Source Data Contract YAML",
        description="The data contract as it was before, as a YAML string.",
    )
    v2: str = Field(
        default=DATA_CONTRACT_EXAMPLE_PAYLOAD,
        title="Target Data Contract YAML",
        description="The data contract as it is now, as a YAML string.",
    )


class ChangelogResponse(BaseModel):
    """The differences between two versions of a data contract."""

    summary: list[ChangelogEntry] = Field(
        description="One entry per changed element, rolled up to the level a reader cares about "
        "(a renamed property is one entry, not one per changed attribute). Values are omitted.",
    )
    entries: list[ChangelogEntry] = Field(
        description="Every individual change, with the old and new value.",
    )


class BreakingChangesResponse(BaseModel):
    """Every change between two versions of a data contract, each graded `info`, `warning` or `error`."""

    summary: list[BreakingChangeEntry] = Field(
        description="One entry per changed element, graded by the most severe change. A property whose type and requiredness "
        "both changed appears once.",
    )
    entries: list[BreakingChangeEntry] = Field(
        description="Every single change with its grade and the old and new value.",
    )
    perspective: Perspective = Field(
        description="Whose expectations the changes were graded against: `consumer` or `producer`.",
    )
    is_breaking: bool = Field(
        description="Whether any detected change is classified as an error-level breaking change.",
    )


@app.post(
    "/changelog",
    tags=["changelog"],
    operation_id="changelogBetweenDataContracts",
    summary="Show a changelog between two data contracts",
    description="""
Compare two versions of an ODCS data contract and return what changed between them. Useful to
decide whether a new version is a breaking change before publishing it.

`POST` a JSON body with `v1` (before) and `v2` (after) as YAML strings. A contract that cannot be
parsed is answered with `422`.
    """,
    response_description="The changelog, as a rolled-up summary and the individual changes.",
    responses={
        **AUTHENTICATION_RESPONSES,
        422: {
            "description": "One of the two data contracts is not valid YAML or not a valid data contract.",
            "model": UnprocessableEntityResponse,
            "content": {"application/json": {"example": {"detail": "Invalid YAML: while parsing a block mapping"}}},
        },
    },
)
def changelog_endpoint(
    body: ChangelogRequest,
) -> ChangelogResponse:
    result = DataContract(data_contract_str=body.v1, untrusted_contract=True).changelog(
        DataContract(data_contract_str=body.v2, untrusted_contract=True)
    )
    return ChangelogResponse(summary=result.summary, entries=result.entries)


@app.post(
    "/breaking",
    tags=["breaking"],
    operation_id="breakingChangesDataContracts",
    summary="Show compatibility impact between two data contracts.",
    description="""
Compare two versions of an ODCS data contract and detect backward-incompatible changes.

`POST` a JSON body with `v1` (before) and `v2` (after) as YAML strings. A contract that cannot be
parsed is answered with `422`.
    """,
    response_description="The breaking changes detected between the two data contracts.",
    responses={
        **AUTHENTICATION_RESPONSES,
        422: {
            "description": "One of the two data contracts is not valid YAML or not a valid data contract.",
            "model": UnprocessableEntityResponse,
            "content": {"application/json": {"example": {"detail": "Invalid YAML: while parsing a block mapping"}}},
        },
    },
)
def breaking_endpoint(
    body: ChangelogRequest,
    perspective: Annotated[
        Perspective,
        Query(
            description="`consumer` flags changes that lead to unexpected data for consumers, `producer` flags changes that can make data contract tests fail.",
        ),
    ] = Perspective.CONSUMER,
) -> BreakingChangesResponse:
    result = DataContract(data_contract_str=body.v1, untrusted_contract=True).breaking(
        DataContract(data_contract_str=body.v2, untrusted_contract=True), perspective=perspective
    )
    return BreakingChangesResponse(
        summary=result.summary, entries=result.entries, perspective=result.perspective, is_breaking=result.is_breaking
    )


@app.post(
    "/export",
    tags=["export"],
    operation_id="exportDataContract",
    summary="Convert a data contract to another format",
    description="""
Convert a data contract into another format, such as SQL DDL, Avro, Protobuf, dbt, or HTML.

The response is the converted document as `text/plain`; its actual syntax depends on the requested
`format`. Some formats have extra parameters, marked with the format they apply to in their
description.
    """,
    response_description="The data contract converted to the requested format.",
    response_class=PlainTextResponse,
    # Spelled out rather than reusing the shared entries, because a route with a
    # non-JSON response_class would have FastAPI document every declared model in
    # that media type — while errors are always returned as JSON.
    responses={
        200: {
            "description": "The data contract converted to the requested format.",
            "content": {
                "text/plain": {
                    "schema": {"type": "string"},
                    "example": "CREATE TABLE orders (\n  order_id UUID PRIMARY KEY,\n  order_total INTEGER NOT NULL\n);",
                }
            },
        },
        401: {
            "description": AUTHENTICATION_RESPONSES[401]["description"],
            "content": {
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/ErrorResponse"},
                    "example": {"detail": "Missing API key. Use Header 'x-api-key' to provide the API key."},
                }
            },
        },
        403: {
            "description": AUTHENTICATION_RESPONSES[403]["description"],
            "content": {
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/ErrorResponse"},
                    "example": {"detail": "The provided API key is not correct."},
                }
            },
        },
        422: {
            "description": "The data contract could not be parsed, or is not a valid data contract.",
            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/UnprocessableEntityResponse"}}},
        },
    },
)
def export(
    body: Annotated[
        str,
        Body(
            title="Data Contract YAML",
            media_type="application/yaml",
            examples=[DATA_CONTRACT_EXAMPLE_PAYLOAD],
        ),
    ],
    format: Annotated[
        ExportFormat,
        Query(
            description="The format to convert the data contract to.",
            examples=["sql"],
        ),
    ],
    server: Annotated[
        str | None,
        Query(
            examples=["production"],
            description="The server name to export. Optional, if there is only one server.",
        ),
    ] = None,
    model: Annotated[
        str | None,
        Query(
            description="Use the key of the model in the data contract yaml file "
            "to refer to a model, e.g., `orders`, or `all` for all "
            "models (default).",
            examples=["all"],
        ),
    ] = "all",
    rdf_base: Annotated[
        Optional[str],
        Query(
            description="[rdf] The base URI used to generate the RDF graph.",
            examples=["https://example.com/"],
        ),
    ] = None,
    sql_server_type: Annotated[
        Optional[str],
        Query(
            description="[sql] The server type to determine the sql dialect. By default, it uses 'auto' to automatically detect the sql dialect via the specified servers in the data contract.",
            examples=["postgres"],
        ),
    ] = None,
):
    return DataContract(data_contract_str=body, server=server, untrusted_contract=True).export(
        export_format=format,
        model=model,
        rdf_base=rdf_base,
        sql_server_type=sql_server_type,
    )
