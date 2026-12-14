import yaml
from typer.testing import CliRunner

from datacontract.cli import app
from datacontract.data_contract import DataContract
from datacontract.export.protobuf_exporter import to_protobuf

# logging.basicConfig(level=logging.DEBUG, force=True)

protobuf_file_path = "fixtures/protobuf/data/sample_data.proto3.data"
nested_imports_c_proto = "fixtures/protobuf/nested_imports/C.proto"
nested_imports_subdirs_main = "fixtures/protobuf/nested_imports_subdirs/main.proto"


def test_cli():
    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "import",
            "protobuf",
            "--source",
            protobuf_file_path,
        ],
    )
    assert result.exit_code == 0


def test_import_protobuf():
    result = DataContract.import_from_source("protobuf", protobuf_file_path)

    with open("fixtures/protobuf/expected/sample_data.odcs.yaml") as file:
        expected = file.read()

    print("Result", result.to_yaml())
    assert yaml.safe_load(result.to_yaml()) == yaml.safe_load(expected)


def test_import_protobuf_nested_imports():
    """
    Test transitive imports: C.proto imports A.proto which imports B.proto.
    C.proto -> A.proto -> B.proto

    This tests that when importing C.proto, the importer correctly resolves
    the transitive dependency on B.proto through A.proto.

    See: https://github.com/datacontract/datacontract-cli/issues/943
    """
    result = DataContract.import_from_source("protobuf", nested_imports_c_proto)

    with open("fixtures/protobuf/expected/nested_imports.odcs.yaml") as file:
        expected = file.read()

    print("Result", result.to_yaml())
    assert yaml.safe_load(result.to_yaml()) == yaml.safe_load(expected)


def test_import_protobuf_nested_imports_subdirs():
    """
    Test transitive imports across subdirectories:
    main.proto imports models/person.proto which imports common/address.proto.
    main.proto -> models/person.proto -> common/address.proto

    This tests that when importing main.proto, the importer correctly resolves
    the transitive dependency on common/address.proto through models/person.proto.

    See: https://github.com/datacontract/datacontract-cli/issues/943
    """
    result = DataContract.import_from_source("protobuf", nested_imports_subdirs_main)

    with open("fixtures/protobuf/expected/nested_imports_subdirs.odcs.yaml") as file:
        expected = file.read()

    print("Result", result.to_yaml())
    assert yaml.safe_load(result.to_yaml()) == yaml.safe_load(expected)


def test_import_then_export_keeps_protobuf_field_numbers(tmp_path):
    proto = tmp_path / "quotes.proto"
    proto.write_text(
        """syntax = "proto3";

message Quote {
  string quote_id = 1;
  Leg leg = 5;
  repeated Leg legs = 9;
}

message Leg {
  int32 leg_id = 3;
  double rate = 7;
}
"""
    )

    odcs = DataContract.import_from_source("protobuf", str(proto))
    result = to_protobuf(odcs)

    assert "quote_id = 1;" in result
    assert "Leg leg = 5;" in result
    assert "legs = 9;" in result
    assert "leg_id = 3;" in result
    assert "rate = 7;" in result


def _import_proto(path, content):
    path.write_text('syntax = "proto3";\n' + content)
    return {schema.name: schema for schema in DataContract.import_from_source("protobuf", str(path)).schema_}


def _field_number(prop):
    return next((cp.value for cp in prop.customProperties or [] if cp.property == "protoFieldNumber"), None)


def test_import_protobuf_map_fields(tmp_path):
    schemas = _import_proto(
        tmp_path / "order.proto",
        """
enum Status { NEW = 0; SENT = 1; }
message Item { string sku = 1; }
message Order {
  string id = 1;
  map<string, int32> counts = 2;
  map<int64, Item> items = 3;
  map<string, Status> states = 4;
}
""",
    )

    _, counts, items, states = schemas["Order"].properties
    assert [prop.logicalType for prop in (counts, items, states)] == ["map", "map", "map"]
    assert [_field_number(prop) for prop in (counts, items, states)] == [2, 3, 4]
    assert (counts.map.key.logicalType, counts.map.value.logicalType) == ("string", "integer")
    assert (items.map.key.logicalType, items.map.value.logicalType) == ("integer", "object")
    assert [prop.name for prop in items.map.value.properties] == ["sku"]
    assert [entry.value for entry in states.map.value.enum] == ["NEW", "SENT"]
    for side in (counts.map.key, counts.map.value, items.map.value, states.map.value):
        assert _field_number(side) is None
        assert side.required is None


def test_import_protobuf_recursive_messages(tmp_path, caplog):
    schemas = _import_proto(
        tmp_path / "tree.proto",
        """
message Node { string id = 1; repeated Node children = 2; map<string, Node> links = 3; Edge edge = 4; }
message Edge { double weight = 1; Node target = 2; }
message Pair { Edge left = 1; Edge right = 2; }
""",
    )

    _, children, links, edge = schemas["Node"].properties
    assert children.items.logicalType == "object"
    assert children.items.properties is None
    assert links.map.value.properties is None
    # The other message is read in full, and only the way back to Node ends
    weight, target = edge.properties
    assert weight.logicalType == "number"
    assert target.properties is None
    assert "Message Node contains itself" in caplog.text
    # Using a message twice side by side is not a recursion
    left, right = schemas["Pair"].properties
    assert [prop.name for prop in left.properties] == [prop.name for prop in right.properties] == ["weight", "target"]


def test_import_protobuf_public_import(tmp_path):
    (tmp_path / "money.proto").write_text('syntax = "proto3";\nmessage Money { string currency = 1; }\n')
    (tmp_path / "common.proto").write_text('syntax = "proto3";\nimport public "money.proto";\n')

    schemas = _import_proto(tmp_path / "order.proto", 'import "common.proto";\nmessage Order { Money total = 1; }\n')

    total = schemas["Order"].properties[0]
    assert total.logicalType == "object"
    assert [prop.name for prop in total.properties] == ["currency"]
