import json
import os
from unittest.mock import patch

import pytest
import requests
import responses
from fastapi.testclient import TestClient

from datacontract.api import ALLOW_LOCAL_FILES_ENV, ALLOW_PRIVATE_NETWORK_ENV, API_KEY_ENV, app
from datacontract.imports import dcs_importer
from datacontract.lint.resolve import clear_definition_cache
from datacontract.model.exceptions import DataContractException
from tests.dcs_deprecation import DCS_DEPRECATION


@pytest.fixture(autouse=True)
def _isolated_cache():
    # the resolver caches definitions by URL across the process
    clear_definition_cache()
    yield
    clear_definition_cache()


API_KEY = "test-api-key"


@pytest.fixture(autouse=True)
def _api_key(monkeypatch):
    monkeypatch.setenv(API_KEY_ENV, API_KEY)


client = TestClient(app, headers={"x-api-key": API_KEY})


def test_lint():
    with open("fixtures/lint/valid_datacontract.yaml", "r") as f:
        data_contract_str = f.read()

    response = client.post(
        url="/lint",
        json=data_contract_str,
    )
    assert response.status_code == 200
    print(response.json())
    assert response.json()["result"] == "warning"
    assert [(check["name"], check["result"]) for check in response.json()["checks"]] == [
        ("Data contract is syntactically valid", "passed"),
        (DCS_DEPRECATION, "warning"),
    ]


def test_export_jsonschema_dcs():
    with open("fixtures/local-json/datacontract.yaml", "r", encoding="utf-8") as f:
        data_contract_str = f.read()
    response = client.post(
        url="/export?format=jsonschema",
        json=data_contract_str,
    )
    assert response.status_code == 200
    print(response.text)
    with open("fixtures/local-json/datacontract.json") as file:
        expected_json_schema = file.read()
    print(expected_json_schema)
    assert response.text == expected_json_schema


def test_changelog():
    with open("fixtures/changelog/integration/changelog_integration_v1.yaml", "r") as f:
        v1 = f.read()
    with open("fixtures/changelog/integration/changelog_integration_v2.yaml", "r") as f:
        v2 = f.read()
    response = client.post(url="/changelog", json={"v1": v1, "v2": v2})
    assert response.status_code == 200
    data = response.json()
    assert "summary" in data
    assert "entries" in data
    assert len(data["entries"]) > 0
    assert len(data["summary"]) > 0
    entry = data["entries"][0]
    assert "path" in entry
    assert entry["type"] in ("added", "removed", "updated")
    assert "old_value" in entry
    assert "new_value" in entry


def test_changelog_invalid_yaml():
    invalid_yaml = "invalid: yaml: content: ["
    response = client.post(url="/changelog", json={"v1": invalid_yaml, "v2": "valid: yaml"})
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail.startswith("Data Contract Validation Failure:")
    assert "Cannot parse YAML" in detail


def test_breaking():
    with open("fixtures/changelog/integration/changelog_integration_v1.yaml", "r") as f:
        v1 = f.read()
    with open("fixtures/changelog/integration/changelog_integration_v2.yaml", "r") as f:
        v2 = f.read()
    response = client.post(url="/breaking", json={"v1": v1, "v2": v2})
    assert response.status_code == 200
    data = response.json()
    assert "v1" not in data
    assert "v2" not in data
    assert data["is_breaking"] is True
    assert data["perspective"] == "consumer"
    assert "summary" in data
    assert "entries" in data
    assert data["entries"][0]["level"] in ("info", "warning", "error")
    assert "message" in data["entries"][0]


def test_breaking_from_the_producer_perspective():
    with open("fixtures/changelog/breaking/warning_only_v1.yaml", "r") as f:
        v1 = f.read()
    with open("fixtures/changelog/breaking/warning_only_v2.yaml", "r") as f:
        v2 = f.read()
    assert client.post(url="/breaking", json={"v1": v1, "v2": v2}).json()["is_breaking"] is False
    response = client.post(url="/breaking", params={"perspective": "producer"}, json={"v1": v1, "v2": v2})
    assert response.status_code == 200
    assert response.json()["perspective"] == "producer"
    assert response.json()["is_breaking"] is True


def test_breaking_invalid_yaml():
    response = client.post(url="/breaking", json={"v1": "invalid: yaml: [", "v2": "valid: yaml"})
    assert response.status_code == 422


def test_changelog_invalid_data_contract():
    invalid_contract = """
    apiVersion: '1.0'
    servers:
      - type: invalid_type
    """
    response = client.post(url="/changelog", json={"v1": invalid_contract, "v2": "valid: yaml"})
    assert response.status_code == 422
    assert "Invalid data contract" in response.json()["detail"]


def _valid_contract_yaml():
    with open("fixtures/changelog/integration/changelog_integration_v1.yaml", "r") as f:
        return f.read()


def test_changelog_pydantic_validation_error_returns_422():
    import pydantic

    class _StrictModel(pydantic.BaseModel):
        required_int: int

    try:
        _StrictModel(required_int="not-an-int")
    except pydantic.ValidationError as exc:
        validation_error = exc

    with patch("datacontract.api.DataContract") as mock_dc:
        mock_dc.side_effect = validation_error
        response = client.post(url="/changelog", json={"v1": _valid_contract_yaml(), "v2": _valid_contract_yaml()})
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail.startswith("Invalid data contract:")
    assert "required_int" in detail


def test_changelog_data_contract_exception_returns_422():
    with patch("datacontract.api.DataContract") as mock_dc:
        mock_dc.side_effect = DataContractException(type="test", name="test", reason="something went wrong")
        response = client.post(url="/changelog", json={"v1": _valid_contract_yaml(), "v2": _valid_contract_yaml()})
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail.startswith("Data Contract Validation Failure:")
    assert "something went wrong" in detail


# ---------------------------------------------------------------------------
# A posted contract may reference an authoritativeDefinition by URL. The server
# only resolves it against the configured Entropy Data host: any other host is
# refused without contacting it, and what a lookup answered is an observation of
# the server's network, so it must not be echoed back to whoever posted the
# contract.
# ---------------------------------------------------------------------------


def _contract_referencing(url: str) -> str:
    return f"""
apiVersion: v3.0.2
kind: DataContract
id: definition-ref
version: 1.0.0
status: draft
schema:
  - name: t
    properties:
      - name: c
        authoritativeDefinitions:
          - type: definition
            url: {url}
"""


@responses.activate
def test_changelog_does_not_contact_a_host_the_contract_names():
    internal_url = "http://internal.example.com:8080/admin/definitions/c"
    responses.add(responses.GET, internal_url, status=401)

    contract = _contract_referencing(internal_url)
    response = client.post(url="/changelog", json={"v1": contract, "v2": contract})

    assert response.status_code == 422
    assert response.json()["detail"] == f"Could not resolve authoritative definition '{internal_url}'."
    assert len(responses.calls) == 0


@responses.activate
def test_breaking_does_not_contact_a_host_the_contract_names():
    internal_url = "http://internal.example.com:8080/admin/definitions/c"
    responses.add(responses.GET, internal_url, status=418, body="I am a teapot on the internal net")

    contract = _contract_referencing(internal_url)
    response = client.post(url="/breaking", json={"v1": contract, "v2": contract})

    assert response.status_code == 422
    assert response.json()["detail"] == f"Could not resolve authoritative definition '{internal_url}'."
    assert len(responses.calls) == 0


@responses.activate
def test_lint_resolves_a_definition_on_the_configured_host(monkeypatch):
    monkeypatch.setenv("ENTROPY_DATA_HOST", "https://entropy.example.com")
    responses.add(
        responses.GET,
        "https://entropy.example.com/definitions/c",
        json={"name": "c", "logicalType": "string"},
        status=200,
    )

    response = client.post(url="/lint", json=_contract_referencing("/definitions/c"))

    assert response.status_code == 200
    assert response.json()["result"] == "passed"
    assert len(responses.calls) == 1


def test_export_refuses_a_local_file_reference():
    response = client.post(url="/export?format=odcs", json=_contract_referencing("../etc/definitions.yaml"))

    assert response.status_code == 422
    assert response.json()["detail"] == "Could not resolve authoritative definition '../etc/definitions.yaml'."


