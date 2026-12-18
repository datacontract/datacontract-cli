"""Tests for `datacontract import --merge` and `DataContract.import_from_source(..., merge=...)`."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml
from open_data_contract_standard.model import (
    CustomProperty,
    DataQuality,
    Description,
    MapDefinition,
    OpenDataContractStandard,
    Relationship,
    Role,
    SchemaObject,
    SchemaProperty,
    Server,
    ServiceLevelAgreementProperty,
    Team,
    TeamMember,
)
from typer.testing import CliRunner

from datacontract.cli import app
from datacontract.data_contract import DataContract
from datacontract.imports.merge import merge_data_contracts, prepare_merge_import
from datacontract.imports.odcs_helper import create_odcs, create_property, create_schema_object, create_server
from datacontract.model.exceptions import DataContractException


def _sample_existing_contract() -> OpenDataContractStandard:
    odcs = OpenDataContractStandard(
        apiVersion="v3.2.0",
        kind="DataContract",
        id="orders-contract",
        name="Orders Contract",
        version="2.1.0",
        status="active",
        domain="commerce",
        description=Description(purpose="Core order tables", usage="Analytics"),
        team=Team(name="Checkout Team", members=[TeamMember(username="alice", role="owner")]),
        roles=[Role(role="analyst", access="read")],
        slaProperties=[ServiceLevelAgreementProperty(property="freshness", value="24", unit="hours")],
        tags=["core", "tier-1"],
        customProperties=[CustomProperty(property="costCenter", value="cc-42")],
        servers=[
            Server(
                server="production",
                type="postgres",
                host="pg.internal",
                port=5432,
                database="orders_db",
                schema="sales",
                environment="prod",
            )
        ],
        schema=[
            SchemaObject(
                id="orders-schema-id",
                name="orders_logical",
                physicalName="orders",
                logicalType="object",
                physicalType="table",
                businessName="Customer Orders",
                description="Hand-written table description",
                tags=["pii"],
                quality=[DataQuality(id="orders-row-count", type="library", metric="rowCount", mustBeGreaterThan=0)],
                customProperties=[CustomProperty(property="retentionDays", value=365)],
                properties=[
                    SchemaProperty(
                        id="order-id-prop",
                        name="order_id",
                        physicalName="order_id",
                        logicalType="string",
                        physicalType="uuid",
                        required=True,
                        primaryKey=True,
                        primaryKeyPosition=1,
                        businessName="Order Identifier",
                        description="Unique order UUID",
                        classification="internal",
                        criticalDataElement=True,
                        tags=["key"],
                        examples=["123e4567-e89b-12d3-a456-426614174000"],
                        customProperties=[CustomProperty(property="ownerNote", value="immutable")],
                    ),
                    SchemaProperty(
                        name="customer_code",
                        physicalName="customer_code",
                        logicalType="string",
                        physicalType="character varying(20)",
                        logicalTypeOptions={"minLength": 3, "maxLength": 20, "pattern": "^[A-Z0-9]+$"},
                        description="Customer short code",
                        quality=[DataQuality(type="library", metric="nullValues", mustBe=0)],
                    ),
                    SchemaProperty(
                        name="status_score",
                        physicalName="status_score",
                        logicalType="string",
                        physicalType="varchar(10)",
                        logicalTypeOptions={"minLength": 1, "maxLength": 10},
                    ),
                    SchemaProperty(
                        name="legacy_col",
                        physicalName="legacy_col",
                        logicalType="string",
                        physicalType="text",
                    ),
                ],
            ),
            SchemaObject(
                name="deprecated_table",
                physicalName="deprecated_table",
                logicalType="object",
                physicalType="table",
                properties=[create_property(name="id", logical_type="integer", physical_type="integer")],
            ),
        ],
    )
    return odcs


def test_merge_preserves_contract_and_element_metadata_while_updating_structure(caplog):
    existing = _sample_existing_contract()

    imported = create_odcs()
    imported.servers = [
        create_server(name="postgres", server_type="postgres", host="pg.internal", database="orders_db")
    ]
    imported.schema_ = [
        create_schema_object(
            name="orders",
            physical_type="table",
            description="DB comment that should not overwrite hand-written description",
            properties=[
                create_property(
                    name="order_id",
                    logical_type="string",
                    physical_type="uuid",
                    required=True,
                    primary_key=True,
                    primary_key_position=1,
                    examples=["generated-example"],
                ),
                create_property(
                    name="customer_code",
                    logical_type="string",
                    physical_type="character varying(50)",
                    max_length=50,
                    required=True,
                ),
                # Changed logicalType from string -> integer: old string logicalTypeOptions must be reset.
                create_property(
                    name="status_score",
                    logical_type="integer",
                    physical_type="integer",
                ),
                # Newly added column on source.
                create_property(
                    name="currency",
                    logical_type="string",
                    physical_type="character varying(3)",
                    max_length=3,
                    required=True,
                ),
            ],
        ),
        create_schema_object(
            name="payments",
            physical_type="table",
            properties=[
                create_property(
                    name="payment_id",
                    logical_type="string",
                    physical_type="uuid",
                    primary_key=True,
                    required=True,
                ),
                create_property(
                    name="order_id",
                    logical_type="string",
                    physical_type="uuid",
                    relationships=[Relationship(type="foreignKey", to="orders.order_id")],
                ),
            ],
        ),
    ]

    plan = prepare_merge_import(
        "postgres",
        source=None,
        kwargs={"postgres_table": ["payments"]},
        merge=existing,
    )
    assert plan.source == "pg.internal"
    assert plan.kwargs["port"] == 5432
    assert plan.kwargs["database"] == "orders_db"
    assert plan.kwargs["schema"] == "sales"
    assert plan.kwargs["postgres_table"] == ["orders", "deprecated_table", "payments"]
    assert plan.kwargs["merge_optional_tables"] == {"orders", "deprecated_table"}

    with caplog.at_level(logging.WARNING):
        merged = merge_data_contracts(plan, imported)

    # Contract-level metadata preserved from existing.
    assert merged.id == "orders-contract"
    assert merged.name == "Orders Contract"
    assert merged.version == "2.1.0"
    assert merged.status == "active"
    assert merged.domain == "commerce"
    assert merged.description.purpose == "Core order tables"
    assert merged.team.name == "Checkout Team"
    assert merged.roles[0].role == "analyst"
    assert merged.slaProperties[0].property == "freshness"
    assert merged.tags == ["core", "tier-1"]
    assert merged.customProperties == [CustomProperty(property="costCenter", value="cc-42")]
    assert merged.servers[0].server == "production"
    assert merged.servers[0].environment == "prod"

    # Missing old table removed with warning; existing order kept, new table appended.
    assert [s.physicalName for s in merged.schema_] == ["orders", "payments"]
    assert "deprecated_table" in caplog.text

    orders = merged.schema_[0]
    assert orders.id == "orders-schema-id"
    assert orders.name == "orders_logical"
    assert orders.businessName == "Customer Orders"
    assert orders.description == "Hand-written table description"
    assert orders.tags == ["pii"]
    assert orders.quality[0].id == "orders-row-count"
    assert orders.customProperties == [CustomProperty(property="retentionDays", value=365)]

    # Columns updated from source (legacy_col dropped, currency added).
    assert [p.name for p in orders.properties] == ["order_id", "customer_code", "status_score", "currency"]

    order_id, customer_code, status_score, currency = orders.properties
    assert order_id.id == "order-id-prop"
    assert order_id.businessName == "Order Identifier"
    assert order_id.description == "Unique order UUID"
    assert order_id.classification == "internal"
    assert order_id.criticalDataElement is True
    assert order_id.examples == ["123e4567-e89b-12d3-a456-426614174000"]
    assert order_id.customProperties == [CustomProperty(property="ownerNote", value="immutable")]

    # logicalTypeOptions merges source maxLength while keeping author minLength & pattern.
    assert customer_code.physicalType == "character varying(50)"
    assert customer_code.required is True
    assert customer_code.description == "Customer short code"
    assert customer_code.quality[0].metric == "nullValues"
    assert customer_code.logicalTypeOptions == {"minLength": 3, "maxLength": 50, "pattern": "^[A-Z0-9]+$"}

    # logicalType changed string -> integer: old string options dropped.
    assert status_score.logicalType == "integer"
    assert status_score.logicalTypeOptions is None

    assert currency.physicalType == "character varying(3)"
    assert currency.logicalTypeOptions == {"maxLength": 3}


def test_merge_nested_object_array_and_map_properties():
    existing = create_odcs(id="nested-id")
    existing.schema_ = [
        create_schema_object(
            name="events",
            properties=[
                create_property(
                    name="payload",
                    logical_type="object",
                    physical_type="jsonb",
                    description="Event payload",
                    properties=[
                        create_property(
                            name="user_id",
                            logical_type="string",
                            physical_type="text",
                            classification="restricted",
                        )
                    ],
                ),
                create_property(
                    name="tags",
                    logical_type="array",
                    physical_type="text[]",
                    description="Tag list",
                    items=create_property(
                        name="items",
                        logical_type="string",
                        physical_type="text",
                        description="Single tag",
                    ),
                ),
                SchemaProperty(
                    name="attrs",
                    logicalType="map",
                    physicalType="map<string, int>",
                    description="Attributes",
                    map=MapDefinition(
                        key=create_property(name="key", logical_type="string", description="Key name"),
                        value=create_property(name="value", logical_type="integer", description="Attr count"),
                    ),
                ),
            ],
        )
    ]

    imported = create_odcs()
    imported.schema_ = [
        create_schema_object(
            name="events",
            properties=[
                create_property(
                    name="payload",
                    logical_type="object",
                    physical_type="jsonb",
                    properties=[
                        create_property(name="user_id", logical_type="string", physical_type="varchar(64)"),
                        create_property(name="session_id", logical_type="string", physical_type="uuid"),
                    ],
                ),
                create_property(
                    name="tags",
                    logical_type="array",
                    physical_type="varchar(32)[]",
                    items=create_property(name="items", logical_type="string", physical_type="varchar(32)"),
                ),
                SchemaProperty(
                    name="attrs",
                    logicalType="map",
                    physicalType="map<string, bigint>",
                    map=MapDefinition(
                        key=create_property(name="key", logical_type="string"),
                        value=create_property(name="value", logical_type="integer", physical_type="bigint"),
                    ),
                ),
            ],
        )
    ]

    plan = prepare_merge_import("sql", source=None, kwargs={}, merge=existing)
    merged = merge_data_contracts(plan, imported)

    payload, tags, attrs = merged.schema_[0].properties
    assert payload.description == "Event payload"
    assert [p.name for p in payload.properties] == ["user_id", "session_id"]
    assert payload.properties[0].classification == "restricted"
    assert payload.properties[0].physicalType == "varchar(64)"

    assert tags.description == "Tag list"
    assert tags.items.description == "Single tag"
    assert tags.items.physicalType == "varchar(32)"

    assert attrs.description == "Attributes"
    assert attrs.map.key.description == "Key name"
    assert attrs.map.value.description == "Attr count"
    assert attrs.map.value.physicalType == "bigint"


def test_merge_fails_when_explicitly_requested_table_is_missing():
    existing = _sample_existing_contract()
    imported = create_odcs()
    imported.schema_ = [create_schema_object(name="orders")]

    plan = prepare_merge_import(
        "postgres",
        source=None,
        kwargs={"postgres_table": ["does_not_exist"]},
        merge=existing,
    )
    with pytest.raises(DataContractException) as exc_info:
        merge_data_contracts(plan, imported)

    assert "does_not_exist" in exc_info.value.reason


def test_merge_cli_sql_additive_and_in_place(tmp_path):
    runner = CliRunner()
    contract_path = tmp_path / "contract.odcs.yaml"

    existing_yaml = """
