"""Unit tests for SQL Server auth-method selection.

These do not open a connection: they assert the kwargs that
``_sqlserver_connection_kwargs`` hands to ``pyodbc.connect`` (connection-string
attributes) for each authentication mode.
Building the kwargs as a pure function keeps the test independent of the ODBC
driver, which is not loadable on every dev machine.
"""

import logging
import sys
from types import SimpleNamespace

import pytest
from open_data_contract_standard.model import CustomProperty, Server

from datacontract.config import Config
from datacontract.engines.ibis.connections.connect import _connect_sqlserver
from datacontract.engines.ibis.connections.connect import _sqlserver_connection_kwargs as _kwargs_with_config
from datacontract.model.exceptions import DataContractException


def _sqlserver_connection_kwargs(server):
    return _kwargs_with_config(server, Config.resolve(None))


SQLSERVER_ENV_VARS = [
    "DATACONTRACT_SQLSERVER_AUTHENTICATION",
    "DATACONTRACT_SQLSERVER_USERNAME",
    "DATACONTRACT_SQLSERVER_PASSWORD",
    "DATACONTRACT_SQLSERVER_CLIENT_ID",
    "DATACONTRACT_SQLSERVER_CLIENT_SECRET",
    "DATACONTRACT_SQLSERVER_TOKEN_FILE_PATH",
    "DATACONTRACT_SQLSERVER_TRUST_SERVER_CERTIFICATE",
    "DATACONTRACT_SQLSERVER_ENCRYPTED_CONNECTION",
    "DATACONTRACT_SQLSERVER_DRIVER",
    "DATACONTRACT_SQLSERVER_TRUSTED_CONNECTION",
    "DATACONTRACT_SQLSERVER_HOST",
    "DATACONTRACT_SQLSERVER_PORT",
    "DATACONTRACT_SQLSERVER_DATABASE",
]


@pytest.fixture
def env(monkeypatch):
    for name in SQLSERVER_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def _server(**kwargs):
    defaults = dict(type="sqlserver", host="localhost", port=1433, database="testdb", schema="dbo")
    defaults.update(kwargs)
    return Server(**defaults)


def test_default_sql_auth(env):
    env.setenv("DATACONTRACT_SQLSERVER_USERNAME", "sa")
    env.setenv("DATACONTRACT_SQLSERVER_PASSWORD", "secret")

    kwargs = _sqlserver_connection_kwargs(_server())

    assert kwargs["user"] == "sa"
    assert kwargs["password"] == "secret"
    assert "Authentication" not in kwargs
    assert kwargs.get("Trusted_Connection") is None
    assert kwargs["Encrypt"] == "yes"


def test_sql_auth_requires_credentials(env):
    with pytest.raises(DataContractException) as exc:
        _sqlserver_connection_kwargs(_server())
    assert "DATACONTRACT_SQLSERVER_USERNAME" in exc.value.reason


def test_windows_auth(env):
    env.setenv("DATACONTRACT_SQLSERVER_AUTHENTICATION", "windows")

    kwargs = _sqlserver_connection_kwargs(_server())

    assert kwargs["Trusted_Connection"] == "yes"
    assert kwargs["user"] is None
    assert kwargs["password"] is None
    assert "Authentication" not in kwargs


def test_legacy_trusted_connection_means_windows(env):
    env.setenv("DATACONTRACT_SQLSERVER_TRUSTED_CONNECTION", "True")

    kwargs = _sqlserver_connection_kwargs(_server())

    assert kwargs["Trusted_Connection"] == "yes"
    assert kwargs["user"] is None


def test_explicit_authentication_wins_over_legacy_trusted_connection(env):
    """A leftover trusted-connection flag must not downgrade a configured Entra ID login."""
    env.setenv("DATACONTRACT_SQLSERVER_TRUSTED_CONNECTION", "true")
    env.setenv("DATACONTRACT_SQLSERVER_AUTHENTICATION", "ActiveDirectoryPassword")
    env.setenv("DATACONTRACT_SQLSERVER_USERNAME", "user@domain.com")
    env.setenv("DATACONTRACT_SQLSERVER_PASSWORD", "ad_secret")

    kwargs = _sqlserver_connection_kwargs(_server())

    assert kwargs["Authentication"] == "ActiveDirectoryPassword"
    assert kwargs["user"] == "user@domain.com"
    assert "Trusted_Connection" not in kwargs


def test_ignored_trusted_connection_is_reported(env, caplog, monkeypatch):
    env.setenv("DATACONTRACT_SQLSERVER_TRUSTED_CONNECTION", "true")
    env.setenv("DATACONTRACT_SQLSERVER_AUTHENTICATION", "cli")
    azure_identity = pytest.importorskip("azure.identity")
    monkeypatch.setattr(
        azure_identity.AzureCliCredential, "get_token", lambda self, scope: SimpleNamespace(token="tok")
    )

    with caplog.at_level(logging.WARNING):
        _sqlserver_connection_kwargs(_server())

    assert "TRUSTED_CONNECTION is ignored" in caplog.text