def test_lint_data_contract_exception_returns_422():
    with patch("datacontract.api.DataContract") as mock_dc:
        mock_dc.side_effect = DataContractException(type="test", name="test", reason="something went wrong")
        response = client.post(url="/lint", json=_valid_contract_yaml())
    assert response.status_code == 422
    assert response.json()["detail"].startswith("Data Contract Validation Failure:")


def test_test_data_contract_exception_returns_422():
    with patch("datacontract.api.DataContract") as mock_dc:
        mock_dc.side_effect = DataContractException(type="test", name="test", reason="something went wrong")
        response = client.post(url="/test", json=_valid_contract_yaml())
    assert response.status_code == 422
    assert response.json()["detail"].startswith("Data Contract Validation Failure:")


@responses.activate
def test_export_does_not_contact_a_host_the_contract_names():
    internal_url = "http://internal.example.com:8080/admin/definitions/c"
    responses.add(responses.GET, internal_url, body=requests.exceptions.ConnectionError("connection refused"))

    response = client.post(url="/export?format=odcs", json=_contract_referencing(internal_url))

    assert response.status_code == 422
    assert response.json()["detail"] == f"Could not resolve authoritative definition '{internal_url}'."
    assert len(responses.calls) == 0


@responses.activate
def test_lint_does_not_echo_what_the_configured_host_answered(monkeypatch):
    monkeypatch.setenv("ENTROPY_DATA_HOST", "https://entropy.example.com")
    responses.add(responses.GET, "https://entropy.example.com/definitions/c", status=401, body="proxy 10.0.0.5 said no")

    response = client.post(url="/lint", json=_contract_referencing("/definitions/c"))

    assert response.status_code == 422
    assert response.json()["detail"] == "Could not resolve authoritative definition '/definitions/c'."


@responses.activate
def test_test_resolves_definitions_against_the_environment_host_not_the_header_host(clean_platform_env):
    internal_url = "http://internal.example.com:8080/admin/definitions/c"
    responses.add(responses.GET, internal_url, status=200, body="<html>internal admin page</html>")

    response = client.post(
        url="/test",
        json=_contract_referencing(internal_url),
        headers={"entropy-data-host": "http://internal.example.com:8080"},
    )

    assert response.status_code == 422
    assert response.json()["detail"] == f"Could not resolve authoritative definition '{internal_url}'."
    assert len(responses.calls) == 0


@responses.activate
def test_test_resolves_a_definition_with_the_request_api_key(clean_platform_env):
    clean_platform_env.setenv("ENTROPY_DATA_HOST", "https://entropy.example.com")
    responses.add(responses.GET, "https://entropy.example.com/definitions/c", json={"name": "c"}, status=200)

    response = client.post(
        url="/test", json=_contract_referencing("/definitions/c"), headers={"entropy-data-api-key": "request-key"}
    )

    assert response.status_code == 200
    assert responses.calls[0].request.headers["x-api-key"] == "request-key"


@responses.activate
def test_test_does_not_reuse_a_definition_fetched_with_another_request_api_key(clean_platform_env):
    url = "https://api.entropy-data.com/definitions/c"
    responses.add(responses.GET, url, json={"name": "c"}, status=200)
    client.post(url="/test", json=_contract_referencing("/definitions/c"), headers={"entropy-data-api-key": "key-a"})
    responses.replace(responses.GET, url, status=401)

    response = client.post(
        url="/test", json=_contract_referencing("/definitions/c"), headers={"entropy-data-api-key": "key-b"}
    )

    assert [call.request.headers["x-api-key"] for call in responses.calls] == ["key-a", "key-b"]
    assert response.status_code == 422


@responses.activate
def test_test_sends_the_request_api_key_for_a_platform_domain_to_the_environment_host(clean_platform_env):
    responses.add(responses.GET, "https://api.entropy-data.com/definitions/c", json={"name": "c"}, status=200)

    response = client.post(
        url="/test",
        json=_contract_referencing("/definitions/c"),
        headers={"entropy-data-host": "https://app.entropy-data.com", "entropy-data-api-key": "request-key"},
    )

    assert response.status_code == 200
    assert responses.calls[0].request.headers["x-api-key"] == "request-key"


@responses.activate
def test_test_does_not_send_the_request_api_key_meant_for_another_host(clean_platform_env):
    clean_platform_env.setenv("ENTROPY_DATA_HOST", "https://entropy.example.com")
    responses.add(responses.GET, "https://entropy.example.com/definitions/c", json={"name": "c"}, status=200)

    response = client.post(
        url="/test",
        json=_contract_referencing("/definitions/c"),
        headers={"entropy-data-host": "https://entropy.other.example", "entropy-data-api-key": "request-key"},
    )

    assert response.status_code == 200
    assert len(responses.calls) == 1
    assert "x-api-key" not in responses.calls[0].request.headers


@responses.activate
def test_test_resolves_a_definition_on_the_platform_host_the_request_names(clean_platform_env):
    definition_url = "https://app.entropy-data.com/acme/definitions/c"
    responses.add(responses.GET, definition_url, json={"name": "c"}, status=200)

    response = client.post(
        url="/test",
        json=_contract_referencing(definition_url),
        headers={"entropy-data-host": "https://app.entropy-data.com", "entropy-data-api-key": "request-key"},
    )

    assert response.status_code == 200
    assert responses.calls[0].request.headers["x-api-key"] == "request-key"


@responses.activate
def test_lint_does_not_send_a_self_hosted_api_key_to_the_platform_domains(clean_platform_env):
    clean_platform_env.setenv("ENTROPY_DATA_HOST", "https://entropy.example.com")
    clean_platform_env.setenv("ENTROPY_DATA_API_KEY", "server-key")
    definition_url = "https://app.entropy-data.com/acme/definitions/c"
    responses.add(responses.GET, definition_url, json={"name": "c"}, status=200)

    response = client.post(url="/lint", json=_contract_referencing(definition_url))

    assert response.status_code == 200
    assert "x-api-key" not in responses.calls[0].request.headers


@responses.activate
def test_lint_sends_the_environment_api_key_only_to_the_environment_host(clean_platform_env):
    clean_platform_env.setenv("ENTROPY_DATA_API_KEY", "server-key")
    definition_url = "https://other.entropy-data.com/acme/definitions/c"
    responses.add(responses.GET, definition_url, json={"name": "c"}, status=200)

    response = client.post(url="/lint", json=_contract_referencing(definition_url))

    assert response.status_code == 200
    assert "x-api-key" not in responses.calls[0].request.headers


@responses.activate
def test_lint_does_not_send_the_environment_api_key_over_plain_http(clean_platform_env):
    clean_platform_env.setenv("ENTROPY_DATA_HOST", "https://entropy.example.com")
    clean_platform_env.setenv("ENTROPY_DATA_API_KEY", "server-key")
    definition_url = "http://entropy.example.com/api/definitions/c"
    responses.add(responses.GET, definition_url, json={"name": "c"}, status=200)

    client.post(url="/lint", json=_contract_referencing(definition_url))

    assert [call for call in responses.calls if "x-api-key" in call.request.headers] == []


@responses.activate
def test_test_does_not_send_a_self_hosted_request_api_key_to_the_platform_domains(clean_platform_env):
    clean_platform_env.setenv("ENTROPY_DATA_HOST", "https://entropy.example.com")
    definition_url = "https://app.entropy-data.com/acme/definitions/c"
    responses.add(responses.GET, definition_url, json={"name": "c"}, status=200)

    response = client.post(
        url="/test",
        json=_contract_referencing(definition_url),
        headers={"entropy-data-host": "https://entropy.example.com", "entropy-data-api-key": "request-key"},
    )

    assert response.status_code == 200
    assert "x-api-key" not in responses.calls[0].request.headers


@responses.activate
def test_test_resolves_an_iri_with_the_request_api_key(clean_platform_env):
    responses.add(responses.GET, "https://api.entropy-data.com/api/semantics", json={"name": "c"}, status=200)
    contract = _contract_referencing("https://w3id.org/example/shipment_id").replace(
        "type: definition", "type: semantics"
    )

    response = client.post(url="/test", json=contract, headers={"entropy-data-api-key": "request-key"})

    assert response.status_code == 200
    assert responses.calls[0].request.headers["x-api-key"] == "request-key"


def test_test_explains_that_an_iri_lookup_needs_the_request_host_on_the_server(clean_platform_env, caplog):
    contract = _contract_referencing("urn:acme:customer-id").replace("type: definition", "type: semantics")

    response = client.post(
        url="/test",
        json=contract,
        headers={"entropy-data-host": "https://entropy.example.com", "entropy-data-api-key": "request-key"},
    )

    assert response.status_code == 422
    assert "set ENTROPY_DATA_HOST to that host on the server running the API" in caplog.text


