---
sidebar_position: 1
title: "SQL Quality Rules"
description: "Run a custom SQL query against the data source and compare the result to an expected value or range."
---

# SQL Quality Rules

A `type: sql` rule runs a custom SQL query against the server and compares the single returned value to a threshold. It is the most flexible rule type — use it whenever a check can be expressed as a query. The query must be read-only, and is written in the [dialect of the selected server](#sql-dialect).

## Property-level example

```yaml
schema:
  - name: orders
    properties:
      - name: order_total
        logicalType: integer
        physicalType: bigint
        required: true
        quality:
          - type: sql
            description: 95% of all order total values are expected to be between 10 and 499 EUR.
            query: |
              SELECT quantile_cont(order_total, 0.95) AS percentile_95
              FROM orders
            mustBeBetween:
              - 1000
              - 99900
```

## Schema-level example

```yaml
schema:
  - name: orders
    quality:
      - type: sql
        description: The maximum duration between two orders should be less than 3600 seconds.
        query: |
          SELECT MAX(duration) AS max_duration
          FROM (
            SELECT EXTRACT(EPOCH FROM (order_timestamp - LAG(order_timestamp)
                   OVER (ORDER BY order_timestamp))) AS duration
            FROM orders
          ) subquery
        mustBeLessThan: 3600
```

## Placeholders

Instead of hard-coding names, the query can reference the schema, the property, and the location the server names:

| Placeholder | Replaced with |
|---|---|
| `${model}` / `${table}` / `${object}` | the name of the schema object the rule belongs to |
| `${field}` / `${column}` / `${property}` | the name of the property the rule belongs to (property-level rules only) |
| `${schema}` | the server's `schema` |
| `${dataset}` | the server's `dataset` (BigQuery) |
| `${project}` | the server's `project` (BigQuery) |
| `${catalog}` | the server's `catalog` (Databricks, Trino) |
| `${database}` | the server's `database` (Postgres, SQL Server, Snowflake) |

The `$` is optional: `{schema}` works the same as `${schema}`. A placeholder the server has no value for falls back to the name of the schema object.

Any other `${NAME}` or `${NAME:-default}` in the query is an ODCS v3.2.0 [variable reference](../configuration.md#variables-in-the-data-contract), resolved from the environment after the placeholders above. A reference to an unset variable without a default fails the check with the variable's name.

```yaml
quality:
  - type: sql
    description: The orders table is not empty.
    query: |
      SELECT COUNT(*) FROM ${project}.${dataset}.${table}
    mustBeGreaterThan: 0
```

## Comparators

The query must return a single value, which is compared using one or more of these comparators. With several, all of them must hold.

| Comparator | Passes when the result… |
|---|---|
| `mustBe` | equals the value |
| `mustNotBe` | does not equal the value |
| `mustBeGreaterThan` / `mustBeGreaterOrEqualTo` | is above a lower bound |
| `mustBeLessThan` / `mustBeLessOrEqualTo` | is below an upper bound |
| `mustBeBetween` / `mustNotBeBetween` | is inside / outside a `[min, max]` range |

## The query must be a query

A rule computes a single value from the data, so the query must be a **single read-only statement** — a `SELECT`, a `WITH … SELECT`, a `UNION`, or a parenthesized query. Anything else is reported as a failed check and never sent to the data source: DDL (`CREATE`, `DROP`, `ALTER`), DML (`INSERT`, `UPDATE`, `DELETE`), `COPY`, `ATTACH`, `INSTALL`/`LOAD`, `SET`, `PRAGMA`, `CALL`, a write nested in a query (`WITH x AS (DELETE …)`, `SELECT … INTO`), a second statement appended behind a legitimate one, `TRANSFORM … USING`, which runs a program on Hive and Spark, a block comment that contains `/*`, because data sources disagree on where such a comment ends, and on Spark, Databricks and Hive a comment that ends in a backslash, which Spark continues on the next line.

On Impala, Hive, Spark, Databricks and Dremio, a hint such as `/*+ MAPJOIN(c) */` may hold only words, numbers, punctuation and quoted names, because these engines read a quote or a comment in a hint past the end of the hint.

On server types that use the `duckdb` dialect, the functions that run SQL given as text (`query`, `json_execute_serialized_sql`, `mysql_query`, `mysql_execute`) are refused as well, and so are those that read the settings or the AWS login of the machine running the test (`current_setting`, `duckdb_settings`, `load_aws_credentials`).

On other server types, functions that write, change settings, run code or run SQL given as text are refused, for example:

- `postgres`, `redshift`: `set_config`, `nextval`, `query_to_xml`, `dblink`, `pg_read_file`, `lo_import`, `pg_terminate_backend`
- `databricks`, `spark`, `hive`: `reflect`, `java_method`, `http_request`, `remote_query`, `secret`
- `snowflake`: `SYSTEM$CANCEL_QUERY`, `SYSTEM$ABORT_SESSION`

In a contract posted to the [API server](../api.md), functions that read from another system or a file are refused as well:

- `clickhouse`: `url`, `s3`, `file`, `remote`, `mysql`, `postgresql`, `executable`
- `sqlserver`: `OPENQUERY`, `OPENROWSET`, `OPENDATASOURCE`
- `oracle`: the packages `UTL_HTTP`, `UTL_FILE`, `UTL_INADDR`, `DBMS_XMLGEN`, `DBMS_SQL`, and `HTTPURITYPE`
- `trino`, `athena`: `query`, `raw_query`, `procedure`
- `bigquery`, `dremio`: `EXTERNAL_QUERY`

These lists cannot be complete, so give the login of the test read access to the tested tables only. Postgres and Redshift are tested over a read-only connection, so a query that locks rows (`FOR UPDATE`) or calls a function that writes fails.

This applies to every data source, and to every way the CLI is run. A data contract is not always written by the person whose credentials execute it.

## SQL dialect

There is no `dialect` field on a quality rule. The dialect is **derived from the type of the server the rule runs against**, so a query is read the same way the engine that runs it will read it — BigQuery's backtick-quoted table names, Snowflake's `SAMPLE`, SQL Server's `TOP` and Postgres' `->>` are all understood without any declaration:

| Server type | SQL dialect |
|---|---|
| `local`, `s3`, `gcs`, `azure`, `kafka`, `api`, `iceberg`, `duckdb`, `mysql` | `duckdb` |
| `postgres` | `postgres` |
| `redshift` | `redshift` |
| `oracle` | `oracle` |
| `sqlserver` | `tsql` |
| `snowflake` | `snowflake` |
| `bigquery` | `bigquery` |
| `databricks` | `databricks` |
| `athena` | `athena` |
| `trino` | `trino` |
| `exasol` | `exasol` |
| `impala`, `hive` | `hive` |
| `clickhouse` | `clickhouse` |
| `dremio` | `dremio` |
| `dataframe` | `spark` |

The ODCS synonyms resolve to the spelling above before the dialect is looked up, so `postgresql` is read as `postgres`. A server declared as `type: custom` with `customType: mssql` is read as `tsql`, like `sqlserver`.

Files, Kafka topics, API responses, Iceberg tables and MySQL are queried through DuckDB, so a rule on those server types is written in DuckDB SQL, including its functions, such as `read_parquet` or `list_contains`. MySQL-only syntax, such as backtick-quoted names or `DATE_SUB`, does not work there. On MySQL the table is not copied into DuckDB first. DuckDB sends the columns, filters and aggregates of the query to the server where it can. String comparisons it sends follow the column's MySQL collation, which is case-insensitive by default.

## Notes

- **Referencing the data** — reference the schema/table by its name in the `FROM` clause (e.g. `FROM orders`).
- **`severity`** — set `severity: warning` to report a failing rule without failing the run (see [`--fail-on`](../commands/ci.md)).
