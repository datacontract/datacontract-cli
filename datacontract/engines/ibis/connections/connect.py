"""Build an ibis backend connection for an ODCS server.

Replaces the per-source soda configuration builders. Each branch maps the
``Server`` fields and the same ``DATACONTRACT_*`` environment variables the soda
connections used onto an ``ibis.<backend>.connect(...)`` call. File sources reuse
the DuckDB view builder (``duckdb_connection.py``) and Kafka reuses the topic
reader (``kafka.py``), which likewise loads its messages into DuckDB; both are
wrapped with the ibis duckdb backend. Only the Spark-session server types
(``dataframe``, ``databricks``) use the ibis pyspark backend.
"""

from __future__ import annotations

import logging
import re
import struct
import sys
import typing

from open_data_contract_standard.model import OpenDataContractStandard, Server

from datacontract.config import DEPRECATED_OPTIONS, Config, unknown_snowflake_env_names
from datacontract.engines.ibis.connections import aws_credentials
from datacontract.engines.ibis.connections.duckdb_connection import get_duckdb_connection, restrict_to_paths
from datacontract.engines.ibis.connections.postgres_read_only import make_read_only, use_standard_strings
from datacontract.model.exceptions import DataContractException
from datacontract.model.run import Check, ResultEnum, Run
from datacontract.model.server import LINT_ONLY_SERVER_TYPES, get_server_type

if typing.TYPE_CHECKING:
    import ibis
    from pyspark.sql import SparkSession

logger = logging.getLogger(__name__)

_FILE_SERVER_TYPES = {"s3", "gcs", "azure", "local"}
_SUPPORTED_FILE_FORMATS = {"json", "parquet", "csv", "delta", "xml", "xlsx"}


def _import_ibis():
    try:
        import ibis

        return ibis
    except ImportError as e:  # pragma: no cover - import guard
        raise ImportError(
            "ibis-framework is required to run datacontract tests. "
            "Install with: pip install 'datacontract-cli[<server-type>]'"
        ) from e


def connect_ibis(
    run: Run,
    data_contract: OpenDataContractStandard,
    server: Server,
    spark: "SparkSession" = None,
    duckdb_connection=None,
    schema_name: str = "all",
    config: Config | None = None,
    untrusted_contract: bool = False,
) -> "ibis.BaseBackend | None":
    """Return a connected ibis backend, or ``None`` if the server is unsupported.

    On an unsupported server type/format an error ``Check`` is appended to ``run``.
    """
    ibis = _import_ibis()
    config = Config.resolve(config)
    server_type = get_server_type(server)

    if server_type in _FILE_SERVER_TYPES:
        # on S3 and local servers, the metadata of the files is a table of its own
        supported = _SUPPORTED_FILE_FORMATS | ({"metadata"} if server_type in ("s3", "local") else set())
        if server.format not in supported:
            _unsupported(run, f"Format {server.format} not yet supported by datacontract CLI")
            return None
        run.log_info(f"Connecting to {server_type} {server.format} via duckdb")
        con = get_duckdb_connection(
            data_contract,
            server,
            run,
            duckdb_connection,
            schema_name=schema_name,
            config=config,
            untrusted_contract=untrusted_contract,
        )
        return ibis.duckdb.from_connection(con)

    if server_type == "duckdb":
        con = _connect_duckdb_database(ibis, server, run, config)
        if untrusted_contract and con is not None:
            restrict_to_paths(con.con, [])
        return con

    if server_type == "iceberg":
        from datacontract.engines.ibis.connections.iceberg import read_iceberg_tables

        run.log_info(f"Connecting to iceberg catalog {server.catalogUrl} via duckdb")
        con = read_iceberg_tables(data_contract, server, run, duckdb_connection, schema_name=schema_name, config=config)
        if untrusted_contract and duckdb_connection is None:
            restrict_to_paths(con, [])
        return ibis.duckdb.from_connection(con)

    if server_type == "kafka":
        from datacontract.engines.ibis.connections.kafka import read_kafka_topic

        run.log_info(f"Connecting to kafka {server.format} via duckdb")
        con = read_kafka_topic(data_contract, server, run, config, duckdb_connection)
        if untrusted_contract and duckdb_connection is None:
            restrict_to_paths(con, [])
        return ibis.duckdb.from_connection(con)

    if server_type == "dataframe":
        if spark is None:
            _unsupported(
                run,
                "Server type dataframe only works with the Python library and requires a Spark session, "
                "please provide one with the DataContract class",
            )
            return None
        return ibis.pyspark.connect(session=spark)

    if server_type == "databricks":
        if spark is not None:
            run.log_info("Connecting to databricks via spark")
            database_name = ".".join(filter(None, [server.catalog, server.schema_]))
            if database_name:
                spark.sql(f"USE {database_name}")
            return ibis.pyspark.connect(session=spark)
        return _connect_databricks(ibis, server, run, config)

    if server_type == "postgres":
        con = ibis.postgres.connect(
            host=config.get_postgres_host() or server.host,
            port=config.get_postgres_port() or (int(server.port) if server.port else 5432),
            user=config.get_postgres_username(required=True),
            password=config.get_postgres_password(required=True),
            database=config.get_postgres_database() or server.database,
            schema=config.get_postgres_schema() or server.schema_,
            # libpq waits forever for a server that accepts the connection but never answers
            connect_timeout=config.get_connect_timeout(),
        )
        make_read_only(con)
        use_standard_strings(con)
        return con

    if server_type == "redshift":
        from datacontract.engines.ibis.connections.redshift_credentials import resolve_redshift_login
        from datacontract.engines.ibis.connections.redshift_patch import CLIENT_ENCODING

        host = config.get_redshift_host() or server.host
        database = config.get_redshift_database() or server.database
        login = resolve_redshift_login(host, database, config)
        kwargs = dict(
            host=host,
            port=config.get_redshift_port() or (int(server.port) if server.port else 5439),
            user=login.user,
            database=database,
            schema=config.get_redshift_schema() or server.schema_,
            client_encoding=CLIENT_ENCODING,
            connect_timeout=config.get_connect_timeout(),
        )
        if login.password:
            kwargs["password"] = login.password
        if login.sslmode:
            kwargs["sslmode"] = login.sslmode
        # Redshift speaks the postgres wire protocol; ibis has no dedicated backend.
        con = ibis.postgres.connect(**kwargs)
        make_read_only(con)
        # ibis's postgres schema introspection joins pg_catalog.pg_enum, which
        # Redshift does not expose; patch it out so model lookups don't fail.
        from datacontract.engines.ibis.connections.redshift_patch import apply_redshift_compatibility_patch

        apply_redshift_compatibility_patch(con)
        return con

    if server_type == "mysql":
        return _connect_mysql_via_duckdb(ibis, server, run, config, untrusted_contract)

    if server_type == "snowflake":
        return ibis.snowflake.connect(**_snowflake_connection_kwargs(server, run, config, untrusted_contract))

    if server_type == "bigquery":
        return _connect_bigquery(ibis, server, config)

    # `mssql` is what ODBC, ibis and dbt call SQL Server; ODCS spells it `sqlserver`.
    if server_type in ("sqlserver", "mssql"):
        return _connect_sqlserver(ibis, server, config, untrusted_contract)

    if server_type == "oracle":
        from datacontract.engines.ibis.connections.oracle_patch import apply_oracle_compatibility_patch

        service_name = config.get_oracle_service_name() or server.serviceName or server.database
        oracle_client_dir = config.get_oracle_client_dir()
        if oracle_client_dir:
            import oracledb

            oracledb.init_oracle_client(lib_dir=oracle_client_dir)
        con = ibis.oracle.connect(
            host=config.get_oracle_host() or server.host,
            port=config.get_oracle_port() or (int(server.port) if server.port else 1521),
            user=config.get_oracle_username(required=True),
            password=config.get_oracle_password(required=True),
            service_name=service_name,
        )
        apply_oracle_compatibility_patch(con)
        return con

    if server_type == "trino":
        return _connect_trino(ibis, server, config)

    if server_type == "athena":
        return _connect_athena(ibis, data_contract, server, run, config)

    if server_type == "impala":
        return _connect_impala(ibis, server, config)

    if server_type == "exasol":
        return _connect_exasol(ibis, server, config)

    if server_type == "clickhouse":
        return _connect_clickhouse(ibis, server, run, config)

    if server_type == "hive":
        return _connect_hive(ibis, server, config)

    if server_type == "dremio":
        return _connect_dremio(server, run, config)

    if server_type in LINT_ONLY_SERVER_TYPES:
        _unsupported(
            run,
            f"Server type '{server_type}' is valid in ODCS, but datacontract test cannot connect to it yet, so nothing was tested. "
            "Use datacontract lint to validate the contract.",
        )
    else:
        _unsupported(run, f"Server type {server_type} not yet supported by datacontract CLI")
    return None


