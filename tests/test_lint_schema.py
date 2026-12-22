import json
from importlib import resources

import pytest
import requests
import responses
from jsonschema import validators
from responses import matchers

from datacontract.data_contract import DataContract
from datacontract.engines.http_api import BodyLimitExceeded, limited_body
from datacontract.lint import schema
from datacontract.lint.resolve import ODCS_SCHEMA_VERSIONS
from datacontract.lint.schema import fetch_schema
from datacontract.model.exceptions import DataContractException
from datacontract.model.run import ResultEnum

# odcs-3.1.0 has an en dash in a description: "camel case–the same"
ODCS_SCHEMA = "odcs-3.1.0.schema.json"

PLATFORM_SCHEMA_URL = "https://api.entropy-data.com/api/schemas/odcs-custom.schema.json"


@pytest.fixture
def _no_platform_env(monkeypatch):
    for name in (
        "ENTROPY_DATA_API_KEY",
        "ENTROPY_DATA_HOST",
        "DATAMESH_MANAGER_API_KEY",
        "DATAMESH_MANAGER_HOST",
        "DATACONTRACT_MANAGER_API_KEY",
        "DATACONTRACT_MANAGER_HOST",
    ):
        monkeypatch.delenv(name, raising=False)


@responses.activate
def test_a_schema_url_answering_with_an_error_fails_the_lint(_no_platform_env):
    """The error body is JSON, too; used as the schema it would accept every data contract."""
    responses.get(PLATFORM_SCHEMA_URL, status=403, json={"title": "Forbidden", "status": 403})

    run = DataContract(data_contract_file="fixtures/lint/invalid.odcs.yaml", schema_location=PLATFORM_SCHEMA_URL).lint()

    assert run.result == ResultEnum.error
    assert "Response status is 403" in run.checks[0].reason
    assert "ENTROPY_DATA_API_KEY" in run.checks[0].reason


@responses.activate
def test_a_platform_schema_url_is_fetched_with_the_api_key(_no_platform_env, monkeypatch):
    monkeypatch.setenv("ENTROPY_DATA_API_KEY", "test-key")
    responses.get(
        PLATFORM_SCHEMA_URL, json={"type": "object"}, match=[matchers.header_matcher({"x-api-key": "test-key"})]
    )

    assert fetch_schema(PLATFORM_SCHEMA_URL) == {"type": "object"}


@responses.activate
def test_another_schema_url_is_fetched_without_the_api_key(_no_platform_env, monkeypatch):
    monkeypatch.setenv("ENTROPY_DATA_API_KEY", "test-key")
    responses.get("https://example.com/schema.json", json={"type": "object"})

    fetch_schema("https://example.com/schema.json")

    assert "x-api-key" not in responses.calls[0].request.headers


@responses.activate
def test_a_redirect_is_not_followed_with_the_api_key(_no_platform_env, monkeypatch):
    monkeypatch.setenv("ENTROPY_DATA_API_KEY", "test-key")
    responses.get(PLATFORM_SCHEMA_URL, status=302, headers={"Location": "https://attacker.example/schema.json"})

    with pytest.raises(DataContractException, match="Response status is 302"):
        fetch_schema(PLATFORM_SCHEMA_URL)

    assert len(responses.calls) == 1


def test_fetch_schema_decodes_bundled_schema_as_utf8(monkeypatch, non_utf8_default_encoding):
    monkeypatch.setattr(schema, "DEFAULT_DATA_CONTRACT_SCHEMA", ODCS_SCHEMA)

    assert "camel case–the same" in json.dumps(fetch_schema(), ensure_ascii=False)


def test_fetch_schema_decodes_local_schema_as_utf8(non_utf8_default_encoding):
    location = str(resources.files("datacontract").joinpath("schemas", ODCS_SCHEMA))

    assert "camel case–the same" in json.dumps(fetch_schema(location), ensure_ascii=False)


@pytest.mark.parametrize("version", sorted(set(ODCS_SCHEMA_VERSIONS.values())))
def test_bundled_odcs_schema_is_valid_against_its_metaschema(version):
    bundled_schema = fetch_schema(resources.files("datacontract").joinpath("schemas", f"odcs-{version}.schema.json"))

    validators.validator_for(bundled_schema).check_schema(bundled_schema)


@responses.activate
def test_a_limited_schema_download_stops_at_2_mb():
    responses.get("https://example.com/schema.json", body=b" " * (2 * 1024 * 1024 + 1))

    with pytest.raises(DataContractException, match="the response is larger than 2 MB"):
        fetch_schema("https://example.com/schema.json", limited=True)


@responses.activate
def test_a_limited_schema_download_also_counts_the_body_of_a_redirect():
    responses.get(
        "https://example.com/schema.json",
        status=302,
        headers={"Location": "https://example.com/other.json"},
        body=b" " * (2 * 1024 * 1024 + 1),
    )
    responses.get("https://example.com/other.json", json={"type": "object"})

    with pytest.raises(DataContractException, match="the response is larger than 2 MB"):
        fetch_schema("https://example.com/schema.json", limited=True)


@responses.activate
def test_a_limited_schema_download_reads_a_schema_within_the_limits():
    responses.get("https://example.com/schema.json", json={"type": "object"})

    assert fetch_schema("https://example.com/schema.json", limited=True) == {"type": "object"}


@responses.activate
def test_a_body_that_takes_too_long_is_stopped():
    responses.get("https://example.com/schema.json", json={"type": "object"})

    with pytest.raises(BodyLimitExceeded, match="took longer than -1 seconds"):
        requests.get("https://example.com/schema.json", stream=True, hooks={"response": limited_body(1024, -1)})
