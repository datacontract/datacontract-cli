import json
import logging

from typer.testing import CliRunner

from datacontract.cli import app
from datacontract.data_contract import DataContract
from datacontract.export.bigquery_exporter import to_bigquery_json, to_bigquery_schema
from datacontract.export.exporter import ExportFormat
from datacontract.imports.bigquery_importer import import_bigquery_from_json

# logging.basicConfig(level=logging.DEBUG, force=True)


def test_cli():
    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "export",
            "bigquery",
            "fixtures/bigquery/export/datacontract.odcs.yaml",
            "--server",
            "bigquery",
        ],
    )
    assert result.exit_code == 0


def test_exports_bigquery_schema():
    data_contract_file: str = "fixtures/bigquery/export/datacontract.odcs.yaml"
    with open(data_contract_file) as file:
        file_content = file.read()
    data_contract = DataContract(data_contract_str=file_content, server="bigquery")
    assert data_contract.lint().has_passed()
    result = data_contract.export(ExportFormat.bigquery)

    print("Result:\n", result)
    with open("fixtures/bigquery/export/bq_table_schema.json") as file:
        expected = file.read()
    assert json.loads(result) == json.loads(expected)


def test_exports_bigquery_table_valued_function_as_a_routine():
    odcs = import_bigquery_from_json("fixtures/bigquery/import/multi_import_table_valued_function.json")

    result = to_bigquery_schema(odcs.schema_[0], odcs.servers[0])

    assert result == {
        "routineReference": {
            "projectId": "bigquery-test-423213",
            "datasetId": "test_dataset",
            "routineId": "BQ_Table_Function",
        },
        "routineType": "TABLE_VALUED_FUNCTION",
        "language": "SQL",
        "description": "This is a test table",
        "arguments": [
            {"name": "start_ts", "dataType": {"typeKind": "TIMESTAMP"}},
            {"name": "ids", "dataType": {"typeKind": "ARRAY", "arrayElementType": {"typeKind": "STRING"}}},
            {"name": "anything", "argumentKind": "ANY_TYPE"},
        ],
        "returnTableType": {
            "columns": [
                {"name": "id", "type": {"typeKind": "STRING"}},
                {"name": "created", "type": {"typeKind": "TIMESTAMP"}},
                {"name": "tags", "type": {"typeKind": "ARRAY", "arrayElementType": {"typeKind": "STRING"}}},
                {
                    "name": "address",
                    "type": {
                        "typeKind": "STRUCT",
                        "structType": {
                            "fields": [
                                {"name": "city", "type": {"typeKind": "STRING"}},
                                {
                                    "name": "zip_codes",
                                    "type": {"typeKind": "ARRAY", "arrayElementType": {"typeKind": "INT64"}},
                                },
                            ]
                        },
                    },
                },
            ]
        },
        "definitionBody": "<TODO: function body>",
    }


def test_exported_bigquery_table_valued_function_imports_to_the_same_schema(tmp_path):
    odcs = import_bigquery_from_json("fixtures/bigquery/import/multi_import_table_valued_function.json")
    exported = tmp_path / "routine.json"
    exported.write_text(to_bigquery_json(odcs.schema_[0].name, odcs.schema_[0], odcs.servers[0]))

    reimported = import_bigquery_from_json(str(exported))

    assert reimported.schema_ == odcs.schema_


def test_exports_bigquery_table_valued_function_warns_to_replace_the_todo(caplog):
    odcs = import_bigquery_from_json("fixtures/bigquery/import/multi_import_table_valued_function.json")

    with caplog.at_level(logging.WARNING):
        to_bigquery_schema(odcs.schema_[0], odcs.servers[0])

    assert "Please replace the TODO definitionBody" in caplog.text
