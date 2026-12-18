from types import SimpleNamespace

from typer.testing import CliRunner

from datacontract.api import API_KEY_ENV
from datacontract.cli import app
from datacontract.command_api import _get_uvicorn_arguments


def _ctx(*extra_args):
    # _get_uvicorn_arguments only reads context.args
    return SimpleNamespace(args=list(extra_args))


def test_reload_is_off_by_default():
    args = _get_uvicorn_arguments(port=4242, host="127.0.0.1", reload=False, context=_ctx())
    assert args["reload"] is False


def test_reload_can_be_enabled():
    args = _get_uvicorn_arguments(port=4242, host="127.0.0.1", reload=True, context=_ctx())
    assert args["reload"] is True


def test_base_uvicorn_arguments():
    args = _get_uvicorn_arguments(port=1234, host="0.0.0.0", reload=False, context=_ctx())
    assert args["app"] == "datacontract.api:app"
    assert args["port"] == 1234
    assert args["host"] == "0.0.0.0"


def test_extra_uvicorn_arguments_are_merged():
    args = _get_uvicorn_arguments(
        port=4242, host="127.0.0.1", reload=False, context=_ctx("--root_path", "/datacontract")
    )
    assert args["root_path"] == "/datacontract"


def test_api_log_config_gives_root_a_handler(monkeypatch):
    # uvicorn's dictConfig replaces the root logger's handlers, so without one
    # every INFO from a named logger is silently dropped
    captured = {}
    monkeypatch.setenv(API_KEY_ENV, "test-api-key")
    monkeypatch.setattr("uvicorn.run", lambda **kwargs: captured.update(kwargs))
    runner = CliRunner()
    result = runner.invoke(app, ["api"])
    assert result.exit_code == 0, result.output
    assert captured["log_config"]["root"]["handlers"] == ["default"]


def test_the_api_does_not_start_without_an_api_key(monkeypatch):
    started = []
    # empty rather than unset, so that a .env file on the developer's machine cannot provide it
    monkeypatch.setenv(API_KEY_ENV, "")
    monkeypatch.setattr("uvicorn.run", lambda **kwargs: started.append(kwargs))

    result = CliRunner().invoke(app, ["api"])

    assert result.exit_code == 1
    assert API_KEY_ENV in result.output
    assert not started


def test_the_api_key_may_come_from_uvicorns_env_file(monkeypatch):
    """uvicorn loads the file itself, after the command has handed over."""
    started = []
    monkeypatch.setenv(API_KEY_ENV, "")
    monkeypatch.setattr("uvicorn.run", lambda **kwargs: started.append(kwargs))

    result = CliRunner().invoke(app, ["api", "--env_file", "api.env"])

    assert result.exit_code == 0, result.output
    assert started[0]["env_file"] == "api.env"