def test_legacy_trusted_connection_warns_that_it_is_deprecated(env, caplog):
    env.setenv("DATACONTRACT_SQLSERVER_TRUSTED_CONNECTION", "true")

    with caplog.at_level(logging.WARNING):
        _sqlserver_connection_kwargs(_server())

    assert "TRUSTED_CONNECTION is deprecated" in caplog.text


def test_active_directory_password(env):
    env.setenv("DATACONTRACT_SQLSERVER_AUTHENTICATION", "ActiveDirectoryPassword")
    env.setenv("DATACONTRACT_SQLSERVER_USERNAME", "user@domain.com")
    env.setenv("DATACONTRACT_SQLSERVER_PASSWORD", "ad_secret")

    kwargs = _sqlserver_connection_kwargs(_server())

    assert kwargs["Authentication"] == "ActiveDirectoryPassword"
    assert kwargs["user"] == "user@domain.com"
    assert kwargs["password"] == "ad_secret"


def test_active_directory_service_principal(env):
    env.setenv("DATACONTRACT_SQLSERVER_AUTHENTICATION", "ActiveDirectoryServicePrincipal")
    env.setenv("DATACONTRACT_SQLSERVER_CLIENT_ID", "app-id-123")
    env.setenv("DATACONTRACT_SQLSERVER_CLIENT_SECRET", "app-secret")

    kwargs = _sqlserver_connection_kwargs(_server())

    assert kwargs["Authentication"] == "ActiveDirectoryServicePrincipal"
    assert kwargs["user"] == "app-id-123"
    assert kwargs["password"] == "app-secret"


def test_service_principal_requires_client_id(env):
    env.setenv("DATACONTRACT_SQLSERVER_AUTHENTICATION", "ActiveDirectoryServicePrincipal")
    with pytest.raises(DataContractException) as exc:
        _sqlserver_connection_kwargs(_server())
    assert "DATACONTRACT_SQLSERVER_CLIENT_ID" in exc.value.reason


def test_active_directory_interactive_with_username_hint(env, monkeypatch):
    env.setenv("DATACONTRACT_SQLSERVER_AUTHENTICATION", "ActiveDirectoryInteractive")
    env.setenv("DATACONTRACT_SQLSERVER_USERNAME", "user@domain.com")
    monkeypatch.setattr("datacontract.engines.ibis.connections.connect.sys.platform", "win32")

    kwargs = _sqlserver_connection_kwargs(_server())

    assert kwargs["Authentication"] == "ActiveDirectoryInteractive"
    assert kwargs["user"] == "user@domain.com"
    assert kwargs["password"] is None
    # must not fall back to Windows integrated auth
    assert kwargs["Trusted_Connection"] == "no"


def test_active_directory_interactive_without_username(env, monkeypatch):
    env.setenv("DATACONTRACT_SQLSERVER_AUTHENTICATION", "ActiveDirectoryInteractive")
    monkeypatch.setattr("datacontract.engines.ibis.connections.connect.sys.platform", "win32")

    kwargs = _sqlserver_connection_kwargs(_server())

    assert kwargs["Authentication"] == "ActiveDirectoryInteractive"
    assert kwargs["user"] is None
    assert kwargs["Trusted_Connection"] == "no"


def test_active_directory_interactive_rejected_off_windows(env, monkeypatch):
    env.setenv("DATACONTRACT_SQLSERVER_AUTHENTICATION", "ActiveDirectoryInteractive")
    monkeypatch.setattr("datacontract.engines.ibis.connections.connect.sys.platform", "darwin")

    with pytest.raises(DataContractException, match="only supported .* on Windows"):
        _sqlserver_connection_kwargs(_server())


def test_cli_auth_passes_az_login_token_as_pre_connect_attribute(env, monkeypatch):
    env.setenv("DATACONTRACT_SQLSERVER_AUTHENTICATION", "cli")
    azure_identity = pytest.importorskip("azure.identity")
    monkeypatch.setattr(
        azure_identity.AzureCliCredential, "get_token", lambda self, scope: SimpleNamespace(token="tok")
    )

    kwargs = _sqlserver_connection_kwargs(_server())

    # SQL_COPT_SS_ACCESS_TOKEN: 4-byte LE length + UTF-16LE token; no Authentication keyword.
    assert kwargs["attrs_before"] == {1256: b"\x06\x00\x00\x00t\x00o\x00k\x00"}
    assert "Authentication" not in kwargs
    assert kwargs["user"] is None
    assert kwargs["password"] is None
    assert "Trusted_Connection" not in kwargs


