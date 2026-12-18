import json
import mimetypes
import os
import secrets
import webbrowser
from importlib import metadata
from pathlib import Path, PurePosixPath
from urllib.parse import quote, unquote, urlencode, urlparse

import typer
from typing_extensions import Annotated

from datacontract.cli import app, console, debug_option, enable_debug_logging
from datacontract.config import cli_config
from datacontract.init.init_template import get_init_template
from datacontract.lint.urls import fetch_resource
from datacontract.model.exceptions import DataContractException

EDITOR_ASSETS_URL_TEMPLATE = "https://cdn.jsdelivr.net/npm/datacontract-editor@{version}/dist"

# The Data Contract Editor assets are bundled with the package (vendored from the
# datacontract-editor npm package via update_vendored_assets.py), so the editor
# works offline without any CDN access.
BUNDLED_EDITOR_ASSETS_DIR = Path(__file__).parent / "editor_assets"

# Editor assets are always served from this server (from the bundled files, or
# proxied when a CDN version/URL override is given), because browsers refuse to
# construct Monaco's web workers from a cross-origin URL.
EDITOR_ASSETS_PATH = "/editor"
EDITOR_CAPABILITY_HEADER = "x-api-key"
EDITOR_CAPABILITY_QUERY = "_datacontract_editor_token"

# The CLI's own strings on the editor page (toasts after save/reload), per UI language the
# editor supports. The editor localizes everything else itself from the `locale` passed to init().
EDITOR_PAGE_MESSAGES = {
    "en": {
        "reloaded": "Discarded changes, reloaded ",
        "reload_failed": "Failed to reload ",
        "saved": "Saved ",
        "save_failed": "Failed to save ",
    },
    "de": {
        "reloaded": "Änderungen verworfen, neu geladen: ",
        "reload_failed": "Neu laden fehlgeschlagen: ",
        "saved": "Gespeichert: ",
        "save_failed": "Speichern fehlgeschlagen: ",
    },
    "sv": {
        "reloaded": "Ändringarna har förkastats, laddade om ",
        "reload_failed": "Kunde inte ladda om ",
        "saved": "Sparade ",
        "save_failed": "Kunde inte spara ",
    },
    "fr": {
        "reloaded": "Modifications annulées, rechargé : ",
        "reload_failed": "Échec du rechargement : ",
        "saved": "Enregistré : ",
        "save_failed": "Échec de l’enregistrement : ",
    },
}
EDITOR_LANGUAGES = list(EDITOR_PAGE_MESSAGES)


def resolve_editor_assets_url(editor_version: str | None, editor_assets_url: str | None) -> str | None:
    """Return the remote URL to load the editor assets from, or None to use the bundled assets."""
    if editor_assets_url is not None:
        return editor_assets_url
    if editor_version is not None:
        return EDITOR_ASSETS_URL_TEMPLATE.format(version=quote(editor_version))
    return None


def local_copy_filename(url: str) -> str:
    """Return the filename for the local copy of a remote data contract URL."""
    name = PurePosixPath(unquote(urlparse(url).path)).name
    if name.endswith((".yaml", ".yml")):
        return name
    return "datacontract.yaml"


def _download_local_copy(url: str) -> str:
    """Ask the user to download a local copy of the remote data contract and return its path."""
    local_filename = local_copy_filename(url)
    console.print("The editor edits local files only, but the data contract is available via a URL.")
    if not typer.confirm(f"Download a local copy to '{local_filename}' and edit that?"):
        console.print("Aborted.")
        raise typer.Exit(code=1)
    local_path = Path(local_filename)
    if local_path.exists() and not typer.confirm(f"File '{local_filename}' already exists. Overwrite it?"):
        console.print("Aborted.")
        raise typer.Exit(code=1)
    try:
        content = fetch_resource(url, cli_config())
    except DataContractException as e:
        console.print(f"[red]Error: {e.reason}[/red]")
        raise typer.Exit(code=1)
    local_path.write_text(content, encoding="utf-8")
    console.print(f"📄 Downloaded {url} to {local_filename}")
    console.print("Note: Saving in the editor writes to the local copy only, not back to the URL.")
    return local_filename


def _cli_version() -> str:
    try:
        return metadata.version("datacontract-cli")
    except metadata.PackageNotFoundError:
        return "unknown"


