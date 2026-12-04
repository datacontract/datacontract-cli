---
sidebar_position: 1
title: "Amazon Athena Reference"
sidebar_label: "Amazon Athena"
description: "All Athena authentication options and data type handling."
---

# <img className="page-icon" src="/img/icons/athena.svg" alt="" /> Amazon Athena Reference

Authentication options and data type handling for [Athena connections](../testing/athena.md).

## Server

```yaml
servers:
  - server: athena
    type: athena
    catalog: awsdatacatalog # default
    schema: my_database     # in Athena, this is called "database"
    regionName: eu-central-1
    stagingDir: s3://my-bucket/athena-results/
```

## Authentication

Athena authenticates as an AWS principal, so an existing AWS session is enough — `aws sso login`, `AWS_PROFILE`, EC2/ECS/EKS instance roles, or GitHub OIDC in CI. Unlike Redshift, no database user is involved, so nothing has to be minted or configured.

Set the variables below only to override that with static keys:

| Variable | Example | Description |
|---|---|---|
| `DATACONTRACT_S3_REGION` | `eu-central-1` | Region of the Athena service |
| `DATACONTRACT_S3_ACCESS_KEY_ID` | `AKIAXV5Q5Q...` | AWS Access Key ID |
| `DATACONTRACT_S3_SECRET_ACCESS_KEY` | `93S7LRrJ...` | AWS Secret Access Key |
| `DATACONTRACT_S3_SESSION_TOKEN` | `AQoDYXdzEJr...` | AWS temporary session token (optional) |

`catalog`, `schema` (the Athena database), `regionName`, and `stagingDir` (required, for query results) come from the contract's `servers` block; they can be overridden with `DATACONTRACT_ATHENA_CATALOG`, `DATACONTRACT_ATHENA_SCHEMA`, `DATACONTRACT_S3_REGION` (takes precedence over `regionName`), and `DATACONTRACT_ATHENA_STAGING_DIR`. The credentials need `athena:StartQueryExecution` plus read access to the data and write access to `stagingDir`, and `glue:GetTables` to import.

## Data types

### Importing

`datacontract import athena` reads the table metadata from the AWS Glue Data Catalog, where Athena keeps it. Glue stores the Hive spelling of two types, which the import rewrites to what Athena reports back — `string` → `varchar` and `binary` → `varbinary` — so the physical type checks pass on the first test run. Every other type already compares equal in the Athena dialect (`int`/`integer`, `array<int>`/`array(integer)`, `struct`/`row(...)`, `decimal`/`decimal(10,2)`).

Types map through the shared Glue mapping: `string`/`varchar`/`char` → `string`, `int`/`bigint`/`smallint`/`tinyint` → `integer`, `float`/`double`/`decimal` → `number`, `boolean` → `boolean`, `date` → `date`, `timestamp` → `timestamp`, `array<...>` → `array`, `struct<...>` → `object`, `binary` → `string` (format `binary`), `map<...>` → no logical type.

### Testing

Athena supports **native type introspection**: the declared `physicalType` is checked against the actual column type from the Athena catalog. Timezone variants of timestamps are interchangeable; parameters are only enforced when declared. A `physicalType` that isn't valid Athena SQL falls back to the logical type category comparison.

### Testing an Iceberg table at a point in time

Set `DATACONTRACT_ATHENA_REF` to test the Iceberg tables as of a tag, the head of a branch, or a snapshot ID instead of their current snapshot:

```bash
DATACONTRACT_ATHENA_REF=release-2026-11 datacontract test datacontract.yaml   # a tag or branch
DATACONTRACT_ATHENA_REF=4358109269873137077 datacontract test datacontract.yaml   # a snapshot ID
```

Athena reads an older snapshot with `FOR VERSION AS OF` and a snapshot ID only, so the CLI looks the value up as a tag or branch in the table's `$refs` metadata table and reads the snapshot it points to. A value that names no tag or branch and consists of digits is read as a snapshot ID, so a tag or branch whose name consists of digits wins over a snapshot ID.

The value applies to every table of the contract, in the checks and in SQL quality rules, and each table must have it, otherwise its checks fail with the table and the reference in the message. A tag or branch can carry the same name on several tables; a snapshot ID belongs to one table, so select that table with `--schema-name` when the contract has more than one. A SQL quality rule reads every contract table it names at the reference, so a rule that joins two contract tables needs the reference on both and fails with a snapshot ID; use a tag for such rules. Tables a SQL quality rule reads that the contract does not describe keep their current state, including a table of the same name in another database or catalog. The checks see the columns the table had at that snapshot, while the physical type checks compare the types the catalog declares now. Only Iceberg tables have snapshots; other tables fail.