def _connect_databricks(ibis, server: Server, run: Run, config: Config):
    """Connect to Databricks SQL directly, selecting the auth method from env vars.

    Auth is resolved in priority order, so an existing token-based setup keeps
    working unchanged:

    1. personal access token (``DATACONTRACT_DATABRICKS_TOKEN``) — the default
    2. OAuth machine-to-machine / service principal, from
       ``DATACONTRACT_DATABRICKS_CLIENT_ID`` + ``DATACONTRACT_DATABRICKS_CLIENT_SECRET``
       (the usual choice for CI/CD)
    3. a local Databricks config profile (``DATACONTRACT_DATABRICKS_PROFILE``),
       delegating to the Databricks SDK's unified auth (also covers Azure CLI/MSI)
    4. an explicit connector ``auth_type`` (``DATACONTRACT_DATABRICKS_AUTH_TYPE``),
       e.g. ``databricks-oauth`` for the interactive user-to-machine browser flow

    The OAuth credential providers build their SDK ``Config`` lazily, so token
    exchange happens when the connection is opened rather than while reading env.
    Methods 2 and 3 request the scopes in ``DATACONTRACT_DATABRICKS_SCOPES``.
    """
    # the config option wins over the contract, like the other server-detail overrides
    host = (
        config.get_databricks_server_hostname() or server.host or config.get_databricks_server_hostname(required=True)
    )
    kwargs = dict(
        server_hostname=host,
        http_path=config.get_databricks_http_path(),
        catalog=config.get_databricks_catalog() or server.catalog,
        schema=config.get_databricks_schema() or server.schema_,
    )

    token = config.get_databricks_token()
    client_id = config.get_databricks_client_id()
    client_secret = config.get_databricks_client_secret()
    profile = config.get_databricks_profile()
    auth_type = config.get_databricks_auth_type()
    # None leaves the scopes to the SDK: the profile's own, else all-apis. Databricks
    # documents that secrets created without scopes keep all-apis, not that they can
    # also mint the narrower sql, so all-apis stays the default for client secrets.
    scopes = config.get_databricks_scopes()

    if token:
        run.log_info("Connecting to databricks with a personal access token")
        return _databricks_connect(ibis, access_token=token, **kwargs)

    if client_id and client_secret:
        run.log_info("Connecting to databricks with an OAuth service principal (M2M)")
        sdk_host = host if host.startswith("http") else f"https://{host}"
        kwargs["credentials_provider"] = _databricks_credentials_provider(
            service_principal=True, host=sdk_host, client_id=client_id, client_secret=client_secret, scopes=scopes
        )
        return _databricks_connect(ibis, **kwargs)

    if profile:
        run.log_info(f"Connecting to databricks with config profile '{profile}'")
        kwargs["credentials_provider"] = _databricks_credentials_provider(profile=profile, scopes=scopes)
        return _databricks_connect(ibis, **kwargs)

    if auth_type:
        run.log_info(f"Connecting to databricks with auth_type '{auth_type}'")
        return _databricks_connect(ibis, auth_type=auth_type, **kwargs)

    # Nothing configured: fail with the same clear message as before.
    token = config.get_databricks_token(required=True)
    return _databricks_connect(ibis, access_token=token, **kwargs)


