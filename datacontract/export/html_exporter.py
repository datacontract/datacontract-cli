import datetime
import logging
import re
from importlib.metadata import version

import jinja_partials
import pytz
from jinja2 import Environment, PackageLoader, select_autoescape
from open_data_contract_standard.model import OpenDataContractStandard

from datacontract.export.exporter import Exporter
from datacontract.export.mermaid_exporter import to_mermaid_and_entities
from datacontract.model.odcs import collect_ids, parse_reference

logger = logging.getLogger(__name__)


class HtmlExporter(Exporter):
    def export(self, data_contract, schema_name, server, sql_server_type, export_args) -> str:
        return to_html(data_contract, export_args.get("home_href", "/"))


def _link(url) -> str:
    """The URL for a link, or `#` for one that would run code. Browsers ignore control characters and spaces in it."""
    return "#" if re.match(r"(javascript|data|vbscript):", re.sub(r"[\x00-\x20]", "", str(url)), re.I) else url


def to_html(data_contract: OpenDataContractStandard, home_href: str) -> str:
    # Load templates from templates folder
    package_loader = PackageLoader("datacontract", "templates")
    env = Environment(
        loader=package_loader,
        autoescape=select_autoescape(
            enabled_extensions=("html", "htm", "xml"),
            default_for_string=True,
        ),
    )
    env.filters["link"] = _link
    # Set up for partials. markup=True wraps each rendered partial in Markup so
    # autoescape does not re-escape the partial's own HTML; the field values
    # inside the partial are still escaped when the partial itself renders.
    jinja_partials.register_environment(env, markup=True)

    # Load the ODCS template
    template_file = "datacontract_odcs.html"
    template = env.get_template(template_file)

    style_content, _, _ = package_loader.get_source(env, "style/output.css")
    marked_js, _, _ = package_loader.get_source(env, "vendor/marked.umd.js")
    dompurify_js, _, _ = package_loader.get_source(env, "vendor/purify.min.js")

    datacontract_yaml = data_contract.to_yaml()

    # Get the mermaid diagram
    # the templates link the schema tables to the entities as drawn (sanitized, and cut in a reduced diagram)
    mermaid_diagram, mermaid_entities = to_mermaid_and_entities(data_contract)

    # references by id (`schema/<id>/properties/<id>`) resolve to `schema.column`, like in the diagram
    ids = collect_ids(data_contract)
    env.globals["resolve_reference"] = lambda ref: parse_reference(ref, ids) if isinstance(ref, str) else None

    # Render the template with necessary data
    html_string = template.render(
        datacontract=data_contract,
        home_href=home_href,
        quality_specification=None,  # ODCS doesn't have the deprecated quality.specification
        style=style_content,
        marked_js=marked_js,
        dompurify_js=dompurify_js,
        datacontract_yaml=datacontract_yaml,
        formatted_date=_formatted_date(),
        datacontract_cli_version=get_version(),
        mermaid_diagram=mermaid_diagram,
        mermaid_links=bool(mermaid_diagram),
        mermaid_entities=mermaid_entities,
    )

    return html_string


def _formatted_date() -> str:
    tz = pytz.timezone("UTC")
    now = datetime.datetime.now(tz)
    return now.strftime("%d %b %Y %H:%M:%S UTC")


def get_version() -> str:
    try:
        return version("datacontract_cli")
    except Exception as e:
        logger.debug("Ignoring exception: %s", e)
        return ""