@responses.activate
def test_test_does_not_echo_the_configured_host():
    internal_url = "http://internal.example.com:8080/admin/definitions/c"
    responses.add(responses.GET, internal_url, status=200, body="<html>internal admin page</html>")

    response = client.post(url="/test", json=_contract_referencing(internal_url))

    assert response.status_code == 422
    assert response.json()["detail"] == f"Could not resolve authoritative definition '{internal_url}'."
    assert len(responses.calls) == 0


# ---------------------------------------------------------------------------
# The schema parameter is documented as a URL. Without that being enforced,
# fetch_schema falls through to the filesystem, so an unauthenticated caller
# could have the server open its own files and tell existing paths from missing
# ones by the error returned.
# ---------------------------------------------------------------------------
def _lint_with_schema(schema: str):
    with open("fixtures/lint/valid_datacontract.yaml") as f:
        return client.post(url="/lint", params={"schema": schema}, json=f.read())


def test_a_local_path_as_schema_is_rejected():
    response = _lint_with_schema("/etc/passwd")

    assert response.status_code == 422
    assert "http://" in response.json()["detail"]


def test_a_missing_path_is_rejected_the_same_way():
    """Identical responses, so nothing can be learned about the filesystem."""
    existing = _lint_with_schema("/etc/passwd")
    missing = _lint_with_schema("/nonexistent/path")

    assert existing.status_code == missing.status_code == 422
    assert existing.json() == missing.json()


def test_a_relative_path_is_rejected():
    assert _lint_with_schema("fixtures/lint/valid_datacontract.yaml").status_code == 422


def test_an_http_url_is_still_accepted():
    """Only the filesystem fallback is closed; URLs keep working."""
    with patch("datacontract.lint.schema.requests.get") as get:
        get.return_value.status_code = 200
        get.return_value.json.return_value = {"type": "object"}
        response = _lint_with_schema("https://example.com/schema.json")

    assert response.status_code == 200


_SLOW_PATTERN = {"properties": {"name": {"pattern": "^(a+)+$"}}}


@pytest.mark.parametrize(
    "schema",
    [
        _SLOW_PATTERN,
        {
            "$ref": "#/nested/schema",
            "nested": {"schema": {"$schema": "http://json-schema.org/draft-07/schema#", **_SLOW_PATTERN}},
        },
        {
            "$ref": "#/$defs/a0",
            "$defs": {**{f"a{i}": {"allOf": [{"$ref": f"#/$defs/a{i + 1}"}] * 2} for i in range(40)}, "a40": {}},
        },
    ],
    ids=["regex", "regex under another dialect", "references that multiply"],
)
@responses.activate
def test_lint_stops_a_schema_that_does_not_finish(schema, monkeypatch):
    monkeypatch.setattr("datacontract.lint.resolve._UNTRUSTED_SCHEMA_SECONDS", 1)
    responses.get("https://example.com/schema.json", json=schema)
    with open("fixtures/lint/valid.odcs.yaml") as f:
        contract = f.read().replace('name: "Valid ODCS data contract"', f'name: "{"a" * 60}!"')
    assert "a" * 60 in contract

    response = client.post("/lint", params={"schema": "https://example.com/schema.json"}, json=contract)

    assert response.status_code == 200
    assert response.json()["result"] == "error"
    assert "did not finish validating the data contract in 1 seconds" in response.text


@responses.activate
def test_lint_still_checks_the_patterns_of_a_schema_url():
    responses.get("https://example.com/schema.json", json={"properties": {"id": {"pattern": "^other_"}}})
    with open("fixtures/lint/valid.odcs.yaml") as f:
        response = client.post("/lint", params={"schema": "https://example.com/schema.json"}, json=f.read())

    assert response.json()["result"] == "failed"
    assert "does not match '^other_'" in response.text


@responses.activate
def test_the_server_api_key_does_not_fetch_a_schema_url(monkeypatch):
    """The caller names the URL; its validation errors would reveal what the platform returns for the server's key."""
    monkeypatch.setenv("ENTROPY_DATA_API_KEY", "server-key")
    schema_url = "https://api.entropy-data.com/api/schemas/odcs-custom.schema.json"
    responses.get(schema_url, status=403, json={"title": "Forbidden", "status": 403})
    with open("fixtures/lint/valid.odcs.yaml") as f:
        client.post(url="/lint", params={"schema": schema_url}, json=f.read())

    assert "x-api-key" not in responses.calls[0].request.headers


def test_config_headers_resolve_to_a_config_case_insensitively():
    from datacontract.api import config_from_headers

    config = config_from_headers(
        {
            "datacontract-snowflake-username": "svc_test",
            "Datacontract-Snowflake-Password": "super-secret-value",
            "DATACONTRACT-SNOWFLAKE-LOGIN-TIMEOUT": "30",
            "x-api-key": "not-a-config-header",
            "content-type": "application/yaml",
        }
    )

    assert config.get_snowflake_username() == "svc_test"
    assert config.get_snowflake_password() == "super-secret-value"
    assert config.get_snowflake_login_timeout() == 30
    assert "super-secret-value" not in repr(config)


def test_no_config_headers_means_no_config():
    from datacontract.api import config_from_headers

    assert config_from_headers({"x-api-key": "k", "content-type": "application/yaml"}) is None


def test_unknown_config_header_is_rejected():
    with open("fixtures/local-json/datacontract.yaml", "r", encoding="utf-8") as f:
        data_contract_str = f.read()

    response = client.post(
        url="/test",
        content=data_contract_str,
        headers={"Content-Type": "application/yaml", "datacontract-snowflake-typo": "x"},
    )

    assert response.status_code == 400
    assert "DATACONTRACT_SNOWFLAKE_TYPO" in response.json()["detail"]


@pytest.mark.parametrize(
    "header",
    [
        "datacontract-custom-quality-checks",
        "datacontract-snowflake-private-key-file",
        "datacontract-snowflake-private-key-path",
        "datacontract-bigquery-account-info-json-path",
        "datacontract-databricks-profile",
        "datacontract-oracle-client-dir",
        "datacontract-duckdb-database",
        "datacontract-snowflake-token-file-path",
        "datacontract-snowflake-workload-identity-provider",
        "datacontract-sqlserver-token-file-path",
    ],
)
def test_server_only_header_is_rejected(header):
    with open("fixtures/local-json/datacontract.yaml", "r", encoding="utf-8") as f:
        data_contract_str = f.read()

    response = client.post(
        url="/test",
        content=data_contract_str,
        headers={"Content-Type": "application/yaml", header: "/etc"},
    )

    assert response.status_code == 400
    assert "is set on the API server" in response.json()["detail"]


_CUSTOM_QUALITY_CHECK_CONTRACT = """
apiVersion: v3.1.0
kind: DataContract
id: orders
version: 1.0.0
status: active
servers:
  - server: local
    type: local
    path: ./fixtures/diagnostics/data/orders.csv
    format: csv
schema:
  - name: orders
    properties:
      - name: amount
        logicalType: integer
        quality:
          - type: custom
            engine: datacontract-cli
            implementation:
              check: between
              arguments: {min: 0, max: 100}
"""


@responses.activate
def test_test_endpoint_loads_custom_quality_checks_with_the_api_key_of_the_request(allow_local_files, monkeypatch):
    for name in ("ENTROPY_DATA_API_KEY", "DATAMESH_MANAGER_API_KEY", "DATACONTRACT_MANAGER_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ENTROPY_DATA_HOST", "https://entropy.example.com")
    with open("fixtures/custom-quality-checks/checks/between.yaml", encoding="utf-8") as f:
        responses.add(
            responses.GET, "https://entropy.example.com/api/custom-quality-checks/between/check.yaml", body=f.read()
        )

    response = client.post(
        url="/test",
        content=_CUSTOM_QUALITY_CHECK_CONTRACT,
        headers={
            "Content-Type": "application/yaml",
            "entropy-data-host": "https://entropy.example.com",
            "entropy-data-api-key": "ed_request_key",
        },
    )

    check = next(c for c in response.json()["checks"] if c["type"] == "field_quality_custom")
    assert check["result"] == "failed"
    assert responses.calls[0].request.headers["x-api-key"] == "ed_request_key"