def _databricks_connect(ibis, **kwargs):
    """Connect to Databricks without creating ibis's memtable staging volume.

    ibis's Databricks backend creates a staging volume for memtables in the
    target schema at connect time (``CREATE VOLUME IF NOT EXISTS``), named
    after the client host and pid and never cleaned up. Contract tests only
    ever read, so the volume is never used: skipping its setup lets read-only
    principals without CREATE VOLUME permission run tests and keeps repeated
    runs from littering the schema with per-run volumes.

    Workaround until https://github.com/dataqcompany/ibis/pull/2 (drops the
    CREATE VOLUME requirement for read-only connections) is merged and
    released; then the ``_post_connect`` patch can go.
    """
    from ibis.backends.databricks import Backend

    from datacontract.engines.ibis.connections.databricks_patch import apply_databricks_compatibility_patch

    # Databricks-only column types (GEOGRAPHY(4326), …) otherwise fail the whole
    # model when ibis reflects the table.
    apply_databricks_compatibility_patch()

    original_post_connect = Backend._post_connect
    Backend._post_connect = lambda self, *, memtable_volume=None: None
    try:
        return ibis.databricks.connect(**kwargs)
    finally:
        Backend._post_connect = original_post_connect


def _databricks_credentials_provider(service_principal: bool = False, **config_kwargs):
    """Return a ``credentials_provider`` callable for the Databricks SQL connector.

    The connector expects a zero-arg callable returning a header factory. We
    build the SDK ``Config`` lazily inside that callable so authentication (and
    any OAuth token exchange) happens at connect time, with credential resolution
    delegated to the Databricks SDK's unified auth.

    ``service_principal`` hands over the SDK's OAuth service-principal provider
    rather than the generic ``Config.authenticate`` header factory. Since
    databricks-sql-connector 4.3.0 every provider is wrapped in a token-federation
    layer, and a token that unified auth resolved through some other issuer (Azure
    AD, say) sends it into a token exchange that fails, so ``OpenSession`` is
    rejected with HTTP 400 (#1389). We already know these credentials name a
    service principal, so we ask for that provider by name; falling back to
    ``authenticate`` when the host publishes no OIDC endpoints and there is
    therefore no such provider to hand over.
    """

    def credentials_provider():
        from databricks.sdk.core import Config, oauth_service_principal

        config = Config(**config_kwargs)
        if service_principal:
            return oauth_service_principal(config) or config.authenticate
        return config.authenticate

    return credentials_provider


def _connect_bigquery(ibis, server: Server, config: Config):
    credentials = _bigquery_credentials(config)
    billing_project = config.get_bigquery_billing_project()
    project = config.get_bigquery_project() or server.project
    dataset = config.get_bigquery_dataset() or server.dataset
    if billing_project and not project:
        raise DataContractException(
            type="bigquery-connection",
            name="missing_project",
            reason=(
                "Project is required for BigQuery connection when a billing project is set. "
                "Set the server's `project` or DATACONTRACT_BIGQUERY_PROJECT."
            ),
            engine="datacontract-cli",
        )
    if not dataset:
        raise DataContractException(
            type="bigquery-connection",
            name="missing_dataset",
            reason=(
                "Dataset is required for BigQuery connection. "
                "Set the server's `dataset` or DATACONTRACT_BIGQUERY_DATASET."
            ),
            engine="datacontract-cli",
        )

    # ibis reads the billing project from ``project_id`` and the data project from a
    # ``<project>.<dataset>`` qualified ``dataset_id``. Passing a pre-built client
    # instead would make ibis take its project as both.
    kwargs = dict(
        project_id=billing_project or project,
        dataset_id=f"{project}.{dataset}" if project else dataset,
    )
    if credentials:
        kwargs["credentials"] = credentials
    location = config.get_bigquery_location() or _get_custom_property(server, "location")
    if location:
        kwargs["location"] = location
    con = ibis.bigquery.connect(**kwargs)
    # BigQuery requires a dataset on every table name, but the SQL of quality rules may name the table bare.
    con.client.default_query_job_config.default_dataset = f"{con.data_project}.{con.dataset}"

    from datacontract.engines.ibis.connections.bigquery_patch import apply_bigquery_compatibility_patch

    apply_bigquery_compatibility_patch(config.get_bigquery_interval_precision())

    kms_key_name = config.get_bigquery_kms_key_name() or _get_custom_property(server, "kmsKeyName")
    if kms_key_name:
        from google.cloud import bigquery

        # Projects that enforce CMEK reject query jobs without a key. A dataset's default key does not
        # cover the anonymous tables holding query results, so set it on the config every query uses.
        con.client.default_query_job_config.destination_encryption_configuration = bigquery.EncryptionConfiguration(
            kms_key_name=kms_key_name
        )
    return con


_BIGQUERY_SCOPES = ["https://www.googleapis.com/auth/bigquery"]


def _bigquery_credentials(config: Config):
    """Resolve the BigQuery credentials, or ``None`` to let ibis use ADC/WIF.

    ``DATACONTRACT_BIGQUERY_ACCOUNT_INFO_JSON_PATH`` selects a service account key
    file. ``DATACONTRACT_BIGQUERY_IMPERSONATION_ACCOUNT`` then impersonates that
    service account, using the key file (or the ambient default credentials) as the
    source principal — the caller needs ``roles/iam.serviceAccountTokenCreator`` on
    the target.
    """
    credentials_path = config.get_bigquery_account_info_json_path()
    credentials = None
    if credentials_path:
        from google.oauth2 import service_account

        credentials = service_account.Credentials.from_service_account_file(credentials_path)

    impersonation_account = config.get_bigquery_impersonation_account()
    if impersonation_account:
        import google.auth
        from google.auth import impersonated_credentials

        source_credentials = credentials
        if source_credentials is None:
            source_credentials, _ = google.auth.default(scopes=_BIGQUERY_SCOPES)
        credentials = impersonated_credentials.Credentials(
            source_credentials=source_credentials,
            target_principal=impersonation_account,
            target_scopes=_BIGQUERY_SCOPES,
        )

    return credentials