apiVersion: v3.2.0
kind: DataContract
id: retail-orders
name: Retail Orders
version: 1.4.0
status: active
team:
  name: Data Platform
schema:
  - name: customers
    physicalName: customers
    logicalType: object
    physicalType: table
    description: Untouched table from another source
    properties:
      - name: customer_id
        logicalType: integer
        physicalType: integer
        primaryKey: true
        required: true
  - name: my_table
    physicalName: my_table
    logicalType: object
    physicalType: table
    description: Custom table description
    quality:
      - type: library
        metric: rowCount
        mustBeGreaterThan: 10
    properties:
      - name: field_one
        logicalType: string
        physicalType: VARCHAR(5)
        description: Preserved field description
        tags:
          - identifier
"""
    contract_path.write_text(existing_yaml, encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "import",
            "sql",
            "--source",
            "fixtures/postgres/data/data.sql",
            "--dialect",
            "postgres",
            "--merge",
            str(contract_path),
            "--output",
            str(contract_path),
        ],
    )
    assert result.exit_code == 0, result.output

    merged = yaml.safe_load(contract_path.read_text(encoding="utf-8"))
    assert merged["id"] == "retail-orders"
    assert merged["version"] == "1.4.0"
    assert merged["team"]["name"] == "Data Platform"
    assert [s["name"] for s in merged["schema"]] == ["customers", "my_table"]

    my_table = merged["schema"][1]
    assert my_table["description"] == "Custom table description"
    assert my_table["quality"][0]["metric"] == "rowCount"
    assert [p["name"] for p in my_table["properties"]] == ["field_one", "field_two", "field_three"]
    assert my_table["properties"][0]["physicalType"] == "VARCHAR(10)"
    assert my_table["properties"][0]["description"] == "Preserved field description"
    assert my_table["properties"][0]["tags"] == ["identifier"]


def test_merge_cli_in_place_does_not_corrupt_file_on_error(tmp_path):
    runner = CliRunner()
    contract_path = tmp_path / "contract.odcs.yaml"
    original_text = """