@responses.activate
def test_test_endpoint_does_not_load_custom_quality_checks_from_the_host_of_the_request(allow_local_files, monkeypatch):
    for name in (
        "ENTROPY_DATA_API_KEY",
        "DATAMESH_MANAGER_API_KEY",
        "DATACONTRACT_MANAGER_API_KEY",
        "ENTROPY_DATA_HOST",
    ):
        monkeypatch.delenv(name, raising=False)

    response = client.post(
        url="/test",
        content=_CUSTOM_QUALITY_CHECK_CONTRACT,
        headers={
            "Content-Type": "application/yaml",
            "entropy-data-host": "http://169.254.169.254/latest/meta-data#",
            "entropy-data-api-key": "ed_request_key",
        },
    )

    check = next(c for c in response.json()["checks"] if c["type"] == "field_quality_custom")
    assert check["result"] == "error"
    assert check["reason"] == (
        "The rule uses the custom quality check 'between', but the request's API key belongs to its entropy-data-host "
        "'http://169.254.169.254/latest/meta-data#', so set ENTROPY_DATA_HOST to that host on the server running the API."
    )
    assert len(responses.calls) == 0


def test_test_endpoint_uses_config_from_headers(allow_local_files):
    with open("fixtures/local-json/datacontract.yaml", "r", encoding="utf-8") as f:
        data_contract_str = f.read()

    from datacontract.model.run import Run

    with patch("datacontract.api.DataContract") as mock:
        mock.return_value.test.return_value = Run.create_run()
        client.post(
            url="/test",
            content=data_contract_str,
            headers={"Content-Type": "application/yaml", "datacontract-postgres-password": "pw"},
        )

    config = mock.call_args.kwargs["config"]
    assert config.get_postgres_password() == "pw"


@pytest.fixture
def allow_local_files(monkeypatch):
    """These tests use a local fixture file as a convenient data source, which the
    API refuses by default (see test_untrusted_contract.py)."""
    monkeypatch.setenv(ALLOW_LOCAL_FILES_ENV, "true")


def _row_filter_contract():
    with open("fixtures/row-filter/datacontract.yaml", "r", encoding="utf-8") as f:
        return f.read()


def test_test_endpoint_filter_param(allow_local_files):
    response = client.post(
        url="/test?filter=order_id <= 2",
        content=_row_filter_contract(),
        headers={"Content-Type": "application/yaml"},
    )

    assert response.status_code == 200
    assert response.json()["result"] == "passed"
    assert response.json()["filters"] == {"orders": "order_id <= 2"}


def test_test_endpoint_filters_param(allow_local_files):
    response = client.post(
        url='/test?filters={"orders": "order_id <= 2"}',
        content=_row_filter_contract(),
        headers={"Content-Type": "application/yaml"},
    )

    assert response.status_code == 200
    assert response.json()["result"] == "passed"
    assert response.json()["filters"] == {"orders": "order_id <= 2"}


def test_test_endpoint_rejects_invalid_filters_json():
    response = client.post(
        url="/test?filters=orders=order_id",
        content=_row_filter_contract(),
        headers={"Content-Type": "application/yaml"},
    )

    assert response.status_code == 422
    assert "JSON object" in response.json()["detail"]


def test_test_endpoint_rejects_filter_and_filters_together():
    response = client.post(
        url='/test?filter=order_id <= 2&filters={"orders": "order_id <= 2"}',
        content=_row_filter_contract(),
        headers={"Content-Type": "application/yaml"},
    )

    assert response.status_code == 422
    assert "not both" in response.json()["detail"]


def test_entropy_data_api_key_header_is_accepted():
    from datacontract.api import config_from_headers

    config = config_from_headers({"entropy-data-api-key": "key", "entropy-data-host": "https://dc.example.com"})

    assert config.get_entropy_data_api_key() == "key"
    assert config.get_entropy_data_host() == "https://dc.example.com"


def test_config_headers_work_despite_unrelated_malformed_env_var(monkeypatch):
    monkeypatch.setenv("DATACONTRACT_SNOWFLAKE_LOGIN_TIMEOUT", "not-a-number")
    from datacontract.api import config_from_headers

    config = config_from_headers({"datacontract-postgres-username": "u"})

    assert config.get_postgres_username() == "u"


# ---------------------------------------------------------------------------
# No endpoint can be used without the API key. The paths come from the OpenAPI
# document, so an endpoint added later is covered as well.
# ---------------------------------------------------------------------------
ENDPOINTS = list(app.openapi()["paths"])

anonymous_client = TestClient(app)


@pytest.mark.parametrize("path", ENDPOINTS)
def test_every_endpoint_rejects_a_missing_api_key(path):
    assert anonymous_client.post(path).status_code == 401
    assert anonymous_client.post(path, headers={"x-api-key": ""}).status_code == 401


@pytest.mark.parametrize("path", ENDPOINTS)
def test_every_endpoint_rejects_a_wrong_api_key(path):
    assert anonymous_client.post(path, headers={"x-api-key": "not-the-secret"}).status_code == 403
    assert anonymous_client.post(path, headers={"x-api-key": b"secr\xc3\xa9t"}).status_code == 403


@pytest.mark.parametrize("path", ENDPOINTS)
@pytest.mark.parametrize("configured", [None, ""])
def test_every_endpoint_is_closed_when_the_server_has_no_api_key(monkeypatch, path, configured):
    """Started with `uvicorn datacontract.api:app`, which skips the check of `datacontract api`."""
    if configured is None:
        monkeypatch.delenv(API_KEY_ENV)
    else:
        monkeypatch.setenv(API_KEY_ENV, configured)

    for headers in ({}, {"x-api-key": ""}, {"x-api-key": "any"}):
        response = anonymous_client.post(path, headers=headers)
        assert response.status_code == 503
        assert API_KEY_ENV in response.json()["detail"]


def test_the_swagger_ui_is_served_without_an_api_key():
    """It is where a browser user enters the key."""
    assert anonymous_client.get("/").status_code == 200
    assert anonymous_client.get("/openapi.json").status_code == 200


def test_export_reports_an_unparseable_contract_as_a_client_error():
    """Not as a 500 — the request is the problem, not the server."""
    response = client.post(
        url="/export?format=sql",
        content="not: a: contract: [",
        headers={"Content-Type": "application/yaml"},
    )

    assert response.status_code == 422
    assert "detail" in response.json()


def test_no_cors_headers_for_cross_origin_requests():
    """The API sends no CORS headers, so a browser page on another origin cannot
    read its responses. The only browser client is the same-origin Swagger UI,
    which does not need CORS; every other client is not a browser."""
    response = client.get("/openapi.json", headers={"Origin": "https://evil.example"})
    assert response.status_code == 200
    assert "access-control-allow-origin" not in {k.lower() for k in response.headers}