def _connect_impala(ibis, server: Server, config: Config):
    """Connect to Impala, making the transport and auth options configurable.

    ``auth_mechanism`` is a native ``ibis.impala.connect`` argument; ``use_http_transport``
    and ``http_path`` are forwarded verbatim by ibis to ``impyla.connect``. None of the
    three used to be passed at all, so a Cloudera Virtual Warehouse (LDAP over HTTPS on
    443) fell back to impyla's binary NOSASL defaults and failed the thrift handshake with
    ``TSocket read 0 bytes``.

    Each option defaults to impyla's own default, so an unconfigured connection behaves
    exactly as it did before. The one exception is ``use_ssl``, which has defaulted to
    true since Impala support landed and stays that way.
    """
    return ibis.impala.connect(
        host=config.get_impala_host() or server.host,
        port=config.get_impala_port() or (int(server.port) if server.port else 21050),
        user=config.get_impala_username(),
        password=config.get_impala_password(),
        database=config.get_impala_database() or getattr(server, "database", None),
        use_ssl=config.get_impala_use_ssl(default=True),
        auth_mechanism=(config.get_impala_auth_mechanism() or "NOSASL"),
        use_http_transport=config.get_impala_use_http_transport(default=False),
        http_path=(config.get_impala_http_path() or ""),
    )


def _snowflake_private_key(value: str | None):
    """Normalize DATACONTRACT_SNOWFLAKE_PRIVATE_KEY to DER bytes.

    The connector accepts the private key as DER bytes on every supported
    version; the base64-DER string form only works from connector 3.13 on, and
    PEM text never does. Accept both PEM (converted) and base64-DER (decoded),
    so the option works regardless of the pinned connector version.
    """
    if not value:
        return None
    if "-----BEGIN" in value:
        try:
            from cryptography.hazmat.primitives import serialization

            key = serialization.load_pem_private_key(value.encode(), password=None)
            return key.private_bytes(
                encoding=serialization.Encoding.DER,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            )
        except Exception as e:
            raise DataContractException(
                type="snowflake-connection",
                name="invalid_private_key",
                reason=f"DATACONTRACT_SNOWFLAKE_PRIVATE_KEY could not be read as an unencrypted PEM private key: {e}. "
                f"For encrypted keys, use DATACONTRACT_SNOWFLAKE_PRIVATE_KEY_FILE with "
                f"DATACONTRACT_SNOWFLAKE_PRIVATE_KEY_FILE_PWD.",
                engine="datacontract-cli",
            )
    import base64

    try:
        return base64.b64decode(value, validate=True)
    except Exception:
        raise DataContractException(
            type="snowflake-connection",
            name="invalid_private_key",
            reason="DATACONTRACT_SNOWFLAKE_PRIVATE_KEY must be a PEM private key or base64-encoded DER.",
            engine="datacontract-cli",
        )


_SNOWFLAKE_HOST = re.compile(r"([a-z0-9_-]+\.)+snowflakecomputing\.(com|cn)", re.IGNORECASE | re.ASCII)


def _snowflake_connection_kwargs(server: Server, run: Run, config: Config, untrusted_contract: bool) -> dict:
    """Build the ``ibis.snowflake.connect`` kwargs, one line per supported option.

    Every option is enumerated; the old behavior of forwarding any
    DATACONTRACT_SNOWFLAKE_* variable verbatim is gone (unknown names are warned
    about instead — see unknown_snowflake_env_names). ``account``, ``database``
    and ``schema`` come from the ODCS server object unless the matching config
    option overrides them; the driver's ``user`` parameter keeps its
    DATACONTRACT_SNOWFLAKE_USERNAME spelling.
    """
    for name in unknown_snowflake_env_names():
        run.log_warn(
            f"{name} is not a supported Snowflake option and is ignored. Arbitrary "
            f"DATACONTRACT_SNOWFLAKE_* variables are no longer forwarded to the connector."
        )

    account = config.get_snowflake_account() or server.account
    host = config.get_snowflake_host()
    host_of_operator = (
        host and config.option_source("snowflake_host") == "env" and config.option_source("snowflake_port") != "request"
    )
    if (
        untrusted_contract
        and not host_of_operator
        # Without a host, the connector puts the account in front of the domain, whatever characters it has
        and not _SNOWFLAKE_HOST.fullmatch(host or f"{account}.snowflakecomputing.com")
    ):
        # The connector reads and writes the local files that the server's answer to any statement names.
        raise DataContractException(
            type="snowflake-connection",
            name="host_not_allowed",
            reason="A contract or header may only name a Snowflake host under snowflakecomputing.com or "
            "snowflakecomputing.cn, and may not change the port of any other host. The API server can set any in "
            "DATACONTRACT_SNOWFLAKE_HOST and DATACONTRACT_SNOWFLAKE_PORT.",
            engine="datacontract-cli",
        )

    kwargs = {}

    def put(param, value):
        if value:
            kwargs[param] = value

    put("user", config.get_snowflake_username())
    put("password", config.get_snowflake_password())
    put("authenticator", config.get_snowflake_authenticator())
    put("workload_identity_provider", config.get_snowflake_workload_identity_provider())
    put("role", config.get_snowflake_role())
    put("token", config.get_snowflake_token())
    token_file_path = config.get_snowflake_token_file_path()
    if token_file_path:
        # Connectors before 5.0 send the file verbatim, and a trailing newline breaks the JWT.
        with open(token_file_path) as f:
            put("token", f.read().strip())
    put("passcode", config.get_snowflake_passcode())
    put("private_key", _snowflake_private_key(config.get_snowflake_private_key()))
    put("private_key_file", config.get_snowflake_private_key_file())
    put("private_key_file_pwd", config.get_snowflake_private_key_file_pwd())
    put("warehouse", config.get_snowflake_warehouse())
    put("host", host)
    put("login_timeout", config.get_snowflake_login_timeout())
    put("network_timeout", config.get_snowflake_network_timeout())
    put("socket_timeout", config.get_snowflake_socket_timeout())
    put("port", config.get_snowflake_port())

    # Names this CLI documented for key-pair auth and timeouts that snowflake-connector-python
    # has never accepted. The driver ignores unknown parameters instead of raising, so setting
    # one of these used to do nothing at all and surfaced as an unrelated authentication error.
    # They are kept as synonyms for the real parameters, with a deprecation warning; an
    # explicitly set replacement wins over the deprecated synonym. The mapping lives in
    # DEPRECATED_OPTIONS, shared with the accessor warnings and the generated docs.
    for deprecated_field, replacement_field in DEPRECATED_OPTIONS.items():
        if not deprecated_field.startswith("snowflake_"):
            continue
        value = getattr(config, f"get_{deprecated_field}")()
        if not value:
            continue
        deprecated = deprecated_field.removeprefix("snowflake_").upper()
        replacement = replacement_field.removeprefix("snowflake_")
        run.log_warn(
            f"DATACONTRACT_SNOWFLAKE_{deprecated} is deprecated and will be removed in a future release, "
            f"use DATACONTRACT_SNOWFLAKE_{replacement.upper()} instead"
        )
        kwargs.setdefault(replacement, value)

    # ibis tries to CREATE DATABASE for helper UDFs on connect (create_object_udfs=True).
    # datacontract only reads, and the read-only roles used for testing lack CREATE DATABASE,
    # so this otherwise emits a noisy "Insufficient privileges" warning. Default it off, but
    # let users opt back in via DATACONTRACT_SNOWFLAKE_CREATE_OBJECT_UDFS=true.
    return dict(
        create_object_udfs=config.get_snowflake_create_object_udfs(default=False),
        account=account,
        database=config.get_snowflake_database() or server.database,
        schema=config.get_snowflake_schema() or server.schema_,
        **kwargs,
    )


