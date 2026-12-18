import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from datacontract.cli import app
from datacontract.command_edit import (
    BUNDLED_EDITOR_ASSETS_DIR,
    EDITOR_CAPABILITY_HEADER,
    EDITOR_CAPABILITY_QUERY,
    create_app,
    editor_ai_config,
    local_copy_filename,
    resolve_editor_assets_url,
)

YAML_CONTENT = """apiVersion: v3.1.0
kind: DataContract
id: orders
name: Orders
version: 1.0.0
status: active
"""
EDITOR_TOKEN = "test-editor-capability"


@pytest.fixture
def contract_file(tmp_path) -> Path:
    file_path = tmp_path / "datacontract.yaml"
    file_path.write_text(YAML_CONTENT, encoding="utf-8")
    return file_path


@pytest.fixture
def client(contract_file) -> TestClient:
    return _editor_client(contract_file)


def _editor_client(contract_file: Path, **app_kwargs) -> TestClient:
    edit_app = create_app(contract_file, capability_token=EDITOR_TOKEN, **app_kwargs)
    return TestClient(edit_app, headers={EDITOR_CAPABILITY_HEADER: EDITOR_TOKEN})


def test_edit_offers_to_initialize_a_missing_file(tmp_path):
    runner = CliRunner()
    file_path = tmp_path / "new.yaml"
    with (
        patch("datacontract.command_edit.secrets.token_urlsafe", return_value=EDITOR_TOKEN),
        patch("uvicorn.run") as mock_run,
    ):
        result = runner.invoke(app, ["edit", str(file_path), "--no-open"], input="y\n")
    assert result.exit_code == 0
    # the file is initialized with the init template before the editor starts
    assert "apiVersion" in file_path.read_text(encoding="utf-8")
    assert f"?{EDITOR_CAPABILITY_QUERY}={EDITOR_TOKEN}" in result.output
    mock_run.assert_called_once()


def test_edit_aborts_when_initialization_is_declined(tmp_path):
    runner = CliRunner()
    file_path = tmp_path / "missing.yaml"
    result = runner.invoke(app, ["edit", str(file_path), "--no-open"], input="n\n")
    assert result.exit_code == 1
    assert "datacontract init" in result.output
    assert not file_path.exists()