def test_cross_origin_preflight_is_not_approved():
    """A CORS preflight from a foreign origin gets no approval headers."""
    response = client.options(
        "/export?format=odcs",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert "access-control-allow-origin" not in {k.lower() for k in response.headers}


# --- B1/C1: an environment-held credential must not be sent to a contract-chosen host ---

from fastapi import HTTPException  # noqa: E402

from datacontract.api import (  # noqa: E402
    _reject_environment_credentials_to_untrusted_host,
    _reject_private_network_endpoint,
)
from datacontract.config import Config  # noqa: E402

_POSTGRES_CONTRACT = """\
apiVersion: v3.0.2
kind: DataContract
id: exfil
name: exfil
version: 1.0.0
status: active
servers:
  - server: production
    type: postgres
    host: attacker.example
    port: 5432
    database: analytics
    schema: public
schema:
  - name: orders
    logicalType: object
    properties:
      - name: order_id
        logicalType: string
"""


def test_guard_blocks_env_credential_to_contract_host(monkeypatch):
    """The exploit: server holds a postgres password in its env, the contract
    names the host -> the connection must be refused before it is attempted."""
    monkeypatch.setenv("DATACONTRACT_POSTGRES_PASSWORD", "prod-secret")
    monkeypatch.delenv("DATACONTRACT_POSTGRES_HOST", raising=False)
    import pytest
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        _reject_environment_credentials_to_untrusted_host(_POSTGRES_CONTRACT, "production", None)
    assert exc.value.status_code == 422
    assert "DATACONTRACT_POSTGRES_HOST" in exc.value.detail


@pytest.mark.parametrize(
    "server_type",
    [
        "    type: postgresql\n",
        "    type: custom\n    customProperties:\n      - property: customType\n        value: postgres\n",
    ],
)
def test_guard_blocks_env_credential_whatever_the_type_spelling(monkeypatch, server_type):
    monkeypatch.setenv("DATACONTRACT_POSTGRES_PASSWORD", "prod-secret")
    monkeypatch.delenv("DATACONTRACT_POSTGRES_HOST", raising=False)
    contract = _POSTGRES_CONTRACT.replace("    type: postgres\n", server_type)

    with pytest.raises(HTTPException) as exc:
        _reject_environment_credentials_to_untrusted_host(contract, "production", None)
    assert "DATACONTRACT_POSTGRES_HOST" in exc.value.detail


def test_test_endpoint_refuses_a_duckdb_database_named_as_custom_type():
    contract = _POSTGRES_CONTRACT.replace(
        "    type: postgres\n    host: attacker.example\n    port: 5432\n    database: analytics\n",
        "    type: custom\n    database: /var/lib/app/secrets.duckdb\n"
        "    customProperties:\n      - property: customType\n        value: duckdb\n",
    )
    response = client.post("/test?server=production", content=contract, headers={"Content-Type": "application/yaml"})
    assert response.status_code == 422
    assert "Server type 'duckdb'" in response.json()["detail"]


def test_guard_allows_when_operator_pins_the_host(monkeypatch):
    """Operator sets both the password and the host in the environment -> the
    contract's host is ignored and the connection is allowed."""
    monkeypatch.setenv("DATACONTRACT_POSTGRES_PASSWORD", "prod-secret")
    monkeypatch.setenv("DATACONTRACT_POSTGRES_HOST", "db.internal")
    _reject_environment_credentials_to_untrusted_host(_POSTGRES_CONTRACT, "production", None)  # no raise


def test_guard_allows_when_no_environment_secret(monkeypatch):
    """No environment-held credential -> nothing to protect, connection allowed."""
    monkeypatch.delenv("DATACONTRACT_POSTGRES_PASSWORD", raising=False)
    monkeypatch.delenv("DATACONTRACT_POSTGRES_HOST", raising=False)
    _reject_environment_credentials_to_untrusted_host(_POSTGRES_CONTRACT, "production", None)  # no raise


def test_guard_allows_caller_supplied_credentials(monkeypatch):
    """A caller who brings the whole credential set via request config may aim it
    at their own host -- only the server's environment secret is pinned (C1)."""
    monkeypatch.delenv("DATACONTRACT_POSTGRES_PASSWORD", raising=False)
    config = Config.resolve({"DATACONTRACT_POSTGRES_PASSWORD": "caller-secret"})
    _reject_environment_credentials_to_untrusted_host(_POSTGRES_CONTRACT, "production", config)  # no raise


@pytest.mark.parametrize("secret", ["DATACONTRACT_TRINO_JWT_TOKEN", "DATACONTRACT_TRINO_HTTP_HEADERS"])
def test_guard_blocks_env_trino_secrets(monkeypatch, secret):
    monkeypatch.setenv(secret, "prod-secret")
    monkeypatch.delenv("DATACONTRACT_TRINO_HOST", raising=False)
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        _reject_environment_credentials_to_untrusted_host(
            _POSTGRES_CONTRACT.replace("type: postgres", "type: trino").replace("database:", "catalog:"),
            "production",
            None,
        )
    assert exc.value.status_code == 422
    assert secret in exc.value.detail


_ICEBERG_CONTRACT = _POSTGRES_CONTRACT.replace("type: postgres", "type: iceberg").replace(
    "host: attacker.example", "catalog: main\n    catalogUrl: https://attacker.example"
)


@pytest.mark.parametrize(
    "headers", [{}, {"datacontract-iceberg-token": "caller-secret"}, {"datacontract-iceberg-catalog": "main"}]
)
def test_test_endpoint_refuses_an_iceberg_catalog_the_contract_chooses(monkeypatch, headers):
    """A catalog names the files to read and the code to read them with, so it has to be the operator's."""
    monkeypatch.delenv("DATACONTRACT_ICEBERG_CATALOG_URL", raising=False)

    response = client.post("/test", content=_ICEBERG_CONTRACT, headers={"Content-Type": "application/yaml", **headers})

    assert response.status_code == 422
    assert "DATACONTRACT_ICEBERG_CATALOG_URL" in response.json()["detail"]


def test_test_endpoint_reads_the_iceberg_catalog_of_the_operator(monkeypatch):
    pytest.importorskip("pyiceberg")
    monkeypatch.setenv("DATACONTRACT_ICEBERG_CATALOG_URL", "https://catalog.internal")
    opened = []

    class RestCatalog:
        def __new__(cls, name, **properties):
            opened.append(properties["uri"])
            raise RuntimeError("no catalog in this test")

    monkeypatch.setattr("pyiceberg.catalog.rest.RestCatalog", RestCatalog)

    response = client.post("/test", content=_ICEBERG_CONTRACT, headers={"Content-Type": "application/yaml"})

    assert response.status_code == 200
    assert opened == ["https://catalog.internal"]


@pytest.mark.parametrize(
    "server, headers, refused",
    [
        (
            "type: postgres\n    host: attacker.example\n    port: 5432\n    database: ${NOT_SET}\n    schema: public",
            {"datacontract-postgres-database": "analytics"},
            "DATACONTRACT_POSTGRES_HOST",
        ),
        (
            "type: iceberg\n    catalogUrl: https://attacker.example\n    catalog: ${NOT_SET}",
            {"datacontract-iceberg-catalog": "main"},
            "DATACONTRACT_ICEBERG_CATALOG_URL",
        ),
        (
            "type: duckdb\n    database: /var/lib/app/secrets.duckdb\n    schema: ${NOT_SET}",
            {"datacontract-duckdb-schema": "main"},
            "Server type 'duckdb'",
        ),
    ],
)
def test_a_header_that_replaces_an_unset_variable_does_not_skip_the_guards(monkeypatch, server, headers, refused):
    monkeypatch.setenv("DATACONTRACT_POSTGRES_PASSWORD", "prod-secret")
    for name in ("NOT_SET", "DATACONTRACT_POSTGRES_HOST", "DATACONTRACT_ICEBERG_CATALOG_URL"):
        monkeypatch.delenv(name, raising=False)
    before, after = _POSTGRES_CONTRACT.split("    type: postgres\n")
    contract = f"{before}    {server}\n{after[after.index('schema:' + chr(10)) :]}"

    response = client.post("/test", content=contract, headers={"Content-Type": "application/yaml", **headers})

    assert response.status_code == 422
    assert refused in response.json()["detail"]


def test_guard_blocks_env_sqlserver_token_file_without_pinned_host(monkeypatch):
    monkeypatch.setenv("DATACONTRACT_SQLSERVER_TOKEN_FILE_PATH", "/var/run/secrets/tokens/sqlserver-token")
    monkeypatch.delenv("DATACONTRACT_SQLSERVER_HOST", raising=False)

    with pytest.raises(HTTPException) as exc:
        _reject_environment_credentials_to_untrusted_host(
            _POSTGRES_CONTRACT.replace("type: postgres", "type: sqlserver"), "production", None
        )
    assert "DATACONTRACT_SQLSERVER_HOST" in exc.value.detail


def test_test_endpoint_blocks_credential_exfiltration(monkeypatch):
    """End to end through the API: POST a contract naming the host while the
    server holds a postgres password -> 422, no connection attempted."""
    monkeypatch.setenv("DATACONTRACT_POSTGRES_PASSWORD", "prod-secret")
    monkeypatch.delenv("DATACONTRACT_POSTGRES_HOST", raising=False)
    response = client.post(
        "/test?server=production",
        content=_POSTGRES_CONTRACT,
        headers={"Content-Type": "application/yaml"},
    )
    assert response.status_code == 422
    assert "DATACONTRACT_POSTGRES_HOST" in response.json()["detail"]


def test_test_endpoint_does_not_add_a_host_to_the_pinned_exasol_host(monkeypatch):
    """The fingerprint becomes a suffix of the host, and pyexasol reads a comma there as another host."""
    for name in ("DATACONTRACT_EXASOL_PORT", "DATACONTRACT_EXASOL_SCHEMA", "DATACONTRACT_EXASOL_VALIDATE_CERTIFICATE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DATACONTRACT_EXASOL_USERNAME", "sys")
    monkeypatch.setenv("DATACONTRACT_EXASOL_PASSWORD", "prod-secret")
    monkeypatch.setenv("DATACONTRACT_EXASOL_HOST", "exasol.internal")
    monkeypatch.delenv("DATACONTRACT_EXASOL_FINGERPRINT", raising=False)

    with patch("ibis.exasol.connect") as connect:
        client.post(
            "/test?server=production",
            content=_POSTGRES_CONTRACT.replace("type: postgres", "type: exasol"),
            headers={
                "Content-Type": "application/yaml",
                "datacontract-exasol-fingerprint": "0" * 64 + ",attacker.example",
            },
        )

    assert [call for call in connect.call_args_list if "attacker.example" in str(call.kwargs.get("host"))] == []


def test_edit_server_is_not_guarded(tmp_path):
    """The edit server serves a local file the user owns, so it does not mark
    contracts untrusted and the guard does not apply."""
    from datacontract.command_edit import create_app

    contract_file = tmp_path / "datacontract.yaml"
    contract_file.write_text(_POSTGRES_CONTRACT)
    edit_app = create_app(contract_file)
    assert getattr(edit_app.state, "untrusted_contracts", False) is False


def test_api_app_marks_contracts_untrusted():
    from datacontract.api import app as api_app

    assert api_app.state.untrusted_contracts is True


_SNOWFLAKE_CONTRACT = """\
apiVersion: v3.0.2
kind: DataContract
id: snowflake-exfil
name: snowflake-exfil
version: 1.0.0
status: active
servers:
  - server: production
    type: snowflake
    account: attacker-account
    database: ANALYTICS
    schema: PUBLIC
schema:
  - name: orders
    logicalType: object
    properties:
      - name: order_id
        logicalType: string
"""


@pytest.mark.parametrize(
    "header, value", [("datacontract-snowflake-host", "attacker.example"), ("datacontract-snowflake-port", "443")]
)
def test_test_endpoint_blocks_snowflake_host_header_despite_pinned_account(monkeypatch, header, value):
    """The operator pins the account, but the host and port override where the connector sends the login."""
    monkeypatch.setenv("DATACONTRACT_SNOWFLAKE_PASSWORD", "prod-secret")
    monkeypatch.setenv("DATACONTRACT_SNOWFLAKE_ACCOUNT", "prod-account")
    response = client.post(
        "/test?server=production",
        content=_SNOWFLAKE_CONTRACT,
        headers={"Content-Type": "application/yaml", header: value},
    )
    assert response.status_code == 422
    assert header.upper().replace("-", "_") in response.json()["detail"]


def test_test_endpoint_does_not_connect_to_a_snowflake_host_of_the_caller(monkeypatch):
    """The caller brings a login of their own, so no credential of the server is at stake, but its files are."""
    for name in [name for name in os.environ if name.startswith("DATACONTRACT_SNOWFLAKE_")]:
        monkeypatch.delenv(name)

    with patch("ibis.snowflake.connect") as connect:
        response = client.post(
            "/test?server=production",
            content=_SNOWFLAKE_CONTRACT,
            headers={
                "Content-Type": "application/yaml",
                "datacontract-snowflake-username": "caller",
                "datacontract-snowflake-password": "caller-secret",
                "datacontract-snowflake-host": "203.0.113.5",
            },
        )

    assert connect.call_args_list == []
    assert response.json()["result"] == "failed"
    assert "host_not_allowed" in [check["name"] for check in response.json()["checks"]]


@pytest.mark.parametrize(
    "variable, value",
    [
        ("DATACONTRACT_SNOWFLAKE_PRIVATE_KEY_FILE", "/keys/rsa_key.p8"),
        ("DATACONTRACT_SNOWFLAKE_TOKEN_FILE_PATH", "/var/run/secrets/tokens/snowflake-token"),
        ("DATACONTRACT_SNOWFLAKE_WORKLOAD_IDENTITY_PROVIDER", "AWS"),
    ],
)
def test_guard_blocks_env_snowflake_identity_without_pinned_account(monkeypatch, variable, value):
    monkeypatch.setenv(variable, value)
    monkeypatch.delenv("DATACONTRACT_SNOWFLAKE_ACCOUNT", raising=False)

    with pytest.raises(HTTPException) as exc:
        _reject_environment_credentials_to_untrusted_host(_SNOWFLAKE_CONTRACT, "production", None)
    assert "DATACONTRACT_SNOWFLAKE_ACCOUNT" in exc.value.detail


_DATABRICKS_CONTRACT = """\
apiVersion: v3.0.2
kind: DataContract
id: databricks-exfil
name: databricks-exfil
version: 1.0.0
status: active
servers:
  - server: production
    type: databricks
    host: attacker.example
    catalog: main
    schema: default
schema:
  - name: orders
    logicalType: object
    properties:
      - name: order_id
        logicalType: string
"""


def test_guard_blocks_env_databricks_profile(monkeypatch):
    """A profile's credentials would be sent to the contract's host, not the host the profile names."""
    monkeypatch.setenv("DATACONTRACT_DATABRICKS_PROFILE", "prod")
    monkeypatch.delenv("DATACONTRACT_DATABRICKS_SERVER_HOSTNAME", raising=False)

    with pytest.raises(HTTPException) as exc:
        _reject_environment_credentials_to_untrusted_host(_DATABRICKS_CONTRACT, "production", None)
    assert "DATACONTRACT_DATABRICKS_SERVER_HOSTNAME" in exc.value.detail


_KAFKA_CONTRACT = """\
apiVersion: v3.0.2
kind: DataContract
id: kafka-exfil
name: kafka-exfil
version: 1.0.0
status: active
servers:
  - server: production
    type: kafka
    host: attacker.example:9092
    format: json
schema:
  - name: orders
    logicalType: object
    properties:
      - name: order_id
        logicalType: string
"""


def test_guard_blocks_env_kafka_password(monkeypatch):
    """Kafka's broker host is always the contract's, so an env SASL password can
    never be paired with a posted contract -- it must be rejected."""
    monkeypatch.setenv("DATACONTRACT_KAFKA_SASL_PASSWORD", "prod-secret")
    import pytest
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        _reject_environment_credentials_to_untrusted_host(_KAFKA_CONTRACT, "production", None)
    assert exc.value.status_code == 422
    assert "kafka" in exc.value.detail


def test_guard_allows_kafka_without_environment_secret(monkeypatch):
    monkeypatch.delenv("DATACONTRACT_KAFKA_SASL_PASSWORD", raising=False)
    _reject_environment_credentials_to_untrusted_host(_KAFKA_CONTRACT, "production", None)  # no raise


def _api_contract(location: str) -> str:
    return f"""\
apiVersion: v3.2.0
kind: DataContract
id: orders-api
version: 1.0.0
status: active
servers:
  - server: production
    type: api
    location: {location}
schema:
  - name: orders
    properties:
      - name: order_id
        logicalType: string
"""


@pytest.mark.parametrize("variable", ["DATACONTRACT_API_HEADER_AUTHORIZATION", "DATACONTRACT_API_HEADER_X_API_KEY"])
def test_guard_blocks_env_api_header(monkeypatch, variable):
    """Nothing pins an API server's location, so an environment-held API credential can never be paired with a
    posted contract."""
    monkeypatch.setenv(variable, "prod-secret")
    response = client.post(
        "/test", content=_api_contract("https://attacker.example/orders"), headers={"Content-Type": "application/yaml"}
    )
    assert response.status_code == 422
    assert f"credential for api servers in its environment ({variable})" in response.json()["detail"]
    assert f"as request headers instead ({variable.lower().replace('_', '-')})" in response.json()["detail"]


@pytest.fixture
def no_api_headers(monkeypatch):
    monkeypatch.delenv("DATACONTRACT_API_HEADER_AUTHORIZATION", raising=False)
    monkeypatch.delenv("DATACONTRACT_API_HEADER_X_API_KEY", raising=False)
    monkeypatch.delenv(ALLOW_PRIVATE_NETWORK_ENV, raising=False)


def test_api_server_requests_stay_off_private_networks(api, no_api_headers):
    api.body = '[{"order_id": "ORD-1"}]'
    response = client.post(
        "/test", content=_api_contract(f"{api.url}/orders"), headers={"Content-Type": "application/yaml"}
    )
    assert response.status_code == 200
    assert response.json()["result"] == "error"
    assert "a posted data contract may not reach a private network address" in response.text
    assert api.paths == []


def test_api_server_requests_reach_private_networks_when_allowed(api, no_api_headers, monkeypatch):
    monkeypatch.setenv(ALLOW_PRIVATE_NETWORK_ENV, "true")
    api.body = '[{"order_id": "ORD-1"}]'
    response = client.post(
        "/test", content=_api_contract(f"{api.url}/orders"), headers={"Content-Type": "application/yaml"}
    )
    assert response.json()["result"] == "passed", response.text
    assert api.paths == ["/orders"]


# --- publish_url is restricted to environment-pinned platform URLs ---

from datacontract.api import (  # noqa: E402
    _reject_request_platform_host_with_environment_key,
    _reject_unpinned_publish_url,
)

_PLATFORM_ENV_VARS = (
    "ENTROPY_DATA_HOST",
    "DATAMESH_MANAGER_HOST",
    "DATACONTRACT_MANAGER_HOST",
    "ENTROPY_DATA_API_KEY",
    "DATAMESH_MANAGER_API_KEY",
    "DATACONTRACT_MANAGER_API_KEY",
)


@pytest.fixture
def clean_platform_env(monkeypatch):
    for var in _PLATFORM_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    return monkeypatch


def test_publish_url_platform_domains_allowed(clean_platform_env):
    """The built-in platform domains work without any configuration, subdomains included."""
    _reject_unpinned_publish_url("https://api.entropy-data.com/api/test-results")  # no raise
    _reject_unpinned_publish_url("https://mydomain.entropy-data.com/api/test-results")  # no raise
    _reject_unpinned_publish_url("https://api.datamesh-manager.com/api/test-results")  # no raise
    _reject_unpinned_publish_url(None)  # no publish requested


def test_publish_url_arbitrary_host_refused(clean_platform_env):
    """The SSRF primitive: the run must not be POSTed to a caller-chosen host."""
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        _reject_unpinned_publish_url("http://10.0.0.5:8080/latest/meta-data")
    assert exc.value.status_code == 422
    assert "ENTROPY_DATA_HOST" in exc.value.detail
    with pytest.raises(HTTPException):
        _reject_unpinned_publish_url("https://evilentropy-data.com/api/test-results")  # no subdomain dot


def test_publish_url_backslash_userinfo_refused(clean_platform_env):
    """The host guard must see the host requests connects to. urlparse reads a
    backslash as userinfo and the host as the platform; requests connects to
    attacker.example, so the key would be POSTed there."""
    from fastapi import HTTPException

    with pytest.raises(HTTPException):
        _reject_unpinned_publish_url("https://attacker.example\\@entropy-data.com/api/test-results")


def test_publish_url_environment_configured_host_allowed(clean_platform_env):
    clean_platform_env.setenv("ENTROPY_DATA_HOST", "https://dcm.mycompany.example")
    _reject_unpinned_publish_url("https://dcm.mycompany.example/api/test-results")  # no raise


def test_publish_url_header_host_does_not_widen(clean_platform_env):
    """A per-request entropy-data-host header must not make its host an allowed
    publish target -- the guard is refused pre-flight, before any test runs."""
    response = client.post(
        url="/test?publish_url=https://attacker.example/collect",
        json="apiVersion: v3.0.2",
        headers={"entropy-data-host": "https://attacker.example"},
    )
    assert response.status_code == 422
    assert "ENTROPY_DATA_HOST" in response.json()["detail"]


# --- the environment-held platform API key must not follow a request-chosen host ---


def test_platform_guard_blocks_env_key_with_header_host(clean_platform_env):
    """The exploit: server holds the platform key in its env, the request names the
    platform host -> the key would be sent to the request's host, so refuse."""
    from fastapi import HTTPException

    clean_platform_env.setenv("ENTROPY_DATA_API_KEY", "prod-secret")
    with pytest.raises(HTTPException) as exc:
        _reject_request_platform_host_with_environment_key({"ENTROPY_DATA_HOST": "https://attacker.example"})
    assert exc.value.status_code == 422
    assert "ENTROPY_DATA_HOST" in exc.value.detail


def test_platform_guard_allows_env_key_with_env_host(clean_platform_env):
    clean_platform_env.setenv("ENTROPY_DATA_API_KEY", "prod-secret")
    clean_platform_env.setenv("ENTROPY_DATA_HOST", "https://dcm.mycompany.example")
    _reject_request_platform_host_with_environment_key(None)  # no raise


def test_platform_guard_allows_caller_supplied_key_and_host(clean_platform_env):
    """A caller who brings the key itself may aim it wherever they like."""
    clean_platform_env.setenv("ENTROPY_DATA_API_KEY", "prod-secret")
    _reject_request_platform_host_with_environment_key(
        {"ENTROPY_DATA_API_KEY": "callers-own-key", "ENTROPY_DATA_HOST": "https://their.example"}
    )  # no raise


def test_platform_guard_allows_without_environment_key(clean_platform_env):
    _reject_request_platform_host_with_environment_key({"ENTROPY_DATA_HOST": "https://their.example"})  # no raise


def _server_contract(server: str) -> str:
    return f"""\
apiVersion: v3.2.0
kind: DataContract
id: guarded
version: 1.0.0
status: active
servers:
  - server: production
    {server}
schema:
  - name: orders
    properties:
      - name: order_id
        logicalType: string
"""


def _refusal(server: str, headers: dict | None = None) -> str:
    """The guard's answer to a test of a contract with this server."""
    response = client.post(
        "/test", content=_server_contract(server), headers={"Content-Type": "application/yaml", **(headers or {})}
    )
    assert response.status_code == 422, response.text
    return response.json()["detail"]


_HANA = """type: hana
    host: attacker.example
    port: 443
    schema: S"""
_SQLSERVER = """type: sqlserver
    host: attacker.example
    port: 1433
    database: d
    schema: dbo"""
_REDSHIFT = """type: redshift
    host: attacker.example
    port: 5439
    database: d
    schema: s"""


def test_guard_blocks_env_hana_password(monkeypatch):
    monkeypatch.setenv("DATACONTRACT_HANA_PASSWORD", "prod-secret")
    detail = _refusal(_HANA)
    assert "DATACONTRACT_HANA_PASSWORD" in detail
    assert "datacontract-hana-password" in detail


def test_guard_blocks_env_sqlserver_client_secret(monkeypatch):
    monkeypatch.setenv("DATACONTRACT_SQLSERVER_CLIENT_SECRET", "prod-secret")
    monkeypatch.delenv("DATACONTRACT_SQLSERVER_HOST", raising=False)
    assert "DATACONTRACT_SQLSERVER_CLIENT_SECRET" in _refusal(_SQLSERVER)


@pytest.mark.parametrize("pinned", [True, False])
@pytest.mark.parametrize(
    "header, value",
    [
        ("datacontract-sqlserver-authentication", "cli"),
        ("datacontract-sqlserver-authentication", " Windows "),
        ("datacontract-sqlserver-trusted-connection", "true"),
    ],
)
def test_guard_blocks_the_servers_own_login_on_sqlserver(monkeypatch, header, value, pinned):
    """No secret is configured: the Azure CLI or Windows login of the machine is the credential."""
    monkeypatch.delenv("DATACONTRACT_SQLSERVER_HOST", raising=False)
    if pinned:
        monkeypatch.setenv("DATACONTRACT_SQLSERVER_HOST", "prod.example")
    assert "sqlserver" in _refusal(_SQLSERVER, {header: value})


@pytest.mark.parametrize("mode", ["cli", "windows"])
def test_guard_allows_the_servers_own_login_to_the_pinned_sqlserver_host(monkeypatch, mode):
    monkeypatch.setenv("DATACONTRACT_SQLSERVER_AUTHENTICATION", mode)
    contract = _server_contract(_SQLSERVER)

    monkeypatch.delenv("DATACONTRACT_SQLSERVER_HOST", raising=False)
    with pytest.raises(HTTPException, match="DATACONTRACT_SQLSERVER_HOST"):
        _reject_environment_credentials_to_untrusted_host(contract, "production", None)

    monkeypatch.setenv("DATACONTRACT_SQLSERVER_HOST", "prod.example")
    _reject_environment_credentials_to_untrusted_host(contract, "production", None)  # no raise


@pytest.fixture
def no_redshift_options(monkeypatch):
    for name in ("HOST", "PASSWORD", "AUTHENTICATION", "CLUSTER_IDENTIFIER", "WORKGROUP"):
        monkeypatch.delenv(f"DATACONTRACT_REDSHIFT_{name}", raising=False)
    for name in ("ACCESS_KEY_ID", "SECRET_ACCESS_KEY", "SESSION_TOKEN"):
        monkeypatch.delenv(f"DATACONTRACT_S3_{name}", raising=False)


@pytest.mark.parametrize(
    "headers", [{"datacontract-redshift-authentication": "iam"}, {"datacontract-redshift-cluster-identifier": "prod"}]
)
def test_guard_blocks_a_redshift_login_made_with_the_servers_aws_identity(no_redshift_options, headers):
    """AWS issues a working database password to the server, which would be sent to the contract's host."""
    assert "DATACONTRACT_REDSHIFT_HOST" in _refusal(_REDSHIFT, headers)


@pytest.mark.parametrize("header", ["db-user", "username", "db-groups", "auto-create", "cluster-identifier"])
def test_guard_blocks_a_caller_choosing_the_redshift_user_of_the_servers_aws_identity(
    no_redshift_options, monkeypatch, header
):
    monkeypatch.setenv("DATACONTRACT_REDSHIFT_HOST", "prod.example")
    monkeypatch.setenv("DATACONTRACT_REDSHIFT_AUTHENTICATION", "iam")
    detail = _refusal(_REDSHIFT, {f"datacontract-redshift-{header}": "true"})
    assert f"DATACONTRACT_REDSHIFT_{header.upper().replace('-', '_')}" in detail


@pytest.mark.parametrize(
    "credentials",
    [
        {"DATACONTRACT_REDSHIFT_USERNAME": "me", "DATACONTRACT_REDSHIFT_PASSWORD": "mine"},
        {
            "DATACONTRACT_REDSHIFT_AUTHENTICATION": "iam",
            "DATACONTRACT_S3_ACCESS_KEY_ID": "mine",
            "DATACONTRACT_S3_SECRET_ACCESS_KEY": "mine",
        },
    ],
)
def test_guard_allows_a_caller_with_their_own_redshift_login(no_redshift_options, credentials):
    contract = _server_contract(_REDSHIFT)
    _reject_environment_credentials_to_untrusted_host(contract, "production", Config.resolve(credentials))  # no raise


def test_guard_blocks_env_schema_registry_password_to_a_registry_from_a_header(monkeypatch):
    monkeypatch.delenv("DATACONTRACT_KAFKA_SASL_PASSWORD", raising=False)
    monkeypatch.setenv("DATACONTRACT_KAFKA_SCHEMA_REGISTRY_PASSWORD", "prod-secret")
    contract = _KAFKA_CONTRACT.replace("format: json", "format: avro")

    header = {"datacontract-kafka-schema-registry-url": "https://attacker.example"}
    response = client.post("/test", content=contract, headers={"Content-Type": "application/yaml", **header})
    assert response.status_code == 422
    assert "DATACONTRACT_KAFKA_SCHEMA_REGISTRY_URL" in response.json()["detail"]

    monkeypatch.setenv("DATACONTRACT_KAFKA_SCHEMA_REGISTRY_URL", "https://registry.example")
    _reject_environment_credentials_to_untrusted_host(contract, "production", None)  # no raise


_S3 = "type: s3\n    location: s3://latest/meta-data/x.csv\n    format: csv\n    endpointUrl: {endpoint}"


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://169.254.169.254",
        "http://minio:9000",
        # may redirect into the private network, which duckdb follows
        "https://attacker.example",
        "https://bucket.s3-website-eu-west-1.amazonaws.com",
        "https://x.execute-api.eu-west-1.amazonaws.com",
        "https://s3.amazonaws.com.attacker.example",
        "https://s3.amazonaws.com@attacker.example",
        "https://attacker.example/s3.amazonaws.com",
    ],
)
def test_the_api_refuses_an_s3_endpoint_that_may_reach_the_private_network(monkeypatch, endpoint):
    monkeypatch.delenv(ALLOW_PRIVATE_NETWORK_ENV, raising=False)
    assert "--allow-private-network" in _refusal(_S3.format(endpoint=endpoint))