def _connect_duckdb_database(ibis, server: Server, run: Run, config: Config):
    """Connect to a DuckDB database file.

    Distinct from the file server types (`local`, `s3`, …), which read data files
    *through* DuckDB into views: here the DuckDB database itself is the data
    source, and the contract's schema objects are the tables inside it. ODCS
    carries the path to the database file in the server's `database` field.
    """
    path = config.get_duckdb_database() or server.database
    if not path:
        _unsupported(run, "For server type 'duckdb', a 'database' (the path to the database file) must be defined.")
        return None
    read_only = path != ":memory:"
    run.log_info(f"Connecting to the duckdb database at {path}")
    try:
        # Opened read-only: a test reads the data, and a second process may hold
        # the same database open at the same time.
        con = ibis.duckdb.connect(path, read_only=read_only)
    except Exception as e:
        raise DataContractException(
            type="connection",
            name="Connect to duckdb",
            result=ResultEnum.error,
            reason=f"Could not open the duckdb database at {path}: {e}",
            engine="datacontract-cli",
            original_exception=e,
        )

    schema = config.get_duckdb_schema() or server.schema_
    if schema:
        # `connect()` takes no schema, so the session's search path is set here:
        # otherwise an unqualified table name in a quality rule's SQL resolves
        # against `main` and is not found.
        escaped = schema.replace('"', '""')
        con.raw_sql(f'USE "{escaped}"')
    return con


def _connect_mysql_via_duckdb(ibis, server: Server, run: Run, config: Config, untrusted_contract: bool):
    """Connect to MySQL through DuckDB's ``mysql`` extension.

    ibis's native MySQL backend requires ``mysqlclient`` (a C extension with no
    macOS/Linux wheels, needing system MySQL client libraries to build). Routing
    through DuckDB keeps the install pure-pip: DuckDB ATTACHes the MySQL database
    read-only and makes it the default, so the rest of the engine works unchanged.
    The checks run against the MySQL tables directly.
    """
    import duckdb

    from datacontract.engines.ibis.connections.duckdb_connection import (
        _attach_mysql,
        _load_extension,
    )

    user = config.get_mysql_username(required=True)
    password = config.get_mysql_password(required=True)
    host = config.get_mysql_host() or server.host or "localhost"
    port = config.get_mysql_port() or (int(server.port) if server.port else 3306)
    database = config.get_mysql_database() or server.database

    con = duckdb.connect()
    _load_extension(con, "mysql", "mysql")

    run.log_info(f"Attaching MySQL {host}:{port} via the duckdb mysql extension")
    _attach_mysql(con, host, port, user, password, database, config.get_connect_timeout())
    _use_attached_database(con, "mysqldb", database)

    if untrusted_contract:
        restrict_to_paths(con, [])

    return ibis.duckdb.from_connection(con)


def _use_attached_database(con, catalog: str, database: str | None):
    """Make the attached MySQL database the default for unqualified table names.

    A check then names the MySQL table directly, so DuckDB can push its columns,
    filters and aggregates down to MySQL. There is no view in between: the 1.5
    mysql extension fails on an aggregate pushed down through one.
    """
    if not database:
        # the mysql extension has no default schema to switch to without one
        return
    # comes from the contract
    safe_database = database.replace('"', '""')
    con.execute(f'USE {catalog}."{safe_database}"')


# pyodbc pre-connect attribute for an Entra ID access token (SQL_COPT_SS_ACCESS_TOKEN).
SQL_COPT_SS_ACCESS_TOKEN = 1256

_MICROSOFT_ODBC_DRIVER = re.compile(r"ODBC Driver \d+ for SQL Server")


def _connect_sqlserver(ibis, server: Server, config: Config, untrusted_contract: bool = False):
    # Not ibis.mssql.connect: it sends UID/PWD even as None (refused next to an
    # access token) and brace-escapes only the password, not host/database/driver.
    import pyodbc

    kwargs = _sqlserver_connection_kwargs(server, config, untrusted_contract)
    host, port = kwargs.pop("host"), kwargs.pop("port")
    kwargs["server"] = f"{host},{port}"
    for key in ("server", "database", "driver", "user", "password"):
        if kwargs[key] is None:
            del kwargs[key]  # pyodbc would send a literal DATABASE=None
        else:
            kwargs[key] = "{" + kwargs[key].replace("}", "}}") + "}"
    # the login timeout, so an unreachable server fails instead of blocking the run
    con = pyodbc.connect(timeout=config.get_connect_timeout(), **kwargs)
    return ibis.mssql.from_connection(con)