def test_edit_downloads_a_local_copy_of_a_url(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    url = "https://example.com/contracts/orders.yaml"
    with (
        patch("datacontract.command_edit.fetch_resource", return_value=YAML_CONTENT) as mock_fetch,
        patch("uvicorn.run") as mock_run,
    ):
        result = runner.invoke(app, ["edit", url, "--no-open"], input="y\n")
    assert result.exit_code == 0
    mock_fetch.assert_called_once_with(url, None)
    assert (tmp_path / "orders.yaml").read_text(encoding="utf-8") == YAML_CONTENT
    # saving in the editor goes to the local copy, not back to the URL
    assert "local copy" in result.output
    mock_run.assert_called_once()


def test_edit_downloads_a_url_with_the_entropy_data_api_key(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ENTROPY_DATA_API_KEY", "secret-key")
    monkeypatch.delenv("DATAMESH_MANAGER_API_KEY", raising=False)
    monkeypatch.delenv("DATACONTRACT_MANAGER_API_KEY", raising=False)
    runner = CliRunner()
    url = "https://app.entropy-data.com/contracts/orders.yaml"
    response = MagicMock(status_code=200, text=YAML_CONTENT)
    with patch("datacontract.lint.urls.requests.get", return_value=response) as mock_get, patch("uvicorn.run"):
        result = runner.invoke(app, ["edit", url, "--no-open"], input="y\n")
    assert result.exit_code == 0
    mock_get.assert_called_once()
    assert mock_get.call_args.kwargs["headers"]["x-api-key"] == "secret-key"
    assert (tmp_path / "orders.yaml").read_text(encoding="utf-8") == YAML_CONTENT


def test_edit_aborts_when_local_copy_of_a_url_is_declined(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    with patch("datacontract.command_edit.fetch_resource") as mock_fetch:
        result = runner.invoke(app, ["edit", "https://example.com/orders.yaml", "--no-open"], input="n\n")
    assert result.exit_code == 1
    mock_fetch.assert_not_called()
    assert not (tmp_path / "orders.yaml").exists()


def test_edit_asks_before_overwriting_an_existing_local_copy(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    existing = tmp_path / "orders.yaml"
    existing.write_text("local changes", encoding="utf-8")
    runner = CliRunner()
    with patch("datacontract.command_edit.fetch_resource") as mock_fetch:
        result = runner.invoke(app, ["edit", "https://example.com/orders.yaml", "--no-open"], input="y\nn\n")
    assert result.exit_code == 1
    mock_fetch.assert_not_called()
    assert existing.read_text(encoding="utf-8") == "local changes"


def test_local_copy_filename():
    assert local_copy_filename("https://example.com/contracts/orders.yaml") == "orders.yaml"
    assert local_copy_filename("https://example.com/contracts/orders.yml?version=2") == "orders.yml"
    assert local_copy_filename("https://example.com/orders%20v2.yaml") == "orders v2.yaml"
    # URLs without a YAML filename fall back to the default
    assert local_copy_filename("https://example.com/api/contracts/12345") == "datacontract.yaml"
    assert local_copy_filename("https://example.com/") == "datacontract.yaml"


def test_index_serves_editor_page(client, contract_file):
    response = client.get("/")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    # assets must be loaded same-origin (proxied), otherwise Monaco workers fail
    assert "/editor/datacontract-editor.es.js" in response.text
    assert "/editor/datacontract-editor.css" in response.text
    assert f"/api/files/{contract_file.name}" in response.text
    # embedded mode: no file menu (New/Load Example/Open), the filename is shown in the header
    assert "mode: 'EMBEDDED'" in response.text
    assert "showDelete: false" in response.text
    assert f"titlePrefix = {json.dumps(contract_file.name)}" in response.text
    # cancel reverts to the file on disk
    assert "onCancel" in response.text
    # the editor's test runner must point back to this server
    assert "dataContractCliApiServerUrl: window.location.origin" in response.text
    assert f"apiKey: {json.dumps(EDITOR_TOKEN)}" in response.text
    assert f"'X-API-KEY': {json.dumps(EDITOR_TOKEN)}" in response.text
    assert "window.history.replaceState" in response.text
    # saving must give feedback via the editor's toast notifications
    assert "addNotification" in response.text
    assert "type: 'success'" in response.text
    assert "type: 'error'" in response.text


def test_index_without_language_leaves_the_editor_default(client):
    response = client.get("/")
    assert "locale: " not in response.text
    assert '<html lang="en">' in response.text
    assert '"Saved " + ' in response.text


def test_index_with_language_passes_the_locale_to_the_editor(contract_file):
    response = _editor_client(contract_file, language="sv").get("/")
    assert 'locale: "sv",' in response.text
    assert '<html lang="sv">' in response.text
    assert '"Sparade " + ' in response.text


def test_edit_rejects_an_unsupported_language(contract_file):
    result = CliRunner().invoke(app, ["edit", str(contract_file), "--language", "xx", "--no-open"])
    assert result.exit_code == 1
    assert "Unsupported language 'xx'" in result.stdout


def test_index_without_ai_config(client, monkeypatch):
    monkeypatch.delenv("DATACONTRACT_EDITOR_AI_ENDPOINT", raising=False)
    assert "ai: " not in client.get("/").text


def test_index_with_ai_config_from_env(client, monkeypatch):
    monkeypatch.setenv("DATACONTRACT_EDITOR_AI_PROVIDER", "anthropic")
    monkeypatch.setenv("DATACONTRACT_EDITOR_AI_ENDPOINT", "https://example.com/v1/messages")
    monkeypatch.setenv("DATACONTRACT_EDITOR_AI_API_KEY", "secret")
    monkeypatch.setenv("DATACONTRACT_EDITOR_AI_MODEL", "claude-haiku-4-5")
    monkeypatch.setenv("DATACONTRACT_EDITOR_AI_AUTH_HEADER", "x-api-key")
    expected = {
        "enabled": True,
        "provider": "anthropic",
        "endpoint": "https://example.com/v1/messages",
        "apiKey": "secret",
        "model": "claude-haiku-4-5",
        "authHeader": "x-api-key",
    }
    assert editor_ai_config() == expected
    assert f"ai: {json.dumps(expected)}," in client.get("/").text


def test_editor_ai_config_requires_endpoint(monkeypatch):
    monkeypatch.delenv("DATACONTRACT_EDITOR_AI_ENDPOINT", raising=False)
    monkeypatch.setenv("DATACONTRACT_EDITOR_AI_API_KEY", "secret")
    assert editor_ai_config() is None
    monkeypatch.setenv("DATACONTRACT_EDITOR_AI_ENDPOINT", "https://example.com/v1/chat/completions")
    assert editor_ai_config() == {
        "enabled": True,
        "endpoint": "https://example.com/v1/chat/completions",
        "apiKey": "secret",
    }


def test_health(client):
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_config(client, contract_file):
    response = client.get("/api/config")
    assert response.status_code == 200
    assert response.json() == {
        "mode": "CLI",
        "filename": contract_file.name,
        "filepath": str(contract_file),
    }


def test_read_file(client):
    response = client.get("/api/files/datacontract.yaml")
    assert response.status_code == 200
    assert "text/yaml" in response.headers["content-type"]
    assert response.text == YAML_CONTENT


def test_write_file(client, contract_file):
    updated = YAML_CONTENT.replace("version: 1.0.0", "version: 1.1.0")
    response = client.put(
        "/api/files/datacontract.yaml",
        content=updated,
        headers={
            "Content-Type": "text/yaml",
            "Origin": "http://testserver",
            "Sec-Fetch-Site": "same-origin",
        },
    )
    assert response.status_code == 200
    assert response.json() == {"success": True, "filename": "datacontract.yaml"}
    assert contract_file.read_text(encoding="utf-8") == updated


def test_read_other_file_is_forbidden(client):
    response = client.get("/api/files/other.yaml")
    assert response.status_code == 403


def test_write_other_file_is_forbidden(client, contract_file):
    response = client.put("/api/files/other.yaml", content="malicious")
    assert response.status_code == 403
    assert contract_file.read_text(encoding="utf-8") == YAML_CONTENT


def test_test_endpoint_is_available(client):
    # the edit server doubles as the editor's test runner
    response = client.post("/test", content="invalid: [yaml", headers={"Content-Type": "text/plain"})
    assert response.status_code == 200
    assert response.json()["result"] == "failed"


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/"),
        ("GET", "/editor/datacontract-editor.css"),
        ("GET", "/openapi.json"),
        ("GET", "/api/health"),
        ("GET", "/api/config"),
        ("GET", "/api/files/datacontract.yaml"),
        ("PUT", "/api/files/datacontract.yaml"),
        ("POST", "/test"),
    ],
)
def test_every_editor_route_requires_the_capability(contract_file, method, path):
    client = TestClient(create_app(contract_file, capability_token=EDITOR_TOKEN))
    response = client.request(method, path, content="invalid: [yaml")

    assert response.status_code == 401


def test_wrong_editor_capability_is_forbidden(contract_file):
    client = TestClient(create_app(contract_file, capability_token=EDITOR_TOKEN))

    response = client.get("/api/health", headers={EDITOR_CAPABILITY_HEADER: "wrong"})

    assert response.status_code == 403


def test_launch_query_does_not_authorize_state_changes(contract_file):
    client = TestClient(create_app(contract_file, capability_token=EDITOR_TOKEN))

    response = client.post(
        "/test",
        params={EDITOR_CAPABILITY_QUERY: EDITOR_TOKEN},
        content="invalid: [yaml",
        headers={"Content-Type": "text/plain"},
    )

    assert response.status_code == 401


def test_launch_capability_becomes_a_strict_cookie(contract_file):
    client = TestClient(create_app(contract_file, capability_token=EDITOR_TOKEN))

    response = client.get("/", params={EDITOR_CAPABILITY_QUERY: EDITOR_TOKEN})

    assert response.status_code == 200
    assert "httponly" in response.headers["set-cookie"].lower()
    assert "samesite=strict" in response.headers["set-cookie"].lower()
    assert client.get("/editor/datacontract-editor.css").status_code == 200
    assert client.get("/api/health").status_code == 200


def test_host_header_is_pinned_to_the_editor_url(contract_file):
    client = _editor_client(contract_file)

    response = client.get("/", headers={"Host": "attacker.example"})

    assert response.status_code == 400


@pytest.mark.parametrize(
    "hostile_header",
    [
        {"Origin": "https://attacker.example"},
        {"Sec-Fetch-Site": "cross-site"},
    ],
)
def test_cross_site_file_write_is_forbidden(contract_file, hostile_header):
    client = _editor_client(contract_file)
    updated = YAML_CONTENT.replace("version: 1.0.0", "version: 1.1.0")

    response = client.put("/api/files/datacontract.yaml", content=updated, headers=hostile_header)

    assert response.status_code == 403
    assert contract_file.read_text(encoding="utf-8") == YAML_CONTENT


def test_cross_origin_simple_test_post_is_unauthorized(contract_file):
    client = TestClient(create_app(contract_file, capability_token=EDITOR_TOKEN))

    response = client.post(
        "/test",
        content="invalid: [yaml",
        headers={"Content-Type": "text/plain", "Origin": "https://attacker.example"},
    )

    assert response.status_code == 401


def test_editor_assets_are_proxied_and_cached(contract_file):
    upstream_response = MagicMock()
    upstream_response.status_code = 200
    upstream_response.content = b"console.log('editor');"
    upstream_response.headers = {"content-type": "application/javascript; charset=utf-8"}

    client = _editor_client(contract_file, editor_assets_url="https://example.com/editor/dist/")
    with patch("requests.get", return_value=upstream_response) as mock_get:
        response = client.get("/editor/datacontract-editor.es.js")
        assert response.status_code == 200
        assert response.content == b"console.log('editor');"
        assert "application/javascript" in response.headers["content-type"]
        mock_get.assert_called_once_with("https://example.com/editor/dist/datacontract-editor.es.js", timeout=30)

        # second request is served from the cache
        response = client.get("/editor/datacontract-editor.es.js")
        assert response.status_code == 200
        assert mock_get.call_count == 1


def test_resolve_editor_assets_url():
    # no version and no URL means the bundled assets are used
    assert resolve_editor_assets_url(None, None) is None
    assert resolve_editor_assets_url("latest", None) == "https://cdn.jsdelivr.net/npm/datacontract-editor@latest/dist"
    assert resolve_editor_assets_url("0.1.9", None) == "https://cdn.jsdelivr.net/npm/datacontract-editor@0.1.9/dist"
    # an explicit assets URL takes precedence over the version
    assert resolve_editor_assets_url("0.1.9", "https://example.com/editor/dist") == "https://example.com/editor/dist"


def test_bundled_editor_assets_are_shipped_with_the_package():
    # the editor must work offline, without loading anything from a CDN
    assert (BUNDLED_EDITOR_ASSETS_DIR / "datacontract-editor.es.js").is_file()
    assert (BUNDLED_EDITOR_ASSETS_DIR / "datacontract-editor.css").is_file()


def test_editor_assets_are_served_from_bundled_files_without_network(contract_file):
    client = _editor_client(contract_file)
    with patch("requests.get") as mock_get:
        response = client.get("/editor/datacontract-editor.es.js")
        assert response.status_code == 200
        assert "javascript" in response.headers["content-type"]
        response = client.get("/editor/datacontract-editor.css")
        assert response.status_code == 200
        assert "text/css" in response.headers["content-type"]
        mock_get.assert_not_called()


def test_missing_local_editor_asset_returns_404(contract_file, tmp_path):
    client = _editor_client(contract_file, editor_assets_dir=tmp_path)
    response = client.get("/editor/does-not-exist.js")
    assert response.status_code == 404


def test_editor_assets_path_traversal_is_rejected(contract_file):
    client = _editor_client(contract_file)
    with patch("requests.get") as mock_get:
        response = client.get("/editor/..%2f..%2fsecrets.txt")
        assert response.status_code == 404
        mock_get.assert_not_called()


def test_the_editor_tests_a_local_file_of_its_user(client, tmp_path):
    (tmp_path / "data.csv").write_text("a\nx\n", encoding="utf-8")
    contract = f"""apiVersion: v3.1.0
kind: DataContract
id: a
version: 1.0.0
status: active
servers:
- {{server: s, type: local, path: {tmp_path}/data.csv, format: csv}}
schema:
- {{name: t, properties: [{{name: a, logicalType: string}}]}}
"""

    response = client.post("/test", content=contract, headers={"Content-Type": "application/yaml"})

    assert response.status_code == 200
    assert response.json()["result"] == "passed"
