import json
import os
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml
from typer.testing import CliRunner

from datacontract.cli import app

runner = CliRunner()

# logging.basicConfig(level=logging.DEBUG, force=True)


def test_test_help():
    result = runner.invoke(app, ["test", "--help"])
    assert result.exit_code == 0


def test_file_does_not_exist():
    result = runner.invoke(app, ["test", "unknown.yaml"])
    assert result.exit_code == 1
    assert "The file 'unknown.yaml' does not \nexist." in result.stdout


def test_test_output_rejects_unknown_extension(tmp_path):
    result = runner.invoke(
        app,
        ["test", "--output", str(tmp_path / "test-results.txt"), "./fixtures/junit/datacontract.yaml"],
    )
    assert result.exit_code == 1
    assert "Cannot infer output format from extension '.txt'" in result.stdout


def test_test_schema_name_option_in_help():
    """Test that --schema-name option is available in test command help."""
    result = runner.invoke(app, ["test", "--help"], env={"COLUMNS": "200"})
    assert result.exit_code == 0
    plain_output = re.sub(r"\x1b\[[0-9;]*m", "", result.stdout)
    assert "--schema-name" in plain_output


def _write_multi_server_contract(tmp_path, servers: tuple[str, ...], amounts: dict[str, int] | None = None) -> Path:
    server_amounts = {"staging": 500, "production": -500}
    if amounts:
        server_amounts.update(amounts)
    for name in servers:
        (tmp_path / f"{name}.csv").write_text(f"amount\n{server_amounts[name]}\n", encoding="utf-8")
    contract = tmp_path / "contract.yaml"
    contract.write_text(
        yaml.safe_dump(
            {
                "apiVersion": "v3.1.0",
                "kind": "DataContract",
                "id": "test-server-selection",
                "name": "Test server selection",
                "version": "1.0.0",
                "status": "active",
                "servers": [
                    {"server": name, "type": "local", "format": "csv", "path": str(tmp_path / f"{name}.csv")}
                    for name in servers
                ],
                "schema": [
                    {
                        "name": "orders",
                        "properties": [
                            {"name": "amount", "logicalType": "integer", "logicalTypeOptions": {"minimum": 0}}
                        ],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    return contract


@pytest.mark.parametrize(
    ("selection", "exit_code", "reported_server"),
    [
        (None, 0, "staging"),
        ("production", 1, "production"),
    ],
)
def test_server_selection(tmp_path, selection, exit_code, reported_server):
    contract = _write_multi_server_contract(tmp_path, ("staging", "production"))
    report_path = tmp_path / "results.json"
    args = ["test", str(contract), "--output", str(report_path)]
    if selection is not None:
        args.extend(("--server", selection))
    result = runner.invoke(app, args)

    assert result.exit_code == exit_code, result.output
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["server"] == reported_server


@pytest.mark.parametrize(
    ("servers", "exit_code"),
    [
        (("staging", "production"), 1),
        (("production", "staging"), 1),
        (("staging",), 0),
    ],
)
def test_server_all_tests_every_server(tmp_path, servers, exit_code):
    contract = _write_multi_server_contract(tmp_path, servers)
    result = runner.invoke(app, ["test", str(contract), "--server", "all"])

    assert result.exit_code == exit_code, result.output
    positions = [result.output.index(f"Server: {name} (") for name in servers]
    assert positions == sorted(positions)
    assert "Data contract is valid." in result.output
    if "production" in servers:
        assert "Data contract is invalid, found the following errors:" in result.output


def test_server_all_keeps_failures_separate_per_server(tmp_path):
    contract = _write_multi_server_contract(
        tmp_path, ("staging", "production"), amounts={"staging": -100, "production": -500}
    )
    result = runner.invoke(app, ["test", str(contract), "--server", "all"])

    assert result.exit_code == 1, result.output
    assert "Server: staging (" in result.output
    assert "Server: production (" in result.output
    assert result.output.count("Data contract is invalid, found the following errors:") == 2
    assert "2 checks on amount" not in result.output


def test_server_all_rejects_output(tmp_path):
    contract = _write_multi_server_contract(tmp_path, ("staging", "production"))
    report_path = tmp_path / "results.json"
    result = runner.invoke(app, ["test", str(contract), "--server", "all", "--output", str(report_path)])

    assert result.exit_code == 1
    assert "--output cannot be used with --server all" in result.output
    assert not report_path.exists()


def test_server_all_invalid_contract_reports_validation_failure(tmp_path):
    contract = tmp_path / "invalid.yaml"
    contract.write_text("apiVersion: v3.1.0\nkind: DataContract\n", encoding="utf-8")
    result = runner.invoke(app, ["test", str(contract), "--server", "all"])

    assert result.exit_code == 1
    assert "Data contract is invalid, found the following errors:" in result.output


def test_server_all_without_servers_configured(tmp_path):
    contract = tmp_path / "no-servers.yaml"
    contract.write_text(
        "apiVersion: v3.1.0\nkind: DataContract\nid: no-servers\nversion: 1.0.0\nstatus: draft\n"
        "schema:\n  - name: orders\n",
        encoding="utf-8",
    )
    result = runner.invoke(app, ["test", str(contract), "--server", "all"])

    assert result.exit_code == 0, result.output
    assert "Data contract has warnings" in result.output


def test_server_all_publish_failure_names_server(tmp_path, monkeypatch):
    def fail_publish(run, *args, **kwargs):
        run.log_error("Failed publishing test results. Error: unreachable")
        return False

    monkeypatch.setattr("datacontract.data_contract.publish_test_results_to_entropy_data", fail_publish)
    contract = _write_multi_server_contract(tmp_path, ("staging", "production"), amounts={"production": 500})
    result = runner.invoke(
        app,
        [
            "test",
            str(contract),
            "--server",
            "all",
            "--publish",
            "https://api.entropy-data.com/api/test-results",
        ],
    )

    assert result.exit_code == 1, result.output
    assert "Server staging: Failed publishing test results." in result.output
    assert "Server production: Failed publishing test results." in result.output


def test_ci_server_option_in_help():
    result = runner.invoke(app, ["ci", "--help"], env={"COLUMNS": "200"})
    assert result.exit_code == 0
    plain_output = re.sub(r"\x1b\[[0-9;]*m", "", result.stdout)
    assert "first configured server" in plain_output
    assert "all servers (default)" not in plain_output


def test_loads_env_file_from_current_working_directory(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("DATACONTRACT_TEST_DOTENV_VAR=from-dotenv\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DATACONTRACT_TEST_DOTENV_VAR", raising=False)
    try:
        result = runner.invoke(app, ["lint", "unknown.yaml"])
        assert result.exit_code == 1  # file does not exist, but the app callback has run
        assert os.environ.get("DATACONTRACT_TEST_DOTENV_VAR") == "from-dotenv"
    finally:
        os.environ.pop("DATACONTRACT_TEST_DOTENV_VAR", None)


def test_loads_env_file_from_parent_directory(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("DATACONTRACT_TEST_DOTENV_VAR=from-dotenv\n")
    subdir = tmp_path / "sub" / "dir"
    subdir.mkdir(parents=True)
    monkeypatch.chdir(subdir)
    monkeypatch.delenv("DATACONTRACT_TEST_DOTENV_VAR", raising=False)
    try:
        result = runner.invoke(app, ["lint", "unknown.yaml"])
        assert result.exit_code == 1  # file does not exist, but the app callback has run
        assert os.environ.get("DATACONTRACT_TEST_DOTENV_VAR") == "from-dotenv"
    finally:
        os.environ.pop("DATACONTRACT_TEST_DOTENV_VAR", None)


def test_env_file_does_not_override_existing_environment_variables(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("DATACONTRACT_TEST_DOTENV_VAR=from-dotenv\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATACONTRACT_TEST_DOTENV_VAR", "from-environment")
    result = runner.invoke(app, ["lint", "unknown.yaml"])
    assert result.exit_code == 1
    assert os.environ.get("DATACONTRACT_TEST_DOTENV_VAR") == "from-environment"


def test_system_truststore_option_in_help():
    result = runner.invoke(app, ["--help"], env={"COLUMNS": "200"})
    assert result.exit_code == 0
    plain_output = re.sub(r"\x1b\[[0-9;]*m", "", result.stdout)
    assert "--system-truststore" in plain_output


def test_system_truststore_flag_injects(monkeypatch):
    calls = []
    monkeypatch.setattr("datacontract.cli.inject_system_truststore", lambda: calls.append(True))
    result = runner.invoke(app, ["--system-truststore", "lint", "unknown.yaml"])
    assert result.exit_code == 1  # file does not exist, but the app callback has run
    assert calls == [True]


def test_system_truststore_env_var_injects(monkeypatch):
    calls = []
    monkeypatch.setattr("datacontract.cli.inject_system_truststore", lambda: calls.append(True))
    monkeypatch.setenv("DATACONTRACT_SYSTEM_TRUSTSTORE", "1")
    result = runner.invoke(app, ["lint", "unknown.yaml"])
    assert result.exit_code == 1
    assert calls == [True]


def test_system_truststore_not_injected_by_default(monkeypatch):
    calls = []
    monkeypatch.setattr("datacontract.cli.inject_system_truststore", lambda: calls.append(True))
    monkeypatch.delenv("DATACONTRACT_SYSTEM_TRUSTSTORE", raising=False)
    result = runner.invoke(app, ["lint", "unknown.yaml"])
    assert result.exit_code == 1
    assert calls == []


def test_changelog_help():
    result = runner.invoke(app, ["changelog", "--help"])
    assert result.exit_code == 0


def test_changelog_with_changes():
    result = runner.invoke(
        app,
        [
            "changelog",
            "fixtures/changelog/integration/changelog_integration_v1.yaml",
            "fixtures/changelog/integration/changelog_integration_v2.yaml",
        ],
    )
    assert result.exit_code == 0
    assert "Summary" in result.output
    assert "Details" in result.output
    assert "Removed" in result.output
    assert "Updated" in result.output
    assert "Added" in result.output


def test_breaking_help():
    result = runner.invoke(app, ["breaking", "--help"])
    assert result.exit_code == 0


def test_breaking_without_changes_exits_zero():
    fixture = "fixtures/changelog/integration/changelog_integration_v1.yaml"
    result = runner.invoke(app, ["breaking", fixture, fixture])
    assert result.exit_code == 0
    assert "No changes." in result.output
    assert "Details" not in result.output


def test_changelog_without_changes_says_so():
    fixture = "fixtures/changelog/integration/changelog_integration_v1.yaml"
    result = runner.invoke(app, ["changelog", fixture, fixture])
    assert result.exit_code == 0
    assert "No changes." in result.output
    assert "Details" not in result.output


def test_error_message_keeps_bracketed_text(monkeypatch, capsys):
    """Rich markup must not eat hints like `pip install "botocore[crt]"`."""
    from datacontract import cli

    monkeypatch.setattr(cli, "app", MagicMock(side_effect=RuntimeError('run: pip install "botocore[crt]"')))

    with pytest.raises(SystemExit):
        cli.main()

    assert "botocore[crt]" in capsys.readouterr().out


def test_a_failed_import_links_its_guide(monkeypatch, capsys):
    from datacontract import cli

    monkeypatch.setattr(sys, "argv", ["datacontract", "import", "sql", "--source", "does-not-exist.sql"])

    with pytest.raises(SystemExit):
        cli.main()

    assert "See https://cli.datacontract.com/imports/sql" in capsys.readouterr().out


def test_test_publish_empty_string_skips_publish(monkeypatch):
    """`--publish ''` means "don't publish" — CI templates render it when the URL is unset."""
    calls = []
    monkeypatch.setattr(
        "datacontract.data_contract.publish_test_results_to_entropy_data",
        lambda *args, **kwargs: calls.append(args),
    )
    result = runner.invoke(app, ["test", "--publish", "", "./fixtures/parquet/datacontract.yaml"])
    assert result.exit_code == 0
    assert calls == []


def test_test_publish_rejects_non_http_url():
    result = runner.invoke(app, ["test", "--publish", "ftp://foo", "./fixtures/parquet/datacontract.yaml"])
    assert result.exit_code == 1
    assert "must start with http:// or https://" in result.stdout


@pytest.mark.parametrize("output_format, load", [("json", json.loads), ("yaml", yaml.safe_load)])
def test_changelog_output_format_is_machine_readable(output_format, load):
    result = runner.invoke(
        app,
        [
            "changelog",
            "fixtures/changelog/integration/changelog_integration_v1.yaml",
            "fixtures/changelog/integration/changelog_integration_v2.yaml",
            "--output-format",
            output_format,
        ],
    )
    assert result.exit_code == 0, result.output
    data = load(result.stdout)
    assert {"v1", "v2", "summary", "entries"} <= set(data)
    assert data["entries"]


@pytest.mark.parametrize("output_format, load", [("json", json.loads), ("yaml", yaml.safe_load)])
def test_changelog_output_format_without_changes(output_format, load):
    fixture = "fixtures/changelog/integration/changelog_integration_v1.yaml"
    result = runner.invoke(app, ["changelog", fixture, fixture, "--output-format", output_format])
    assert result.exit_code == 0, result.output
    data = load(result.stdout)
    assert data["summary"] == []
    assert data["entries"] == []


def test_changelog_yaml_and_json_output_hold_the_same_changes():
    args = [
        "changelog",
        "fixtures/changelog/integration/changelog_integration_v1.yaml",
        "fixtures/changelog/integration/changelog_integration_v2.yaml",
        "--output-format",
    ]
    as_json = json.loads(runner.invoke(app, args + ["json"]).stdout)
    as_yaml = yaml.safe_load(runner.invoke(app, args + ["yaml"]).stdout)
    assert as_yaml == as_json


def test_test_output_is_utf8_when_console_encoding_has_no_emoji():
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from datacontract.cli import main; main()",
            "test",
            "tests/fixtures/csv/data/datacontract.yaml",
        ],
        cwd=Path(__file__).parent.parent,
        env={**os.environ, "PYTHONIOENCODING": "cp1252"},
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
    assert any(emoji in result.stdout.decode("utf-8") for emoji in "🟢🟠")