def sqlserver_authentication(config: Config) -> str:
    """The login mode, in lower case.

    TRUSTED_CONNECTION predates the AUTHENTICATION variable, so it only fills in when no
    mode was chosen. Letting it override instead would mean a leftover flag silently
    downgrades a configured Entra ID login to Windows auth, with no error to explain it.
    """
    authentication = config.get_sqlserver_authentication()
    if authentication is None:
        return "windows" if config.get_sqlserver_trusted_connection(default=False) else "sql"
    return authentication.strip().lower()


def _sqlserver_connection_kwargs(server: Server, config: Config, untrusted_contract: bool = False) -> dict:
    """Build the ``pyodbc.connect`` kwargs, selecting the auth mode from env vars.

    ``DATACONTRACT_SQLSERVER_AUTHENTICATION`` picks the mode (default ``sql``):

    - ``sql`` — SQL Server auth with ``USERNAME`` / ``PASSWORD``
    - ``windows`` — Windows integrated auth (Kerberos/NTLM), no credentials
    - ``ActiveDirectoryPassword`` — Entra ID with ``USERNAME`` / ``PASSWORD``
    - ``ActiveDirectoryServicePrincipal`` — Entra ID with ``CLIENT_ID`` / ``CLIENT_SECRET``
    - ``ActiveDirectoryInteractive`` — Entra ID browser login (``USERNAME`` as a hint), Windows only
    - ``cli`` — reuse an ``az login`` session (token passed as a pre-connect attribute)
    - ``token`` — an Entra ID access token read from ``TOKEN_FILE_PATH`` (passed like ``cli``)

    The legacy ``DATACONTRACT_SQLSERVER_TRUSTED_CONNECTION=true`` is equivalent to
    ``windows``, and applies only when ``DATACONTRACT_SQLSERVER_AUTHENTICATION`` is
    unset — an explicitly chosen mode always wins. Extra keys (``Authentication``,
    ``Trusted_Connection``, ``Encrypt``, ``TrustServerCertificate``) become
    connection-string attributes, so they use the ODBC spellings. ``cli`` and ``token`` set
    ``attrs_before``, a pre-connect attribute rather than a connection-string keyword.
    """
    contract_driver = _get_custom_property(server, "driver")
    driver = contract_driver or config.get_sqlserver_driver()
    if (
        untrusted_contract
        and (contract_driver or config.option_source("sqlserver_driver") == "request")
        and not _MICROSOFT_ODBC_DRIVER.fullmatch(driver)
    ):
        # The ODBC driver manager loads whatever library this names, which may also be a path.
        raise DataContractException(
            type="sqlserver-connection",
            name="driver_not_allowed",
            reason=f"The ODBC driver '{driver}' is not used: a contract or header may only name a Microsoft "
            "'ODBC Driver <version> for SQL Server'. The API server can set any in DATACONTRACT_SQLSERVER_DRIVER.",
            engine="datacontract-cli",
        )

    authentication = sqlserver_authentication(config)
    if config.get_sqlserver_trusted_connection(default=False):
        logger.warning(
            "DATACONTRACT_SQLSERVER_TRUSTED_CONNECTION is deprecated and will be removed in a "
            "future release, use DATACONTRACT_SQLSERVER_AUTHENTICATION=windows instead."
        )
        if authentication != "windows":
            logger.warning(
                "DATACONTRACT_SQLSERVER_TRUSTED_CONNECTION is ignored because "
                "DATACONTRACT_SQLSERVER_AUTHENTICATION=%s is set.",
                authentication,
            )

    kwargs = dict(
        host=config.get_sqlserver_host() or server.host,
        port=config.get_sqlserver_port() or (int(server.port) if server.port else 1433),
        database=config.get_sqlserver_database() or server.database,
        driver=driver,
        user=None,
        password=None,
    )

    # ODBC Driver 18 encrypts and verifies the server certificate by default.
    kwargs["Encrypt"] = "yes" if config.get_sqlserver_encrypted_connection(default=True) else "no"
    if config.get_sqlserver_trust_server_certificate(default=False):
        kwargs["TrustServerCertificate"] = "yes"

    if authentication == "windows":
        kwargs["Trusted_Connection"] = "yes"
    elif authentication == "cli":
        # The ODBC driver has no Azure-CLI mode: pass an `az login` token as a
        # pre-connect attribute (must not be combined with UID/PWD/Trusted_Connection).
        kwargs["attrs_before"] = {SQL_COPT_SS_ACCESS_TOKEN: _sqlserver_access_token(_azure_cli_access_token())}
    elif authentication == "token":
        # Read on every connection, so a token the caller rotates in the file keeps working.
        token_file_path = config.get_sqlserver_token_file_path(required=True)
        try:
            with open(token_file_path) as f:
                token = f.read().strip()
            problem = None if token else "is empty"
        except OSError as e:
            problem = f"could not be read: {e.strerror}"
        if problem:
            raise DataContractException(
                type="sqlserver-connection",
                name="invalid_token_file",
                reason=f"DATACONTRACT_SQLSERVER_TOKEN_FILE_PATH points to {token_file_path}, which {problem}",
                engine="datacontract-cli",
            )
        kwargs["attrs_before"] = {SQL_COPT_SS_ACCESS_TOKEN: _sqlserver_access_token(token)}
    elif authentication == "activedirectoryserviceprincipal":
        kwargs["Authentication"] = "ActiveDirectoryServicePrincipal"
        kwargs["user"] = config.get_sqlserver_client_id(required=True)
        kwargs["password"] = config.get_sqlserver_client_secret(required=True)
    elif authentication == "activedirectorypassword":
        kwargs["Authentication"] = "ActiveDirectoryPassword"
        kwargs["user"] = config.get_sqlserver_username(required=True)
        kwargs["password"] = config.get_sqlserver_password(required=True)
    elif authentication == "activedirectoryinteractive":
        if sys.platform != "win32":
            raise DataContractException(
                type="sqlserver-connection",
                name="unsupported_authentication",
                reason=(
                    "DATACONTRACT_SQLSERVER_AUTHENTICATION=ActiveDirectoryInteractive is only supported by the "
                    "Microsoft ODBC driver on Windows. On macOS/Linux use cli (az login) or "
                    "ActiveDirectoryServicePrincipal."
                ),
                engine="datacontract-cli",
            )
        kwargs["Authentication"] = "ActiveDirectoryInteractive"
        kwargs["Trusted_Connection"] = "no"
        username = config.get_sqlserver_username()
        if username:
            kwargs["user"] = username  # login hint; no password for the browser flow
    else:
        kwargs["user"] = config.get_sqlserver_username(required=True)
        kwargs["password"] = config.get_sqlserver_password(required=True)

    return kwargs