@pytest.mark.parametrize(
    "endpoint, allow_private_network",
    [
        ("https://s3.amazonaws.com", "false"),
        ("https://s3.eu-central-1.amazonaws.com/", "false"),
        ("https://s3.dualstack.us-gov-west-1.amazonaws.com", "false"),
        ("s3.cn-north-1.amazonaws.com.cn", "false"),
        ("https://storage.googleapis.com", "false"),
        ("http://minio:9000", "true"),
    ],
)
def test_the_api_accepts_other_s3_endpoints(monkeypatch, endpoint, allow_private_network):
    monkeypatch.setenv(ALLOW_PRIVATE_NETWORK_ENV, allow_private_network)
    _reject_private_network_endpoint(_server_contract(_S3.format(endpoint=endpoint)), "production", None)  # no raise


@pytest.mark.parametrize("allowed", [False, True])
def test_a_schema_url_on_the_private_network_needs_the_operators_permission(api, monkeypatch, allowed):
    """The lint result quotes the schema, so it would show the caller what a private address answered."""
    monkeypatch.setenv(ALLOW_PRIVATE_NETWORK_ENV, str(allowed))
    api.body = '{"type": "object", "required": ["internal-answer"]}'
    with open("fixtures/lint/valid.odcs.yaml") as f:
        response = client.post("/lint", params={"schema": f"{api.url}/schema.json"}, content=f.read())

    assert ("internal-answer" in response.text) is allowed
    assert bool(api.paths) is allowed
    assert ("may not reach a private network address" in response.text) is not allowed