# The editor's AI assistant is configured via these environment variables (e.g., in .env).
# It is enabled when DATACONTRACT_EDITOR_AI_ENDPOINT is set.
EDITOR_AI_ENV_VARS = {
    "provider": "DATACONTRACT_EDITOR_AI_PROVIDER",
    "endpoint": "DATACONTRACT_EDITOR_AI_ENDPOINT",
    "apiKey": "DATACONTRACT_EDITOR_AI_API_KEY",
    "model": "DATACONTRACT_EDITOR_AI_MODEL",
    "authHeader": "DATACONTRACT_EDITOR_AI_AUTH_HEADER",
}


def editor_ai_config() -> dict | None:
    """Return the editor's AI assistant config from the environment, or None if no endpoint is set."""
    if not os.getenv(EDITOR_AI_ENV_VARS["endpoint"]):
        return None
    ai = {"enabled": True}
    for key, env_var in EDITOR_AI_ENV_VARS.items():
        if os.getenv(env_var):
            ai[key] = os.getenv(env_var)
    return ai


def _generate_index_html(
    filename: str,
    capability_token: str,
    ai_config: dict | None = None,
    language: str | None = None,
) -> str:
    """
    Generate the editor page: load the YAML from the local file API, write it back on
    save, and point the editor's test runner at this server's own /test endpoint.

    The editor runs in EMBEDDED mode, since the file menu (New, Load Example, Open)
    makes no sense when the editor is bound to a single local file. The filename is
    shown in the header via titlePrefix, and Cancel reverts to the file on disk.
    The AI assistant is configured if ai_config is given. If a language is given, the
    editor UI is shown in it; otherwise the editor uses its own default (English, or the
    language picked in its switcher).
    """
    filename_js = json.dumps(filename)
    messages = {key: json.dumps(value) for key, value in EDITOR_PAGE_MESSAGES[language or "en"].items()}
    locale_option = f"locale: {json.dumps(language)}," if language else ""
    ai_option = f"ai: {json.dumps(ai_config)}," if ai_config else ""
    file_api_path = f"/api/files/{quote(filename)}"
    capability_token_js = json.dumps(capability_token)
    return f"""<!doctype html>
<html lang="{language or "en"}">
  <head>
    <meta charset="UTF-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1.0" />
    <title>{filename} - Data Contract Editor</title>
    <link rel="icon" type="image/svg+xml" href="{EDITOR_ASSETS_PATH}/logo_fuchsia_v2.svg" />
    <link href="{EDITOR_ASSETS_PATH}/datacontract-editor.css" rel="stylesheet">
    <style>
      html, body {{ height: 100%; margin: 0; }}
      #root {{ height: 100%; width: 100%; }}
    </style>
  </head>
  <body>
    <div id="root"></div>
    <script type="module">
      import {{ init, parseYaml }} from '{EDITOR_ASSETS_PATH}/datacontract-editor.es.js';

      async function initCli() {{
        try {{
          // Keep the launch capability out of browser history and referrer URLs. The
          // server has already exchanged it for a SameSite cookie for asset requests.
          window.history.replaceState(null, '', window.location.pathname);
          const editorApiHeaders = {{ 'X-API-KEY': {capability_token_js} }};
          const response = await fetch('{file_api_path}', {{ headers: editorApiHeaders }});
          if (!response.ok) {{
            throw new Error('Failed to load file: ' + response.statusText);
          }}
          const yaml = await response.text();

          const notify = (notification) => editor?.getStore().getState().addNotification(notification);

          // The header renders the titlePrefix followed by the contract's name,
          // so only show the filename when the contract has a name.
          let titlePrefix = null;
          try {{
            if (parseYaml(yaml)?.name) {{
              titlePrefix = {filename_js};
            }}
          }} catch {{
            // not parseable: no contract name to show the filename next to
          }}

          const editor = init({{
            container: '#root',
            mode: 'EMBEDDED',
            showDelete: false,
            titlePrefix: titlePrefix,
            yaml: yaml,
            persistence: 'none',
            initialView: 'form',
            tests: {{
              enabled: true,
              dataContractCliApiServerUrl: window.location.origin,
              apiKey: {capability_token_js},
            }},
            {ai_option}
            {locale_option}
            onCancel: async () => {{
              try {{
                const response = await fetch('{file_api_path}', {{ headers: editorApiHeaders }});
                if (!response.ok) {{
                  throw new Error(response.statusText);
                }}
                editor.setYaml(await response.text());
                notify({{ type: 'info', message: {messages["reloaded"]} + {filename_js} }});
              }} catch (error) {{
                notify({{ type: 'error', message: {messages["reload_failed"]} + {filename_js} + ': ' + error.message, duration: 5000 }});
              }}
            }},
            onSave: async (yamlContent) => {{
              try {{
                const saveResponse = await fetch('{file_api_path}', {{
                  method: 'PUT',
                  headers: {{ ...editorApiHeaders, 'Content-Type': 'text/yaml' }},
                  body: yamlContent,
                }});
                if (!saveResponse.ok) {{
                  throw new Error('Failed to save file');
                }}
                notify({{ type: 'success', message: {messages["saved"]} + {filename_js} }});
              }} catch (error) {{
                notify({{ type: 'error', message: {messages["save_failed"]} + {filename_js} + ': ' + error.message, duration: 5000 }});
                throw error;
              }}
            }},
          }});
        }} catch (error) {{
          console.error('Failed to initialize editor:', error);
          document.getElementById('root').innerText = 'Failed to load ' + {filename_js} + ': ' + error.message;
        }}
      }}

      initCli();
    </script>
  </body>
</html>
"""