def _azure_cli_access_token() -> str:
    try:
        from azure.core.exceptions import ClientAuthenticationError
        from azure.identity import AzureCliCredential
    except ImportError as exc:
        raise DataContractException(
            type="sqlserver-connection",
            name="azure_identity_extra_missing",
            reason="Install the extra datacontract-cli[sqlserver,azure] to use DATACONTRACT_SQLSERVER_AUTHENTICATION=cli",
            engine="datacontract-cli",
            original_exception=exc,
        )
    try:
        return AzureCliCredential().get_token("https://database.windows.net/.default").token
    except ClientAuthenticationError as exc:
        raise DataContractException(
            type="sqlserver-connection",
            name="azure_cli_login_required",
            reason=f"DATACONTRACT_SQLSERVER_AUTHENTICATION=cli needs an az login session: {exc.message}",
            engine="datacontract-cli",
            original_exception=exc,
        )


def _sqlserver_access_token(token: str) -> bytes:
    # The driver expects UTF-16LE bytes prefixed with their 4-byte little-endian length.
    raw = token.encode("utf-16-le")
    return struct.pack("<i", len(raw)) + raw


def _connect_athena(ibis, data_contract: OpenDataContractStandard, server: Server, run: Run, config: Config):
    from datacontract.engines.ibis.connections.athena_patch import apply_athena_compatibility_patch

    # regionName is a contract value, so the variable still wins over it
    credentials = aws_credentials.client_kwargs(aws_credentials.configured_region(server.regionName, config), config)
    schema = config.get_athena_schema() or server.schema_
    staging_dir = config.get_athena_staging_dir() or getattr(server, "stagingDir", None)
    catalog = config.get_athena_catalog() or server.catalog
    workgroup = config.get_athena_workgroup() or getattr(server, "workgroup", None)
    if not schema:
        raise DataContractException(
            type="athena-connection",
            name="missing_schema",
            reason="Schema is required for Athena connection.",
            engine="datacontract-cli",
        )
    # A workgroup can enforce the query result location, so the staging
    # directory is only required when no workgroup is named (ODCS v3.2.0).
    if not staging_dir and not workgroup:
        raise DataContractException(
            type="athena-connection",
            name="missing_s3_staging_dir",
            reason="S3 staging directory is required for Athena connection unless a workgroup is set.",
            engine="datacontract-cli",
        )
    kwargs = dict(
        aws_access_key_id=credentials["aws_access_key_id"],
        aws_secret_access_key=credentials["aws_secret_access_key"],
        aws_session_token=credentials["aws_session_token"],
        region_name=credentials["region_name"],
        schema_name=schema,
    )
    if staging_dir:
        kwargs["s3_staging_dir"] = staging_dir
    if workgroup:
        kwargs["work_group"] = workgroup
    # Optional data source / catalog; pyathena defaults it to `awsdatacatalog`.
    if catalog:
        kwargs["catalog_name"] = catalog
    con = ibis.athena.connect(**kwargs)
    apply_athena_compatibility_patch(con)
    ref = config.get_athena_ref()
    if ref:
        from datacontract.engines.checks.create_checks import to_schema_name
        from datacontract.engines.ibis.connections.athena_ref import pin_tables_to_ref

        tables = [to_schema_name(schema, "athena") for schema in (data_contract.schema_ if data_contract else []) or []]
        pin_tables_to_ref(con, ref, tables, schema, catalog or "awsdatacatalog", run)
    return con


def _connect_trino(ibis, server: Server, config: Config):
    authentication = (config.get_trino_authentication() or "basic").strip().lower()

    kwargs = dict(
        host=config.get_trino_host() or server.host,
        port=config.get_trino_port() or (int(server.port) if server.port else 8080),
        user=None,
        database=config.get_trino_catalog() or server.catalog,
        schema=config.get_trino_schema() or server.schema_,
    )
    http_headers = config.get_trino_http_headers()
    if http_headers is not None:
        kwargs["http_headers"] = http_headers

    if authentication == "basic":
        user = config.get_trino_username(required=True)
        kwargs["user"] = user

        password = config.get_trino_password()
        if password:
            import trino as trino_pkg

            kwargs["auth"] = trino_pkg.auth.BasicAuthentication(user, password)
            kwargs["http_scheme"] = "https"
        return ibis.trino.connect(**kwargs)
    elif authentication == "jwt":
        import trino as trino_pkg

        kwargs["auth"] = trino_pkg.auth.JWTAuthentication(config.get_trino_jwt_token(required=True))
        kwargs["http_scheme"] = "https"
        return ibis.trino.connect(**kwargs)
    elif authentication == "oauth2":
        import trino as trino_pkg

        kwargs["auth"] = trino_pkg.auth.OAuth2Authentication()
        kwargs["http_scheme"] = "https"
        return ibis.trino.connect(**kwargs)
    else:
        raise DataContractException(
            type="trino-connection",
            name="unsupported_authentication",
            reason=(
                "Unsupported DATACONTRACT_TRINO_AUTHENTICATION value "
                f"{authentication!r}. Supported values are: basic, jwt, oauth2."
            ),
            engine="datacontract-cli",
        )


