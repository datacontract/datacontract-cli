import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import yaml
from google.cloud import bigquery
from typer.testing import CliRunner

from datacontract.cli import app
from datacontract.data_contract import DataContract
from datacontract.imports.bigquery_importer import import_bigquery_from_api, import_bigquery_from_json

# logging.basicConfig(level=logging.DEBUG, force=True)


def test_cli():
    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "import",
            "bigquery",
            "--source",
            "fixtures/bigquery/import/complete_table_schema.json",
        ],
    )
    assert result.exit_code == 0


def test_import_bigquery_schema():
    result = DataContract.import_from_source("bigquery", "fixtures/bigquery/import/complete_table_schema.json")

    print("Result:\n", result.to_yaml())
    with open("fixtures/bigquery/import/datacontract.yaml") as file:
        expected = file.read()
    assert yaml.safe_load(result.to_yaml()) == yaml.safe_load(expected)


def test_import_multiple_bigquery_schemas_with_different_types():
    # Import multiple BigQuery schemas and combine them
    result = DataContract.import_from_source("bigquery", "fixtures/bigquery/import/multi_import_table.json")

    # Import additional schemas and append to the result
    for source in [
        "fixtures/bigquery/import/multi_import_external_table.json",
        "fixtures/bigquery/import/multi_import_snapshot.json",
        "fixtures/bigquery/import/multi_import_view.json",
        "fixtures/bigquery/import/multi_import_materialized_view.json",
        "fixtures/bigquery/import/multi_import_table_valued_function.json",
    ]:
        additional = import_bigquery_from_json(source)
        result.schema_.extend(additional.schema_)

    print("Result:\n", result.to_yaml())
    with open("fixtures/bigquery/import/datacontract_multi_import.yaml") as file:
        expected = file.read()
    assert yaml.safe_load(result.to_yaml()) == yaml.safe_load(expected)


def _routine(**changes):
    routine = {
        "routineReference": {"projectId": "p", "datasetId": "d", "routineId": "fn"},
        "routineType": "TABLE_VALUED_FUNCTION",
        "description": "A table function",
        "arguments": [
            {"name": "start_ts", "dataType": {"typeKind": "TIMESTAMP"}},
            {"name": "ids", "dataType": {"typeKind": "ARRAY", "arrayElementType": {"typeKind": "STRING"}}},
        ],
        "returnTableType": {"columns": [{"name": "id", "type": {"typeKind": "STRING"}}]},
    }
    return routine | changes


def _client(monkeypatch, routine):
    client = MagicMock()
    client.get_routine.return_value.to_api_repr.return_value = routine
    monkeypatch.setattr(bigquery, "Client", lambda project: client)
    return client


def test_import_bigquery_table_valued_function_from_api(monkeypatch):
    client = _client(monkeypatch, _routine())

    result = import_bigquery_from_api(None, "p", "d", ["fn"])

    client.list_tables.assert_not_called()
    client.query.assert_not_called()
    schema = result.schema_[0]
    assert (schema.name, schema.physicalType, schema.properties[0].name) == ("fn", "table_valued_function", "id")
    assert schema.customProperties[0].value == [
        {"name": "start_ts", "logicalType": "timestamp", "physicalType": "TIMESTAMP"},
        {"name": "ids", "logicalType": "array", "physicalType": "ARRAY<STRING>"},
    ]


def test_import_bigquery_table_valued_function_without_returns_table_infers_the_columns(monkeypatch):
    client = _client(monkeypatch, _routine(returnTableType={}))
    client.query.return_value.schema = [bigquery.SchemaField("id", "STRING"), bigquery.SchemaField("n", "INTEGER")]

    result = import_bigquery_from_api(None, "p", "d", ["fn"])

    query = client.query.call_args.args[0]
    assert query == "SELECT * FROM `p.d.fn`(CAST(NULL AS TIMESTAMP), CAST(NULL AS ARRAY<STRING>))"
    assert client.query.call_args.kwargs["job_config"].dry_run is True
    assert [(p.name, p.logicalType) for p in result.schema_[0].properties] == [("id", "string"), ("n", "integer")]


def test_import_bigquery_table_valued_function_with_any_type_argument_and_no_returns_table_has_no_columns(
    monkeypatch,
):
    client = _client(monkeypatch, _routine(returnTableType={}, arguments=[{"name": "x", "argumentKind": "ANY_TYPE"}]))

    result = import_bigquery_from_api(None, "p", "d", ["fn"])

    client.query.assert_not_called()
    assert not result.schema_[0].properties
    assert result.schema_[0].customProperties[0].value == [{"name": "x", "physicalType": "ANY TYPE"}]


def test_import_bigquery_table_valued_function_json_without_returns_table_warns(tmp_path, caplog):
    source = tmp_path / "fn.json"
    source.write_text(json.dumps(_routine(returnTableType={})))

    result = import_bigquery_from_json(str(source))

    assert not result.schema_[0].properties
    assert "fn has no RETURNS TABLE, so its columns can't be read from the JSON file" in caplog.text


def _list_dataset(client):
    client.list_routines.return_value = [
        SimpleNamespace(routine_id="fn", type_="TABLE_VALUED_FUNCTION"),
        SimpleNamespace(routine_id="udf", type_="SCALAR_FUNCTION"),
        SimpleNamespace(routine_id="other", type_="TABLE_VALUED_FUNCTION"),
    ]
    client.list_tables.return_value = [SimpleNamespace(table_id="orders")]
    client.get_table.return_value.to_api_repr.return_value = {"tableReference": {"tableId": "orders"}}


def test_import_bigquery_include_table_valued_functions_adds_them_to_all_tables(monkeypatch):
    client = _client(monkeypatch, _routine())
    _list_dataset(client)

    result = import_bigquery_from_api(None, "p", "d", include_table_valued_functions=True)

    assert result.schema_[0].name == "orders"
    assert [call.args[0] for call in client.get_routine.call_args_list] == ["p.d.fn", "p.d.other"]


def test_import_bigquery_table_valued_function_and_include_table_valued_functions_are_exclusive():
    result = CliRunner().invoke(
        app,
        [
            "import",
            "bigquery",
            "--project",
            "p",
            "--dataset",
            "d",
            "--table-valued-function",
            "fn",
            "--include-table-valued-functions",
        ],
    )

    assert result.exit_code == 2
    assert "not both" in result.output