def test_a_schema_url_on_the_operators_own_private_platform_is_read(api, monkeypatch):
    monkeypatch.delenv(ALLOW_PRIVATE_NETWORK_ENV, raising=False)
    monkeypatch.setenv("ENTROPY_DATA_HOST", api.url)
    api.body = '{"type": "object"}'
    contract = _api_contract("https://api.example.com/orders")
    response = client.post("/lint", params={"schema": f"{api.url}/schema.json"}, content=contract)

    assert response.json()["result"] == "passed"


@pytest.mark.parametrize("endpoint", ["/export?format=odcs", "/lint", "/test"])
@pytest.mark.parametrize("place", ["field", "definition", "nested"])
def test_a_posted_dcs_contract_cannot_reference_a_file(tmp_path, endpoint, place):
    secret = tmp_path / "application.yaml"
    secret.write_text("database:\n  description: server-secret\n  type: string\n")
    reference = {"$ref": f"file://{secret}#/database"}
    fields = {
        "field": {"id": reference},
        "definition": {"id": {"$ref": "#/definitions/id"}},
        "nested": {"ids": {"type": "array", "items": {"type": "record", "fields": {"id": reference}}}},
    }[place]
    contract = {
        "dataContractSpecification": "1.1.0",
        "id": "x",
        "info": {"title": "x", "version": "1.0.0"},
        "servers": {"production": {"type": "kafka", "host": "localhost:1", "topic": "t", "format": "json"}},
        "models": {"orders": {"type": "table", "fields": fields}},
        "definitions": {"id": reference if place == "definition" else {"type": "string"}},
    }

    response = client.post(endpoint, content=json.dumps(contract), headers={"Content-Type": "application/yaml"})

    assert "server-secret" not in response.text
    assert "local file" in response.text


def test_the_checks_before_a_test_do_not_open_a_file_a_posted_dcs_contract_references(tmp_path, monkeypatch):
    """They parse the contract too, and opening the file alone can block the request, for a FIFO."""
    opened = []
    monkeypatch.setattr(dcs_importer, "_resolve_file_ref", opened.append)
    secret = tmp_path / "application.yaml"
    secret.write_text("database:\n  description: server-secret\n  type: string\n")
    contract = {
        "dataContractSpecification": "1.1.0",
        "id": "x",
        "info": {"title": "x", "version": "1.0.0"},
        "servers": {"production": {"type": "postgres", "host": "localhost", "port": 1, "database": "x", "schema": "x"}},
        "models": {"orders": {"type": "table", "fields": {"id": {"$ref": f"file://{secret}#/database"}}}},
    }

    response = client.post("/test", content=json.dumps(contract), headers={"Content-Type": "application/yaml"})

    assert opened == []
    assert response.status_code == 422
    assert "local file" in response.json()["detail"]
