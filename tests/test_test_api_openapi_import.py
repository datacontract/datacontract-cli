"""`datacontract test` against a GET or POST endpoint, with the contract imported from its OpenAPI document."""

import json

import pytest

from datacontract.data_contract import DataContract

ORDERS = "fixtures/import/openapi/orders.yaml"

ORDER_YAML = """\
order_id: ORD-1001
order_timestamp: 2024-01-01T10:00:00Z
status: shipped
total: null
customer:
  customer_id: C-1
  email: jane@example.com
items:
  - sku: SKU-1
    quantity: 2
"""

ORDERS_JSON = [
    {
        "order_id": f"ORD-100{n}",
        "order_timestamp": f"2024-01-0{n}T10:00:00Z",
        "status": status,
        "total": total,
        "customer": {"customer_id": f"C-{n}", "email": f"c{n}@example.com"},
        "items": [{"sku": f"SKU-{n}", "quantity": n}],
    }
    for n, status, total in [(1, "placed", 12.5), (2, "delivered", None)]
]
# optional properties may be absent from every record
ORDERS_JSON_MINIMAL = [
    {"order_id": "ORD-1003", "order_timestamp": "2024-01-03T10:00:00Z", "status": "placed"},
]


def contract_for(api, operation):
    """The imported contract, its production server pointed at the local API."""
    contract = DataContract.import_from_source("openapi", ORDERS, openapi_operation=operation)
    server = contract.servers[0]
    server.location = server.location.replace("https://eu.api.example.com", api.url)
    return DataContract(data_contract=contract)


def test_yaml_response(api):
    api.body = ORDER_YAML
    api.content_type = "application/yaml; charset=utf-8"

    run = contract_for(api, "getOrder").test()

    assert run.result == "passed", run.pretty()
    # the path parameter defaults to its example
    assert api.paths == ["/v1/orders/ORD-1001"]


def test_yaml_response_with_aliases_is_rejected(api):
    api.body = ORDER_YAML.replace("order_id: ORD-1001", "order_id: &order_id ORD-1001").replace(
        "customer_id: C-1", "customer_id: *order_id"
    )
    api.content_type = "application/yaml"

    run = contract_for(api, "getOrder").test()

    assert run.result == "error"
    assert "YAML aliases are not supported" in run.pretty()


def test_yaml_response_violates_the_contract(api):
    api.body = ORDER_YAML.replace("status: shipped", "status: lost").replace("order_id: ORD-1001\n", "")
    api.content_type = "application/x-yaml"

    run = contract_for(api, "getOrder").test()

    assert run.result == "failed"
    failed = {check.key for check in run.checks if check.result == "failed"}
    assert {"getOrder__order_id__field_is_present", "getOrder__status__field_enum"} <= failed


def test_yaml_stream_holds_one_record_per_document(api):
    api.body = "\n---\n".join(json.dumps(order) for order in ORDERS_JSON)
    api.content_type = "text/yaml"

    run = contract_for(api, "listOrders").test()

    assert run.result == "passed", run.pretty()


def test_json_response(api, monkeypatch):
    api.body = json.dumps(ORDERS_JSON)
    monkeypatch.setenv("limit", "2")

    run = contract_for(api, "listOrders").test()

    assert run.result == "passed", run.pretty()
    # the required query parameter is a variable, set in the environment
    assert api.paths == ["/v1/orders?limit=2"]


@pytest.mark.parametrize("content_type", ["application/json", "application/yaml"])
def test_optional_properties_absent_from_every_record(api, content_type):
    api.body = json.dumps(ORDERS_JSON_MINIMAL)
    api.content_type = content_type

    run = contract_for(api, "listOrders").test()

    assert run.result == "passed", run.pretty()


def test_json_response_violates_the_contract(api):
    api.body = json.dumps([*ORDERS_JSON, {**ORDERS_JSON[0], "order_id": "1003", "status": "lost"}])

    run = contract_for(api, "listOrders").test()

    assert run.result == "failed"
    failed = {check.key for check in run.checks if check.result == "failed"}
    assert {"listOrders__order_id__field_regex", "listOrders__status__field_enum"} <= failed