apiVersion: v3.2.0
kind: DataContract
id: keep-me-intact
version: 1.0.0
schema:
  - name: orders
    properties:
      - name: id
        logicalType: integer
"""
    contract_path.write_text(original_text, encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "import",
            "sql",
            "--source",
            "fixtures/does_not_exist.sql",
            "--dialect",
            "postgres",
            "--merge",
            str(contract_path),
            "--output",
            str(contract_path),
        ],
    )
    assert result.exit_code != 0
    assert contract_path.read_text(encoding="utf-8") == original_text


def test_merge_cli_id_owner_and_no_examples(tmp_path):
    runner = CliRunner()
    contract_path = tmp_path / "existing.odcs.yaml"
    out_path = tmp_path / "merged.odcs.yaml"

    existing = create_odcs(id="old-id", name="Old Name")
    existing.team = Team(name="Old Owner")
    existing.schema_ = [
        create_schema_object(
            name="users",
            properties=[create_property(name="email", logical_type="string", examples=["kept@example.com"])],
        )
    ]
    contract_path.write_text(existing.to_yaml(), encoding="utf-8")

    csv_file = tmp_path / "orders.csv"
    csv_file.write_text("order_id,amount\n1,42\n", encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "import",
            "csv",
            "--source",
            str(csv_file),
            "--no-examples",
            "--id",
            "new-id",
            "--owner",
            "New Owner",
            "--merge",
            str(contract_path),
            "--output",
            str(out_path),
        ],
    )
    assert result.exit_code == 0, result.output

    merged = yaml.safe_load(out_path.read_text(encoding="utf-8"))
    assert merged["id"] == "new-id"
    assert merged["team"]["name"] == "New Owner"
    assert [s["name"] for s in merged["schema"]] == ["users", "orders"]
    assert merged["schema"][0]["properties"][0]["examples"] == ["kept@example.com"]
    assert all("examples" not in prop for prop in merged["schema"][1]["properties"])


def test_merge_legacy_dcs_contract(tmp_path):
    dcs_path = tmp_path / "legacy_dcs.yaml"
    dcs_path.write_text(
        """