def create_app(
    file_path: Path,
    editor_assets_url: str | None = None,
    editor_assets_dir: Path = BUNDLED_EDITOR_ASSETS_DIR,
    open_browser_url: str | None = None,
    language: str | None = None,
    capability_token: str | None = None,
    allowed_hosts: list[str] | None = None,
):
    """
    Create the FastAPI app serving the Data Contract Editor for a single local file.

    The editor assets are served from editor_assets_dir (the bundled files by default),
    unless editor_assets_url is given, in which case they are proxied from that URL.
    """
    from contextlib import asynccontextmanager

    import requests
    from fastapi import FastAPI, HTTPException, Request, Response, status
    from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
    from starlette.middleware.trustedhost import TrustedHostMiddleware

    from datacontract.api import test as api_test

    filename = file_path.name
    capability_token = capability_token or secrets.token_urlsafe(32)
    capability_token_bytes = capability_token.encode("utf-8")
    capability_cookie = f"datacontract_editor_{secrets.token_hex(8)}"
    trusted_hosts = (
        allowed_hosts if allowed_hosts is not None else ["localhost", "127.0.0.1", "::1", "testserver"]
    )
    if editor_assets_url is not None:
        editor_assets_url = editor_assets_url.rstrip("/")
    asset_cache: dict[str, tuple[bytes, str]] = {}

    @asynccontextmanager
    async def lifespan(_app):
        if open_browser_url:
            webbrowser.open(open_browser_url)
        yield

    edit_app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)
    edit_app.state.untrusted_contracts = True

    @edit_app.middleware("http")
    async def protect_editor(request: Request, call_next):
        query_capability = (
            request.query_params.get(EDITOR_CAPABILITY_QUERY)
            if request.method == "GET" and request.url.path == "/"
            else None
        )
        presented_capabilities = (
            request.headers.get(EDITOR_CAPABILITY_HEADER),
            query_capability,
            request.cookies.get(capability_cookie),
        )
        provided_capabilities = [value for value in presented_capabilities if value is not None]
        if not provided_capabilities:
            return JSONResponse(
                status_code=status.HTTP_401_UNAUTHORIZED,
                content={"detail": "Missing editor capability."},
            )
        if not any(
            secrets.compare_digest(value.encode("utf-8"), capability_token_bytes)
            for value in provided_capabilities
        ):
            return JSONResponse(
                status_code=status.HTTP_403_FORBIDDEN,
                content={"detail": "Invalid editor capability."},
            )

        origin = request.headers.get("origin")
        if origin is not None and origin != str(request.base_url).rstrip("/"):
            return JSONResponse(
                status_code=status.HTTP_403_FORBIDDEN,
                content={"detail": "Untrusted request origin."},
            )
        fetch_site = request.headers.get("sec-fetch-site")
        if fetch_site is not None and fetch_site.lower() not in {"none", "same-origin"}:
            return JSONResponse(
                status_code=status.HTTP_403_FORBIDDEN,
                content={"detail": "Cross-site request refused."},
            )

        response = await call_next(request)
        if query_capability is not None and secrets.compare_digest(
            query_capability.encode("utf-8"), capability_token_bytes
        ):
            response.set_cookie(
                key=capability_cookie,
                value=capability_token,
                httponly=True,
                samesite="strict",
                path="/",
            )
        return response

    # Resolve Host before the capability middleware so DNS-rebinding names never
    # reach an editor route, even when a capability has leaked or been replayed.
    edit_app.add_middleware(TrustedHostMiddleware, allowed_hosts=trusted_hosts)

    @edit_app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def index():
        return HTMLResponse(
            content=_generate_index_html(filename, capability_token, editor_ai_config(), language),
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )

    @edit_app.get(EDITOR_ASSETS_PATH + "/{asset_path:path}", include_in_schema=False)
    def editor_asset(asset_path: str):
        if ".." in asset_path or asset_path.startswith("/"):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        if editor_assets_url is None:
            assets_root = os.path.realpath(editor_assets_dir)
            asset_file = os.path.realpath(os.path.join(assets_root, asset_path))
            # the canonical path must stay within the assets directory
            if not asset_file.startswith(assets_root + os.sep):
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
            if not os.path.isfile(asset_file):
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Editor asset not found: {asset_path}",
                )
            content_type = mimetypes.guess_type(asset_file)[0] or "application/octet-stream"
            with open(asset_file, "rb") as f:
                return Response(content=f.read(), media_type=content_type)
        cached = asset_cache.get(asset_path)
        if cached is None:
            upstream_url = f"{editor_assets_url}/{asset_path}"
            try:
                upstream = requests.get(upstream_url, timeout=30)
            except requests.RequestException as e:
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail=f"Failed to load editor asset from {upstream_url}: {e}",
                )
            if upstream.status_code != 200:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Editor asset not found at {upstream_url} (status {upstream.status_code})",
                )
            content_type = upstream.headers.get("content-type", "application/octet-stream")
            cached = (upstream.content, content_type)
            asset_cache[asset_path] = cached
        content, content_type = cached
        return Response(content=content, media_type=content_type)

    @edit_app.get("/api/health")
    def health():
        return {"status": "ok", "version": _cli_version()}

    @edit_app.get("/api/config")
    def config():
        return {"mode": "CLI", "filename": filename, "filepath": str(file_path)}

    def check_filename(requested_filename: str):
        # Only the file passed to `datacontract edit` is accessible.
        if requested_filename != filename:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied. Only the specified target file can be accessed.",
            )

    @edit_app.get("/api/files/{requested_filename}")
    def read_file(requested_filename: str):
        check_filename(requested_filename)
        return PlainTextResponse(file_path.read_text(encoding="utf-8"), media_type="text/yaml")

    @edit_app.put("/api/files/{requested_filename}")
    async def write_file(requested_filename: str, request: Request):
        check_filename(requested_filename)
        content = (await request.body()).decode("utf-8")
        file_path.write_text(content, encoding="utf-8")
        console.print(f"Saved: {file_path}")
        return {"success": True, "filename": filename}

    # The editor's "Run test" posts the contract YAML to <origin>/test, so this
    # server doubles as the test runner by reusing the API endpoint. The app-wide
    # capability middleware authenticates it, and untrusted_contracts applies the
    # API's environment-variable, credential-target, file, and network guards.
    edit_app.post(
        "/test",
        response_model_exclude_none=True,
        response_model_exclude_unset=True,
    )(api_test)

    return edit_app