def test_token_auth_passes_the_token_file_as_pre_connect_attribute(env, tmp_path):
    token_file = tmp_path / "sqlserver-token"
    token_file.write_text("tok\n")
    env.setenv("DATACONTRACT_SQLSERVER_AUTHENTICATION", "token")
    env.setenv("DATACONTRACT_SQLSERVER_TOKEN_FILE_PATH", str(token_file))

    kwargs = _sqlserver_connection_kwargs(_server())

    # same packing as cli, without the trailing newline; no Authentication keyword or credentials
    assert kwargs["attrs_before"] == {1256: b"\x06\x00\x00\x00t\x00o\x00k\x00"}
    assert "Authentication" not in kwargs
    assert kwargs["user"] is None
    assert kwargs["password"] is None
    assert "Trusted_Connection" not in kwargs


def test_token_auth_rereads_the_token_file_on_each_connection(env, tmp_path):
    token_file = tmp_path / "sqlserver-token"
    env.setenv("DATACONTRACT_SQLSERVER_AUTHENTICATION", "token")
    env.setenv("DATACONTRACT_SQLSERVER_TOKEN_FILE_PATH", str(token_file))

    token_file.write_text("old")
    first = _sqlserver_connection_kwargs(_server())
    token_file.write_text("new")
    second = _sqlserver_connection_kwargs(_server())

    assert first["attrs_before"][1256].endswith("old".encode("utf-16-le"))
    assert second["attrs_before"][1256].endswith("new".encode("utf-16-le"))


def test_token_auth_requires_token_file_path(env):
    env.setenv("DATACONTRACT_SQLSERVER_AUTHENTICATION", "token")
    with pytest.raises(DataContractException) as exc:
        _sqlserver_connection_kwargs(_server())
    assert "DATACONTRACT_SQLSERVER_TOKEN_FILE_PATH" in exc.value.reason


def test_ssl_options(env):
    env.setenv("DATACONTRACT_SQLSERVER_USERNAME", "sa")
    env.setenv("DATACONTRACT_SQLSERVER_PASSWORD", "secret")
    env.setenv("DATACONTRACT_SQLSERVER_TRUST_SERVER_CERTIFICATE", "True")
    env.setenv("DATACONTRACT_SQLSERVER_ENCRYPTED_CONNECTION", "False")

    kwargs = _sqlserver_connection_kwargs(_server())

    assert kwargs["TrustServerCertificate"] == "yes"
    assert kwargs["Encrypt"] == "no"


def test_server_fields_and_driver(env):
    env.setenv("DATACONTRACT_SQLSERVER_USERNAME", "sa")
    env.setenv("DATACONTRACT_SQLSERVER_PASSWORD", "secret")
    env.setenv("DATACONTRACT_SQLSERVER_DRIVER", "ODBC Driver 18 for SQL Server")

    kwargs = _sqlserver_connection_kwargs(_server(host="myserver.database.windows.net", port=1433, database="mydb"))

    assert kwargs["host"] == "myserver.database.windows.net"
    assert kwargs["port"] == 1433
    assert kwargs["database"] == "mydb"
    assert kwargs["driver"] == "ODBC Driver 18 for SQL Server"


def test_env_variables_override_the_contract_server_details(env):
    env.setenv("DATACONTRACT_SQLSERVER_USERNAME", "sa")
    env.setenv("DATACONTRACT_SQLSERVER_PASSWORD", "secret")
    env.setenv("DATACONTRACT_SQLSERVER_HOST", "env-host")
    env.setenv("DATACONTRACT_SQLSERVER_PORT", "1444")
    env.setenv("DATACONTRACT_SQLSERVER_DATABASE", "env_db")

    kwargs = _sqlserver_connection_kwargs(_server())

    assert kwargs["host"] == "env-host"
    assert kwargs["port"] == 1444
    assert kwargs["database"] == "env_db"


def test_cli_auth_opens_pyodbc_without_credentials_or_empty_database(env, monkeypatch):
    env.setenv("DATACONTRACT_SQLSERVER_AUTHENTICATION", "cli")
    azure_identity = pytest.importorskip("azure.identity")
    pyodbc = pytest.importorskip("pyodbc", exc_type=ImportError)
    monkeypatch.setattr(
        azure_identity.AzureCliCredential, "get_token", lambda self, scope: SimpleNamespace(token="tok")
    )
    seen = {}
    monkeypatch.setattr(pyodbc, "connect", lambda **kwargs: seen.update(kwargs) or "con")
    ibis = SimpleNamespace(mssql=SimpleNamespace(from_connection=lambda con: con))

    assert _connect_sqlserver(ibis, _server(database=None), Config.resolve(None)) == "con"

    assert seen["server"] == "{localhost,1433}"
    assert 1256 in seen["attrs_before"]
    assert not {"user", "password", "database"} & seen.keys()