dataContractSpecification: 1.2.1
id: legacy-orders
info:
  title: Legacy Orders
  version: 3.0.0
  owner: Legacy Team
models:
  orders:
    description: Legacy orders table
    type: table
    fields:
      order_id:
        type: string
        primaryKey: true
        required: true
        description: Legacy PK
""",
        encoding="utf-8",
    )

    merged = DataContract.import_from_source(
        "sql",
        "fixtures/postgres/data/data.sql",
        dialect="postgres",
        merge=str(dcs_path),
    )

    assert merged.id == "legacy-orders"
    assert merged.version == "3.0.0"
    assert [s.name for s in merged.schema_] == ["orders", "my_table"]
    assert merged.schema_[0].description == "Legacy orders table"


def test_merge_cli_stdout_keeps_yaml_clean_with_warnings(tmp_path):
    runner = CliRunner()
    existing_path = tmp_path / "existing.odcs.yaml"
    existing = create_odcs(id="dbt-contract", name="Jaffle Shop")
    existing.schema_ = [
        create_schema_object(
            name="orders",
            description="Existing dbt orders",
            properties=[create_property(name="order_id", logical_type="integer")],
        ),
        create_schema_object(
            name="deprecated_model",
            properties=[create_property(name="id", logical_type="integer")],
        ),
    ]
    existing_path.write_text(existing.to_yaml(), encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "import",
            "dbt",
            "--source",
            "fixtures/dbt/import/manifest_jaffle_duckdb.json",
            "--model",
            "customers",
            "--merge",
            str(existing_path),
        ],
    )
    assert result.exit_code == 0, result.output
    parsed = yaml.safe_load(result.stdout)
    assert [s["name"] for s in parsed["schema"]] == ["orders", "customers"]
    assert parsed["schema"][0]["description"] == "Existing dbt orders"


def test_merge_glue_with_missing_old_table(monkeypatch):
    import boto3
    from moto import mock_aws

    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")

    existing = create_odcs(id="glue-contract")
    existing.servers = [create_server(name="production", server_type="glue", database="shop_glue")]
    existing.schema_ = [
        create_schema_object(
            name="orders",
            description="Glue orders",
            properties=[create_property(name="order_id", logical_type="string", physical_type="string")],
        ),
        create_schema_object(
            name="gone_glue_table",
            properties=[create_property(name="id", logical_type="string", physical_type="string")],
        ),
    ]

    with mock_aws():
        glue = boto3.client("glue")
        glue.create_database(DatabaseInput={"Name": "shop_glue", "LocationUri": "s3://bucket/shop"})
        glue.create_table(
            DatabaseName="shop_glue",
            TableInput={
                "Name": "orders",
                "StorageDescriptor": {
                    "Columns": [
                        {"Name": "order_id", "Type": "string"},
                        {"Name": "amount", "Type": "bigint"},
                    ]
                },
            },
        )
        glue.create_table(
            DatabaseName="shop_glue",
            TableInput={
                "Name": "customers",
                "StorageDescriptor": {"Columns": [{"Name": "customer_id", "Type": "int"}]},
            },
        )

        merged = DataContract.import_from_source("glue", glue_table=["customers"], merge=existing)

    assert [s.name for s in merged.schema_] == ["orders", "customers"]
    assert merged.schema_[0].description == "Glue orders"
    assert [p.name for p in merged.schema_[0].properties] == ["order_id", "amount"]


def test_merge_dbml_table_selective():
    existing = create_odcs(id="dbml-contract")
    existing.schema_ = [
        create_schema_object(
            name="orders",
            description="Preserved DBML orders",
            properties=[create_property(name="id", logical_type="integer", physical_type="integer")],
        )
    ]

    merged = DataContract.import_from_source(
        "dbml",
        "fixtures/dbml/import/dbml.txt",
        dbml_table=["line_items"],
        merge=existing,
    )

    assert [s.name for s in merged.schema_] == ["orders", "line_items"]
    assert merged.schema_[0].description == "Preserved DBML orders"
    assert len(merged.schema_[0].properties) > 1


def test_merge_odata_with_server_location_and_missing_resource():
    existing = create_odcs(id="odata-contract")
    existing.servers = [create_server(name="source", server_type="api", location="https://example.com/odata/")]
    existing.schema_ = [
        create_schema_object(
            name="Products",
            description="Existing OData products",
            properties=[create_property(name="Sku", logical_type="string")],
        ),
        create_schema_object(
            name="RemovedEntitySet",
            properties=[create_property(name="Id", logical_type="string")],
        ),
    ]

    merged = DataContract.import_from_source(
        "odata",
        odata_resource=["Orders"],
        odata_metadata_file="fixtures/odata/products.json",
        merge=existing,
    )

    assert [s.name for s in merged.schema_] == ["Products", "Orders"]
    assert merged.schema_[0].description == "Existing OData products"
    assert any(p.name == "Price" for p in merged.schema_[0].properties)


def test_merge_bigquery_api_with_optional_missing_table(monkeypatch, tmp_path):
    from google.api_core.exceptions import NotFound
    from google.cloud import bigquery

    existing = create_odcs(id="bq-contract")
    existing.servers = [create_server(name="bigquery", server_type="bigquery", project="my-proj", dataset="my_ds")]
    existing.schema_ = [
        create_schema_object(
            name="orders",
            description="Existing orders",
            properties=[create_property(name="id", logical_type="string", physical_type="STRING")],
        ),
        create_schema_object(
            name="gone_table",
            properties=[create_property(name="id", logical_type="string", physical_type="STRING")],
        ),
    ]

    def _api_table(table_id: str, cols: list[tuple[str, str]]):
        obj = MagicMock()
        obj.to_api_repr.return_value = {
            "tableReference": {"projectId": "my-proj", "datasetId": "my_ds", "tableId": table_id},
            "type": "TABLE",
            "schema": {"fields": [{"name": c, "type": t, "mode": "NULLABLE"} for c, t in cols]},
        }
        return obj

    client = MagicMock()

    def get_table(full_name: str):
        if full_name == "my-proj.my_ds.orders":
            return _api_table("orders", [("id", "STRING"), ("total", "INT64")])
        if full_name == "my-proj.my_ds.payments":
            return _api_table("payments", [("payment_id", "STRING")])
        raise NotFound(f"{full_name} not found")

    client.get_table.side_effect = get_table
    monkeypatch.setattr(bigquery, "Client", lambda project: client)

    merged = DataContract.import_from_source(
        "bigquery",
        bigquery_table=["payments"],
        merge=existing,
    )

    assert [s.name for s in merged.schema_] == ["orders", "payments"]
    assert merged.schema_[0].description == "Existing orders"
    assert [p.name for p in merged.schema_[0].properties] == ["id", "total"]


def test_merge_databricks_unity_api_with_optional_missing_table(monkeypatch):
    from databricks.sdk.service.catalog import ColumnInfo, TableInfo, TableType

    existing = create_odcs(id="uc-contract")
    existing.servers = [create_server(name="databricks", server_type="databricks", catalog="main", schema="sales")]
    existing.schema_ = [
        create_schema_object(
            name="orders",
            description="Unity orders",
            properties=[create_property(name="id", logical_type="integer", physical_type="int")],
        ),
        create_schema_object(
            name="dropped_uc_table",
            properties=[create_property(name="id", logical_type="integer", physical_type="int")],
        ),
    ]

    fake_tables = {
        "main.sales.orders": TableInfo(
            name="orders",
            catalog_name="main",
            schema_name="sales",
            table_type=TableType.MANAGED,
            columns=[
                ColumnInfo(name="id", type_text="int", nullable=False),
                ColumnInfo(name="amount", type_text="double", nullable=True),
            ],
        ),
        "main.sales.refunds": TableInfo(
            name="refunds",
            catalog_name="main",
            schema_name="sales",
            table_type=TableType.MANAGED,
            columns=[ColumnInfo(name="refund_id", type_text="string", nullable=False)],
        ),
    }

    class FakeTablesAPI:
        def get(self, full_name: str):
            if full_name not in fake_tables:
                raise RuntimeError("Table not found")
            return fake_tables[full_name]

    fake_ws = SimpleNamespace(tables=FakeTablesAPI())
    monkeypatch.setenv("DATACONTRACT_DATABRICKS_SERVER_HOSTNAME", "https://adb.example.com")
    monkeypatch.setenv("DATACONTRACT_DATABRICKS_TOKEN", "dapi-test")
    monkeypatch.setattr("datacontract.imports.unity_importer.WorkspaceClient", lambda **kwargs: fake_ws)

    merged = DataContract.import_from_source(
        "databricks",
        unity_table_full_name=["main.sales.refunds"],
        merge=existing,
    )

    assert [s.name for s in merged.schema_] == ["orders", "refunds"]
    assert merged.schema_[0].description == "Unity orders"
    assert [p.name for p in merged.schema_[0].properties] == ["id", "amount"]


def test_merge_postgres_all_existing_tables_disappeared_returns_empty_schema(monkeypatch, caplog):
    existing = _sample_existing_contract()

    def fake_import_postgres(**kwargs):
        raise DataContractException(
            type="schema",
            result="failed",
            name="no tables found",
            reason="No tables found",
            engine="datacontract-cli",
        )

    monkeypatch.setattr("datacontract.imports.postgres_importer.import_postgres_from_connector", fake_import_postgres)

    with caplog.at_level(logging.WARNING):
        merged = DataContract.import_from_source("postgres", merge=existing)

    assert merged.schema_ == []
    assert "orders" in caplog.text
    assert "deprecated_table" in caplog.text


def test_merge_clickhouse_case_sensitivity(monkeypatch, caplog):
    existing = create_odcs(id="ch-contract")
    existing.servers = [
        create_server(name="clickhouse", server_type="clickhouse", host="ch.internal", port=8123, database="shop")
    ]
    existing.schema_ = [
        create_schema_object(
            name="orders",
            description="Lowercase orders",
            properties=[create_property(name="id", logical_type="integer", physical_type="Int64")],
        ),
        create_schema_object(
            name="legacy",
            properties=[create_property(name="id", logical_type="integer", physical_type="Int64")],
        ),
    ]

    available = {
        "orders": create_schema_object(
            name="orders",
            properties=[
                create_property(name="id", logical_type="integer", physical_type="Int64"),
                create_property(name="total", logical_type="number", physical_type="Decimal(10, 2)"),
            ],
        ),
        "Orders": create_schema_object(
            name="Orders",
            properties=[create_property(name="OrderId", logical_type="string", physical_type="String")],
        ),
    }

    def fake_import_clickhouse(host, database, port=None, tables=None, config=None):
        assert host == "ch.internal"
        assert database == "shop"
        assert port == 8123
        odcs = create_odcs()
        odcs.schema_ = [available[t] for t in (tables or []) if t in available]
        return odcs

    monkeypatch.setattr("datacontract.imports.clickhouse_importer.import_clickhouse", fake_import_clickhouse)

    with caplog.at_level(logging.WARNING):
        merged = DataContract.import_from_source(
            "clickhouse",
            clickhouse_table=["Orders"],
            merge=existing,
        )

    assert [s.name for s in merged.schema_] == ["orders", "Orders"]
    assert merged.schema_[0].description == "Lowercase orders"
    assert [p.name for p in merged.schema_[0].properties] == ["id", "total"]
    assert [p.name for p in merged.schema_[1].properties] == ["OrderId"]
    assert "legacy" in caplog.text

    with pytest.raises(DataContractException) as exc_info:
        DataContract.import_from_source("clickhouse", clickhouse_table=["ORDERS"], merge=existing)
    assert "ORDERS" in exc_info.value.reason


def test_merge_bigquery_api_table_valued_functions(monkeypatch, caplog):
    from google.api_core.exceptions import NotFound
    from google.cloud import bigquery

    from datacontract.model.odcs import ARGUMENTS_PROPERTY, TABLE_VALUED_FUNCTION

    existing = create_odcs(id="bq-tvf-contract")
    existing.servers = [create_server(name="bigquery", server_type="bigquery", project="my-proj", dataset="my_ds")]
    existing.schema_ = [
        create_schema_object(
            name="orders",
            description="Orders table",
            properties=[create_property(name="id", logical_type="string", physical_type="STRING")],
        ),
        SchemaObject(
            name="active_orders",
            physicalName="active_orders",
            logicalType="object",
            physicalType=TABLE_VALUED_FUNCTION,
            description="Curated TVF description",
            quality=[DataQuality(type="library", metric="rowCount", mustBeGreaterThan=0)],
            customProperties=[
                CustomProperty(
                    property=ARGUMENTS_PROPERTY,
                    value=[{"name": "days", "logicalType": "integer", "physicalType": "INT64"}],
                ),
                CustomProperty(property="ownerNote", value="keep-me"),
            ],
            properties=[create_property(name="order_id", logical_type="string", physical_type="STRING")],
        ),
        SchemaObject(
            name="old_tvf",
            physicalName="old_tvf",
            logicalType="object",
            physicalType=TABLE_VALUED_FUNCTION,
            properties=[create_property(name="id", logical_type="string", physical_type="STRING")],
        ),
    ]

    def _api_table(table_id: str):
        obj = MagicMock()
        obj.to_api_repr.return_value = {
            "tableReference": {"projectId": "my-proj", "datasetId": "my_ds", "tableId": table_id},
            "type": "TABLE",
            "schema": {"fields": [{"name": "id", "type": "STRING", "mode": "REQUIRED"}]},
        }
        return obj

    def _api_routine(routine_id: str, arg_names: list[str], col_names: list[str]):
        obj = MagicMock()
        obj.to_api_repr.return_value = {
            "routineReference": {"projectId": "my-proj", "datasetId": "my_ds", "routineId": routine_id},
            "routineType": "TABLE_VALUED_FUNCTION",
            "arguments": [{"name": a, "dataType": {"typeKind": "INT64"}} for a in arg_names],
            "returnTableType": {"columns": [{"name": c, "type": {"typeKind": "STRING"}} for c in col_names]},
        }
        return obj

    client = MagicMock()
    client.get_table.side_effect = lambda name: _api_table("orders") if name.endswith(".orders") else None

    def get_routine(full_name: str):
        if full_name.endswith(".active_orders"):
            return _api_routine("active_orders", ["days", "region_id"], ["order_id", "status"])
        if full_name.endswith(".recent_orders"):
            return _api_routine("recent_orders", ["limit_rows"], ["order_id"])
        raise NotFound(f"{full_name} not found")

    client.get_routine.side_effect = get_routine
    monkeypatch.setattr(bigquery, "Client", lambda project: client)

    with caplog.at_level(logging.WARNING):
        merged = DataContract.import_from_source(
            "bigquery",
            bigquery_table_valued_function=["recent_orders"],
            merge=existing,
        )

    assert [s.name for s in merged.schema_] == ["orders", "active_orders", "recent_orders"]
    assert "old_tvf" in caplog.text

    active_orders = merged.schema_[1]
    assert active_orders.description == "Curated TVF description"
    assert active_orders.quality[0].metric == "rowCount"
    assert [p.name for p in active_orders.properties] == ["order_id", "status"]
    cp_by_key = {cp.property: cp.value for cp in active_orders.customProperties}
    assert cp_by_key["ownerNote"] == "keep-me"
    assert [a["name"] for a in cp_by_key[ARGUMENTS_PROPERTY]] == ["days", "region_id"]


def test_merge_protobuf_additive_refreshes_proto_field_number():
    existing = create_odcs(id="proto-contract")
    existing.schema_ = [
        create_schema_object(
            name="UnrelatedModel",
            description="Keep unrelated model",
            properties=[create_property(name="x", logical_type="string")],
        ),
        create_schema_object(
            name="Product",
            description="Curated Product description",
            tags=["catalog"],
            properties=[
                create_property(
                    name="id",
                    logical_type="string",
                    description="Primary product ID",
                    tags=["pk"],
                    custom_properties={"protoFieldNumber": 99, "authorTag": "keep"},
                )
            ],
        ),
    ]

    merged = DataContract.import_from_source(
        "protobuf",
        "fixtures/protobuf/data/sample_data.proto3.data",
        merge=existing,
    )

    assert [s.name for s in merged.schema_] == ["UnrelatedModel", "Product", "Review"]
    product = merged.schema_[1]
    assert product.description == "Curated Product description"
    assert product.tags == ["catalog"]
    id_prop = product.properties[0]
    assert id_prop.description == "Primary product ID"
    assert id_prop.tags == ["pk"]
    cp_by_key = {cp.property: cp.value for cp in id_prop.customProperties}
    assert cp_by_key["protoFieldNumber"] == 1
    assert cp_by_key["authorTag"] == "keep"


def test_merge_openapi_cli_additive(tmp_path):
    runner = CliRunner()
    contract_path = tmp_path / "api_contract.odcs.yaml"
    out_path = tmp_path / "merged_api_contract.odcs.yaml"

    existing = create_odcs(id="api-contract", name="API Contract")
    existing.schema_ = [
        create_schema_object(
            name="existing_endpoint",
            description="Existing endpoint",
            properties=[create_property(name="id", logical_type="string")],
        )
    ]
    contract_path.write_text(existing.to_yaml(), encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "import",
            "openapi",
            "--source",
            "fixtures/import/openapi/orders.yaml",
            "--operation",
            "listOrders",
            "--merge",
            str(contract_path),
            "--output",
            str(out_path),
        ],
    )
    assert result.exit_code == 0, result.output
    merged = yaml.safe_load(out_path.read_text(encoding="utf-8"))
    assert merged["id"] == "api-contract"
    assert merged["schema"][0]["name"] == "existing_endpoint"
    assert len(merged["schema"]) == 2


def test_merge_databricks_unity_without_servers_infers_prefix_and_fails_on_missing_requested(monkeypatch):
    from databricks.sdk.service.catalog import ColumnInfo, TableInfo, TableType

    existing = create_odcs(id="uc-no-servers")
    existing.schema_ = [
        create_schema_object(
            name="orders",
            description="Orders without servers",
            properties=[create_property(name="id", logical_type="integer", physical_type="int")],
        )
    ]

    fake_tables = {
        "main.sales.orders": TableInfo(
            name="orders",
            catalog_name="main",
            schema_name="sales",
            table_type=TableType.MANAGED,
            columns=[ColumnInfo(name="id", type_text="int", nullable=False)],
        ),
        "main.sales.refunds": TableInfo(
            name="refunds",
            catalog_name="main",
            schema_name="sales",
            table_type=TableType.MANAGED,
            columns=[ColumnInfo(name="refund_id", type_text="string", nullable=False)],
        ),
    }

    class FakeTablesAPI:
        def get(self, full_name: str):
            if full_name not in fake_tables:
                raise RuntimeError("Table not found")
            return fake_tables[full_name]

    fake_ws = SimpleNamespace(tables=FakeTablesAPI())
    monkeypatch.setenv("DATACONTRACT_DATABRICKS_SERVER_HOSTNAME", "https://adb.example.com")
    monkeypatch.setenv("DATACONTRACT_DATABRICKS_TOKEN", "dapi-test")
    monkeypatch.setattr("datacontract.imports.unity_importer.WorkspaceClient", lambda **kwargs: fake_ws)

    merged = DataContract.import_from_source(
        "databricks",
        unity_table_full_name=["main.sales.refunds"],
        merge=existing,
    )
    assert [s.name for s in merged.schema_] == ["orders", "refunds"]
    assert merged.schema_[0].description == "Orders without servers"
    assert merged.servers and merged.servers[0].type == "databricks"

    with pytest.raises(DataContractException):
        DataContract.import_from_source(
            "databricks",
            unity_table_full_name=["main.sales.does_not_exist"],
            merge=existing,
        )


def test_merge_postgresql_synonym_and_multi_server_preservation():
    existing = create_odcs(id="multi-server-contract")
    existing.servers = [
        Server(
            server="staging",
            type="postgresql",
            host="pg-stage.internal",
            port=5433,
            database="stage_db",
            schema="analytics",
        ),
        Server(
            server="production",
            type="postgres",
            host="pg-prod.internal",
            port=5432,
            database="prod_db",
            schema="public",
        ),
    ]
    existing.schema_ = [
        create_schema_object(
            name="orders",
            properties=[create_property(name="order_id", logical_type="string")],
        )
    ]

    plan = prepare_merge_import("postgres", source=None, kwargs={}, merge=existing)
    assert plan.source == "pg-stage.internal"
    assert plan.kwargs["port"] == 5433
    assert plan.kwargs["database"] == "stage_db"
    assert plan.kwargs["schema"] == "analytics"

    imported = create_odcs()
    imported.servers = [create_server(name="postgres", server_type="postgres", host="pg-stage.internal")]
    imported.schema_ = [
        create_schema_object(name="orders", properties=[create_property(name="order_id", logical_type="string")])
    ]
    merged = merge_data_contracts(plan, imported)
    assert [(s.server, s.type, s.host) for s in merged.servers] == [
        ("staging", "postgresql", "pg-stage.internal"),
        ("production", "postgres", "pg-prod.internal"),
    ]