@app.command(
    name="edit",
    epilog="Example: datacontract edit datacontract.yaml",
)
def edit(
    location: Annotated[
        str,
        typer.Argument(
            help="The path of the data contract yaml to edit. "
            "If the file does not exist, you are asked whether to initialize a new data contract. "
            "If a URL is given, you are asked whether to download a local copy to edit."
        ),
    ] = "datacontract.yaml",
    port: Annotated[int, typer.Option(help="Bind socket to this port.")] = 4243,
    host: Annotated[
        str, typer.Option(help="Bind socket to this host. Hint: For running in docker, set it to 0.0.0.0")
    ] = "127.0.0.1",
    editor_version: Annotated[
        str | None,
        typer.Option(
            help="Version of the datacontract-editor npm package to load from the CDN, e.g. '0.1.9' or 'latest'. "
            "By default, the editor version bundled with the CLI is used (works offline)."
        ),
    ] = None,
    editor_assets_url: Annotated[
        str | None,
        typer.Option(
            help="Base URL to load the Data Contract Editor assets (JS/CSS) from, "
            "e.g. a self-hosted editor build. Takes precedence over --editor-version."
        ),
    ] = None,
    language: Annotated[
        str | None,
        typer.Option(
            help=f"UI language of the editor, one of: {', '.join(EDITOR_LANGUAGES)}. "
            "By default, the editor is shown in English, and the language can be switched in the editor."
        ),
    ] = None,
    open_browser: Annotated[
        bool, typer.Option("--open/--no-open", help="Open the editor in the default browser.")
    ] = True,
    debug: debug_option = None,
):
    """
    Edit a data contract file in the Data Contract Editor (web UI).

    Starts a local web server that opens the Data Contract Editor for the given file.
    The editor is bundled with the CLI, so no internet access is required.
    Saving in the editor writes directly back to the local file.
    If a URL is given, you are asked whether to download a local copy, which is then edited.
    The server also acts as the editor's test runner: "Run test" in the editor executes
    the data contract tests locally against the servers defined in the data contract.
    Credentials for the data sources must be provided as environment variables, see
    https://cli.datacontract.com/testing
    The editor's AI assistant is enabled by setting DATACONTRACT_EDITOR_AI_ENDPOINT, together with
    DATACONTRACT_EDITOR_AI_API_KEY, DATACONTRACT_EDITOR_AI_MODEL, DATACONTRACT_EDITOR_AI_PROVIDER
    (openai or anthropic), and DATACONTRACT_EDITOR_AI_AUTH_HEADER (bearer, api-key, or x-api-key).
    """
    enable_debug_logging(debug)

    if language is not None and language not in EDITOR_LANGUAGES:
        console.print(
            f"[red]Error: Unsupported language '{language}'. Use one of: {', '.join(EDITOR_LANGUAGES)}.[/red]"
        )
        raise typer.Exit(code=1)

    try:
        import uvicorn
    except ImportError:
        console.print("[red]Install the extra datacontract-cli\\[api] to use edit.[/red]")
        raise typer.Exit(code=1)

    if location.startswith("http://") or location.startswith("https://"):
        location = _download_local_copy(location)

    file_path = Path(location).resolve()
    if file_path.suffix not in (".yaml", ".yml"):
        console.print("[red]Error: File must be a YAML file (.yaml or .yml).[/red]")
        raise typer.Exit(code=1)
    if not file_path.exists():
        if not typer.confirm(f"File '{location}' does not exist. Initialize a new data contract?"):
            console.print(f"Aborted. Use `datacontract init {location}` to create the file.")
            raise typer.Exit(code=1)
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(get_init_template(), encoding="utf-8")
        console.print(f"📄 data contract written to {location}")

    url = f"http://{'localhost' if host == '127.0.0.1' else host}:{port}"
    capability_token = secrets.token_urlsafe(32)
    editor_url = f"{url}/?{urlencode({EDITOR_CAPABILITY_QUERY: capability_token})}"
    launch_host = urlparse(url).hostname or host
    allowed_hosts = [launch_host]
    if host in {"127.0.0.1", "0.0.0.0", "::1", "::"}:
        allowed_hosts.extend(["localhost", "127.0.0.1", "::1"])
    allowed_hosts = list(dict.fromkeys(allowed_hosts))
    console.print(f"Editing: {file_path}")
    console.print(f"Data Contract Editor running at {editor_url}")
    console.print("Press Ctrl+C to stop")

    assets_url = resolve_editor_assets_url(editor_version, editor_assets_url)
    if assets_url is None and not BUNDLED_EDITOR_ASSETS_DIR.is_dir():
        console.print(
            "[red]Error: Bundled editor assets not found in this installation. "
            "Use --editor-version latest to load the editor from the CDN instead.[/red]"
        )
        raise typer.Exit(code=1)

    edit_app = create_app(
        file_path,
        editor_assets_url=assets_url,
        open_browser_url=editor_url if open_browser else None,
        language=language,
        capability_token=capability_token,
        allowed_hosts=allowed_hosts,
    )
    uvicorn.run(edit_app, port=port, host=host, log_level="warning")