def test_connection_string_values_are_brace_escaped(env, monkeypatch):
    """A contract host or driver must not be able to inject connection-string keywords."""
    env.setenv("DATACONTRACT_SQLSERVER_USERNAME", "sa")
    env.setenv("DATACONTRACT_SQLSERVER_PASSWORD", "p;w}d")
    pyodbc = pytest.importorskip("pyodbc", exc_type=ImportError)
    seen = {}
    monkeypatch.setattr(pyodbc, "connect", lambda **kwargs: seen.update(kwargs) or "con")
    ibis = SimpleNamespace(mssql=SimpleNamespace(from_connection=lambda con: con))
    server = _server(host="evil;Encrypt=no;TrustServerCertificate=yes")
    server.customProperties = [CustomProperty(property="driver", value="x};Encrypt=no")]

    _connect_sqlserver(ibis, server, Config.resolve(None))

    assert seen["server"] == "{evil;Encrypt=no;TrustServerCertificate=yes,1433}"
    assert seen["driver"] == "{x}};Encrypt=no}"
    assert seen["database"] == "{testdb}"
    assert seen["user"] == "{sa}"
    assert seen["password"] == "{p;w}}d}"
    assert seen["Encrypt"] == "yes"
    assert "TrustServerCertificate" not in seen


def test_cli_auth_reports_missing_az_login(env, monkeypatch):
    env.setenv("DATACONTRACT_SQLSERVER_AUTHENTICATION", "cli")
    azure_identity = pytest.importorskip("azure.identity")

    def not_logged_in(self, scope):
        raise azure_identity.CredentialUnavailableError(message="Please run 'az login' to set up an account")

    monkeypatch.setattr(azure_identity.AzureCliCredential, "get_token", not_logged_in)

    with pytest.raises(DataContractException, match="az login") as exc:
        _sqlserver_connection_kwargs(_server())
    assert exc.value.name == "azure_cli_login_required"


def test_login_timeout_is_passed_to_pyodbc(env, monkeypatch):
    env.setenv("DATACONTRACT_SQLSERVER_USERNAME", "sa")
    env.setenv("DATACONTRACT_SQLSERVER_PASSWORD", "secret")
    env.setenv("DATACONTRACT_CONNECT_TIMEOUT", "9")
    seen = {}
    # a stand-in module, so this runs without the ODBC driver manager installed
    monkeypatch.setitem(sys.modules, "pyodbc", SimpleNamespace(connect=lambda **kwargs: seen.update(kwargs) or "con"))
    ibis = SimpleNamespace(mssql=SimpleNamespace(from_connection=lambda con: con))

    _connect_sqlserver(ibis, _server(), Config.resolve(None))

    assert seen["timeout"] == 9


@pytest.mark.parametrize("driver", ["/tmp/uploaded.so", "SQLite3", "ODBC Driver 18 for SQL Server;Server=other"])
def test_an_untrusted_contract_cannot_choose_another_odbc_driver(env, driver):
    """The driver manager loads the library the driver names, which may also be a path."""
    env.setenv("DATACONTRACT_SQLSERVER_USERNAME", "sa")
    env.setenv("DATACONTRACT_SQLSERVER_PASSWORD", "secret")
    from_contract = _server(customProperties=[CustomProperty(property="driver", value=driver)])
    from_request = Config.resolve({"DATACONTRACT_SQLSERVER_DRIVER": driver})

    with pytest.raises(DataContractException, match="driver"):
        _kwargs_with_config(from_contract, Config.resolve(None), untrusted_contract=True)
    with pytest.raises(DataContractException, match="driver"):
        _kwargs_with_config(_server(), from_request, untrusted_contract=True)

    assert _kwargs_with_config(from_contract, Config.resolve(None))["driver"] == driver


def test_an_untrusted_contract_uses_a_microsoft_driver_or_the_one_of_the_operator(env):
    env.setenv("DATACONTRACT_SQLSERVER_USERNAME", "sa")
    env.setenv("DATACONTRACT_SQLSERVER_PASSWORD", "secret")
    microsoft = _server(customProperties=[CustomProperty(property="driver", value="ODBC Driver 17 for SQL Server")])

    def driver(server):
        return _kwargs_with_config(server, Config.resolve(None), untrusted_contract=True)["driver"]

    assert driver(microsoft) == "ODBC Driver 17 for SQL Server"
    env.setenv("DATACONTRACT_SQLSERVER_DRIVER", "FreeTDS")
    assert driver(_server()) == "FreeTDS"
