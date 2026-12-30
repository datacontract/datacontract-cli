---
sidebar_position: 18
title: "API"
description: "Run the Data Contract CLI as a web server exposing a REST API for testing, linting, and exporting."
---

# API

The Data Contract CLI can run as a web server that exposes a REST API for data contract testing, linting, exporting, and changelogs. This is useful for integrating data contract checks into other services.

You can try a public demo at [api.datacontract.com](https://api.datacontract.com). Note that the demo endpoint cannot connect to your secured data sources.

## Starting the API

The API requires the `api` extra:

```bash
pip install 'datacontract-cli[api]'
```

Set an API key and start the server:

```bash
export DATACONTRACT_CLI_API_KEY=<your-secret-key-such-as-a-random-uuid>
datacontract api
```

The server does not start without an API key, see [Secure the API](#secure-the-api).

| Option | Default | Description |
|---|---|---|
| `--port` | `4242` | Bind the socket to this port. |
| `--host` | `127.0.0.1` | Bind to this host. In Docker, use `0.0.0.0`. |
| `--debug` / `--no-debug` | `--no-debug` | Enable debug logging. |

You can pass extra keyword arguments through to `uvicorn.run()`, e.g.:

```bash
datacontract api --port 1234 --root_path /datacontract
```

## OpenAPI / Swagger UI

Once running, open the interactive OpenAPI documentation (Swagger UI) at
[http://localhost:4242](http://localhost:4242). You can execute the commands directly from the UI, after entering the API key under **Authorize**.

The OpenAPI 3.1 document itself is served at `http://localhost:4242/openapi.json` and can be fed to
a client generator:

```bash
curl -s http://localhost:4242/openapi.json > openapi.json
```

## Test a data contract

POST a data contract as the request body to `/test` and receive the test results as JSON:

```bash
curl -X POST "http://localhost:4242/test?server=production" \
  -H "x-api-key: $DATACONTRACT_CLI_API_KEY" \
  --data-binary @datacontract.yaml
```

You can also send the YAML inline with `-H 'Content-Type: application/yaml'`.

## Export a data contract

```bash
curl -X POST "http://localhost:4242/export?format=sql" \
  -H "x-api-key: $DATACONTRACT_CLI_API_KEY" \
  --data-binary @datacontract.yaml
```

## Comparing two contracts

Both comparison endpoints take the same JSON body: `v1` (before) and `v2` (after) as YAML strings.

`POST /changelog` lists what changed. The response is a JSON object with `summary` (one entry per changed field) and `entries` (one per atomic change):

```bash
curl -X POST "http://localhost:4242/changelog" \
  -H "x-api-key: $DATACONTRACT_CLI_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "v1": "'"$(cat v1.odcs.yaml)"'",
    "v2": "'"$(cat v2.odcs.yaml)"'"
  }'
```

`POST /breaking` grades those same changes for compatibility impact. It adds a `level` (`info`, `warning` or `error`) and a `rule_id` to every entry, plus a top-level `is_breaking` flag that is `true` when any entry is an `error`:

```bash
curl -X POST "http://localhost:4242/breaking" \
  -H "x-api-key: $DATACONTRACT_CLI_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "v1": "'"$(cat v1.odcs.yaml)"'",
    "v2": "'"$(cat v2.odcs.yaml)"'"
  }'
```

```json
{
  "summary": [...],
  "entries": [
    {
      "path": "schema.orders.properties.order_id.logicalTypeOptions.pattern",
      "change_type": "updated",
      "level": "warning",
      "direction": "undetermined",
      "message": "Changed validation constraint at schema.orders.properties.order_id.logicalTypeOptions.pattern from '^ORD-[0-9]+$' to '^ORD-[0-9]{4}$'",
      "rule_id": "validation-constraint-changed",
      "old_value": "^ORD-[0-9]+$",
      "new_value": "^ORD-[0-9]{4}$"
    }
  ],
  "perspective": "consumer",
  "is_breaking": false
}
```

See [Compare contract versions](./compare-contract-versions.md) for the severity levels and the rules behind them.

## Configure server credentials

To connect to a data source, set the required credentials as environment variables **before starting the API** (see [Configuration](./configuration.md)). For example, for Snowflake:

```bash
export DATACONTRACT_SNOWFLAKE_USERNAME=123
export DATACONTRACT_SNOWFLAKE_PASSWORD=
export DATACONTRACT_SNOWFLAKE_WAREHOUSE=
export DATACONTRACT_SNOWFLAKE_ROLE=
```

Alternatively, `POST /test` accepts credentials per request via `datacontract-*` headers (e.g. `datacontract-snowflake-password`), matched case-insensitively and applied to that request only. This allows one server to test contracts for different tenants without sharing credentials through the process environment. Serve the API over HTTPS when sending credential headers.

## Secure the API

The API cannot be used without an API key. Set `DATACONTRACT_CLI_API_KEY` to a secret value (such as a random UUID) before starting the server:

```bash
export DATACONTRACT_CLI_API_KEY=<your-secret-key-such-as-a-random-uuid>
```

Every endpoint requires the header `x-api-key` with this key, and answers `401` when it is missing and `403` when it is wrong. Only the Swagger UI and the OpenAPI document are served without a key.

Without the variable, `datacontract api` exits with an error. If you start the app with another server, such as `uvicorn datacontract.api:app`, every endpoint answers `503` until the variable is set.

## Posted contracts are untrusted

A data contract carries SQL and names the hosts to connect to, so a contract that arrives over HTTP is treated as untrusted input, even when the caller has the API key:

- a `quality.type: sql` rule must be a **read-only query** — DDL, DML, `COPY`, `ATTACH` and the like are reported as a failed check instead of being executed; a row filter sent with the request must be read-only as well; on the file server types, both read the tables of the contract only, not files by themselves (`read_text`, `read_csv`, a URL named as a table);
- a credential held in the server's environment is **never sent to a host the contract names** (see [Configuration](./configuration.md)), nor to one a request header names, such as `datacontract-snowflake-host` or `datacontract-kafka-schema-registry-url`. For `hana`, `kafka` and `api` servers nothing pins the host, so send their credentials as request headers;
- the same holds for the **server's own login**: an Azure CLI or Windows login on SQL Server and the AWS identity on Redshift are used only for the host set on the server (`DATACONTRACT_SQLSERVER_HOST`, `DATACONTRACT_REDSHIFT_HOST`), and a header can neither select them nor choose the Redshift user they log in as;
- options that name a **file on the server's disk** or the **server's own identity**, such as `datacontract-snowflake-private-key-file` or `datacontract-snowflake-workload-identity-provider`, are refused as headers; send the key itself instead of its path (e.g. `datacontract-snowflake-private-key`);
- an `iceberg` server is tested only in the **catalog the operator sets in `DATACONTRACT_ICEBERG_CATALOG_URL`** on the server: the `catalogUrl` of the contract is not used, and headers that set the catalog's URL, type, properties or S3 endpoint are refused;
- a SQL Server `driver` from the contract or a header must be a Microsoft `ODBC Driver <version> for SQL Server`;
- a `snowflake` server is tested only on a **host under `snowflakecomputing.com` or `snowflakecomputing.cn`**, or on the host the operator sets in `DATACONTRACT_SNOWFLAKE_HOST` on the server, whose port a header cannot change, as the Snowflake driver reads and writes the local files its server names;
- a `publish_url` may only point at the **Entropy Data platform or the host set via `ENTROPY_DATA_HOST`** on the server — per-request `entropy-data-host` headers do not widen this, and other hosts are refused;
- `authoritativeDefinitions` are **only resolved against the Entropy Data platform or the host set via `ENTROPY_DATA_HOST`** on the server — per-request `entropy-data-host` headers do not widen this; a URL on any other host, or a reference to a local file, is refused, and a failed lookup reports only the URL, never what the host answered. An API key goes only to the host it belongs to — the server's `ENTROPY_DATA_API_KEY` to exactly `ENTROPY_DATA_HOST`, an `entropy-data-api-key` sent to `/test` to that request's `entropy-data-host`, with all Entropy Data domains counting as one host;
- `servers[].type: local` is **refused**, so a caller cannot read the files of the machine running the API;
- an `api` server's requests, and the download of the `schema` URL of `POST /lint`, **may not reach a private network address**, so a caller cannot read or write services in the server's own network; proxies and CA bundles from the environment (`HTTPS_PROXY`, `REQUESTS_CA_BUNDLE`) are not used for them. A `schema` on the host set via `ENTROPY_DATA_HOST` on the server is always read;
- the `endpointUrl` of an `s3` server must be **Amazon S3 or Google Cloud Storage**, as any other endpoint may lead into the server's own network;
- a Data Contract Specification `$ref` to a **local file** is refused;
- a `${VAR}` reference in the contract resolves **only from the variables the operator allow-listed**, so a posted contract cannot read the server's environment;
- for a file-based server type (`s3`, `gcs`, `azure`), the `location` must be a **URL of that storage** (for `azure`, on a Microsoft host; for `s3` and `gcs`, without `?` or `#`), also with each schema name filled in for `{model}`, and the DuckDB connection is **confined to the data locations the contract declares**;
- for `iceberg`, `kafka` and `mysql`, the DuckDB connection **cannot read files or reach other hosts** once the data is loaded or attached.

If the deployment serves its own files on purpose — the data mounted next to the API in the same container, say — allow it explicitly:

```bash
export DATACONTRACT_CLI_API_ALLOW_LOCAL_FILES=true
```

The contract is then still confined to the paths it declares, but a caller chooses those paths, so only turn this on where callers are trusted.

Likewise, a posted contract resolves no `${VAR}` references at all until you name the variables it may read — the environment holds your credentials, not the contract author's:

```bash
export DATACONTRACT_CLI_API_CONTRACT_VARIABLES='TABLE_*,CUTOFF_DATE'
```

If the APIs to test live in the server's own network, or the `s3` servers use another S3-compatible storage such as MinIO, allow private network addresses:

```bash
export DATACONTRACT_CLI_API_ALLOW_PRIVATE_NETWORK=true
```

These settings are also options on the command: `datacontract api --contract-variables 'TABLE_*' --allow-local-files --allow-private-network`. The patterns are comma-separated fnmatch globs matched case-sensitively; a variable outside the list is indistinguishable from an unset one. `*` allows every variable, **including every credential in the server's environment**, so use it only where callers are trusted.

## Run as a Docker container

The pre-built image can run the API in any container environment (Docker Compose, Kubernetes, Azure Container Apps, Google Cloud Run, …):

```yaml
services:
  datacontract-api:
    image: datacontract/cli:latest
    ports:
      - "4242:4242"
    environment:
      - DATACONTRACT_CLI_API_KEY=a079ce4c-af90-45ab-abe5-a8d7697f60d6
    command: ["api", "--host", "0.0.0.0"]
```

See the [`api` command reference](./commands/api.md).