def _connect_exasol(ibis, server: Server, config: Config):
    import ssl

    from datacontract.engines.ibis.connections.exasol_patch import apply_exasol_compatibility_patch

    host = config.get_exasol_host() or server.host
    # pyexasol takes the certificate policy as a host suffix: `host/<sha256>` pins the
    # certificate, `host/nocertcheck` skips verification.
    if fingerprint := config.get_exasol_fingerprint():
        # pyexasol reads a comma in the host as another host, which would get the login too.
        if not re.fullmatch(r"[0-9A-Fa-f]+", fingerprint):
            raise DataContractException(
                type="exasol-connection",
                name="invalid_fingerprint",
                reason="DATACONTRACT_EXASOL_FINGERPRINT must be the hexadecimal fingerprint of the certificate.",
                engine="datacontract-cli",
            )
        host = f"{host}/{fingerprint}"
    elif not config.get_exasol_validate_certificate():
        host = f"{host}/nocertcheck"
    # ibis defaults to CERT_NONE; restore pyexasol's own default of verifying the
    # certificate unless a suffix replaces that check.
    cert_reqs = ssl.CERT_NONE if host and "/" in host else ssl.CERT_REQUIRED
    kwargs = dict(
        host=host,
        port=config.get_exasol_port() or (int(server.port) if server.port else 8563),
        user=config.get_exasol_username(required=True),
        password=config.get_exasol_password(required=True),
        websocket_sslopt={"cert_reqs": cert_reqs},
    )
    schema = config.get_exasol_schema() or server.schema_
    if schema:
        kwargs["schema"] = schema

    try:
        con = ibis.exasol.connect(**kwargs)
    except Exception as e:
        # pyexasol renders its errors as a multi-line block; the run reports only the first line.
        message = getattr(e, "message", None)
        if isinstance(message, str):
            raise ConnectionError(message) from e
        raise
    apply_exasol_compatibility_patch(con)
    return con


# clickhouse-connect speaks ClickHouse's HTTP interface, but contracts often name
# the native protocol port that clickhouse-client uses.
_CLICKHOUSE_NATIVE_TO_HTTP_PORT = {9000: 8123, 9440: 8443}


def _connect_clickhouse(ibis, server: Server, run: Run | None, config: Config):
    secure = config.get_clickhouse_secure(default=False)
    port = config.get_clickhouse_port() or (int(server.port) if server.port else None)
    if port in _CLICKHOUSE_NATIVE_TO_HTTP_PORT:
        http_port = _CLICKHOUSE_NATIVE_TO_HTTP_PORT[port]
        message = f"Port {port} is ClickHouse's native protocol port; connecting to its HTTP port {http_port}"
        if run:
            run.log_info(message)
        else:
            logger.info(message)
        port = http_port
    return ibis.clickhouse.connect(
        host=config.get_clickhouse_host() or server.host,
        port=port or (8443 if secure else 8123),
        database=config.get_clickhouse_database() or server.database or "default",
        user=config.get_clickhouse_username() or "default",
        password=config.get_clickhouse_password() or "",
        secure=secure,
    )


def _connect_hive(ibis, server: Server, config: Config):
    """Connect to a HiveServer2 through ibis's Impala backend: impyla speaks both.

    The defaults match a HiveServer2 with ``hive.server2.authentication=NONE``,
    which still expects a SASL PLAIN handshake with any user name.
    """
    from datacontract.engines.ibis.connections.hive_patch import apply_hive_compatibility_patch

    con = ibis.impala.connect(
        host=config.get_hive_host() or server.host,
        port=config.get_hive_port() or (int(server.port) if server.port else 10000),
        user=config.get_hive_username() or "hive",
        password=config.get_hive_password() or "hive",
        database=config.get_hive_database() or server.database,
        use_ssl=config.get_hive_use_ssl(default=False),
        auth_mechanism=config.get_hive_auth_mechanism() or "PLAIN",
        use_http_transport=config.get_hive_use_http_transport(default=False),
        http_path=config.get_hive_http_path() or "",
    )
    apply_hive_compatibility_patch(con)
    return con


def _connect_dremio(server: Server, run: Run | None, config: Config):
    """Connect to Dremio through the REST API of its web console (port 9047).

    A personal access token (``DATACONTRACT_DREMIO_TOKEN``) wins over a user name
    and password. The contract's ``schema`` is the path the queries run in, so a
    table in a nested folder is named by its table name alone.
    """
    from datacontract.engines.ibis.connections import dremio

    host = config.get_dremio_host() or server.host
    if not host:
        raise DataContractException(
            type="dremio-connection",
            name="Missing Dremio host",
            result=ResultEnum.failed,
            reason="The Dremio server has no host. Set it in the contract or with DATACONTRACT_DREMIO_HOST.",
            engine="datacontract-cli",
        )
    port = config.get_dremio_port() or (int(server.port) if server.port else 9047)
    scheme = "https" if config.get_dremio_use_ssl() else "http"
    token = config.get_dremio_token()
    username = None if token else config.get_dremio_username(required=True)
    password = None if token else config.get_dremio_password(required=True)
    context = dremio.split_path(config.get_dremio_schema() or server.schema_)
    if run:
        run.log_info(
            f"Connecting to dremio at {scheme}://{host}:{port}" + (f" in {'.'.join(context)}" if context else "")
        )
    client = dremio.DremioRestClient(
        f"{scheme}://{host}:{port}",
        username=username,
        password=password,
        token=token,
        context=context,
        verify=config.get_dremio_validate_certificate(),
        connect_timeout=config.get_connect_timeout(),
    )
    # Sign in now, so that wrong credentials fail the connection rather than the first check.
    client.authorization()
    return dremio.connect(client)


def _get_custom_property(server: Server, name: str):
    if server.customProperties:
        for prop in server.customProperties:
            if prop.property == name:
                return prop.value
    return None


def _unsupported(run: Run, reason: str):
    run.checks.append(
        Check(
            type="general",
            name="Check that server type is supported",
            result=ResultEnum.error,
            reason=reason,
            engine="datacontract-cli",
        )
    )
    run.log_error(reason)
