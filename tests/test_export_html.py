import os
import re
from html import unescape
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from datacontract.cli import app
from datacontract.data_contract import DataContract

# logging.basicConfig(level=logging.DEBUG, force=True)


def test_cli():
    runner = CliRunner()
    result = runner.invoke(app, ["export", "html", "./fixtures/export/datacontract.odcs.yaml"])
    assert result.exit_code == 0


def test_cli_with_output(tmp_path: Path):
    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "export",
            "html",
            "./fixtures/export/datacontract.odcs.yaml",
            "--output",
            tmp_path / "datacontract.html",
        ],
    )
    assert result.exit_code == 0
    assert os.path.exists(tmp_path / "datacontract.html")


def test_schemas_are_rendered():
    """Regression test for #880: schemas should render in the ODCS HTML template."""
    runner = CliRunner()
    result = runner.invoke(app, ["export", "html", "./fixtures/export/datacontract.odcs.yaml"])
    assert result.exit_code == 0
    # The schema name 'orders' and a property name 'order_id' should appear in the output
    assert "orders" in result.output
    assert "order_id" in result.output


# A contract whose author-controlled fields carry XSS payloads. logicalType is
# constrained to an enum by the ODCS schema, so the payloads live in the fields
# that are not: name, description, physicalName, physicalType.
_XSS_CONTRACT = """\
apiVersion: v3.0.2
kind: DataContract
id: xss-probe
name: "Orders <script>alert('name')</script>"
version: 1.0.0
status: active
description:
  purpose: "<img src=x onerror=alert('purpose')>"
schema:
  - name: "orders</pre><script>alert('model')</script>"
    logicalType: object
    physicalName: orders
    description: "</td></script><script>alert('table')</script>"
    properties:
      - name: "order_id</pre><img src=x onerror=alert('field')>"
        logicalType: string
        physicalType: "varchar</pre><svg onload=alert('type')>"
        description: "<svg onload=alert('col')>"
"""

# Raw HTML that must never reach the output verbatim, or it executes.
_EXECUTABLE_TAGS = [
    "<script>alert",
    "<img src=x onerror=alert",
    "<svg onload=alert",
    "</pre><script",
    "</pre><img",
    "</pre><svg",
]


def _export_html(tmp_path: Path, contract_yaml: str) -> str:
    contract_file = tmp_path / "datacontract.yaml"
    contract_file.write_text(contract_yaml)
    output_file = tmp_path / "datacontract.html"
    result = CliRunner().invoke(app, ["export", "html", str(contract_file), "--output", str(output_file)])
    assert result.exit_code == 0, result.output
    return output_file.read_text()


def test_html_export_escapes_field_values(tmp_path: Path):
    """Regression: contract fields must be HTML-escaped, not rendered as live markup.

    Autoescape was silently disabled because select_autoescape got the string
    "html" (iterated per character) instead of a sequence, so every field was a
    stored-XSS sink.
    """
    html = _export_html(tmp_path, _XSS_CONTRACT)
    for tag in _EXECUTABLE_TAGS:
        assert tag not in html, f"unescaped payload in output: {tag!r}"
    # Autoescape is actually on: the payload survives as escaped text.
    assert "&lt;script&gt;alert" in html


def test_html_export_renders_partials_as_html(tmp_path: Path):
    """Partials must render as real HTML, not escaped text.

    Enabling autoescape re-escapes render_partial output unless partials are
    registered with markup=True.
    """
    html = _export_html(tmp_path, _XSS_CONTRACT)
    assert "<section" in html
    assert "&lt;section" not in html


def test_html_export_neutralizes_mermaid_injection(tmp_path: Path):
    """The Mermaid diagram is emitted `| safe`, so its tokens must be sanitized
    of characters that could break out of the <pre class="mermaid"> block."""
    html = _export_html(tmp_path, _XSS_CONTRACT)
    start = html.index('<pre class="mermaid">')
    end = html.index("</pre>", start)
    mermaid_block = html[start + len('<pre class="mermaid">') : end]
    # `<`/`>` are what let a token form `</pre>` or a fresh tag and break out of
    # the block; the `"` wrappers around entity names are fixed Mermaid syntax,
    # not user input, and are inert inside <pre>.
    for ch in "<>":
        assert ch not in mermaid_block, f"dangerous char {ch!r} reached the mermaid block"


def test_html_export_mermaid_relationship_renders(tmp_path: Path):
    """A legitimate diagram must keep its Mermaid arrow syntax unescaped."""
    contract = """\
apiVersion: v3.0.2
kind: DataContract
id: legit
name: Orders
version: 1.0.0
status: active
schema:
  - name: orders
    logicalType: object
    properties:
      - name: customer_id
        logicalType: string
        relationships:
          - to: customers.id
  - name: customers
    logicalType: object
    properties:
      - name: id
        logicalType: string
        primaryKey: true
"""
    html = _export_html(tmp_path, contract)
    diagram_start = html.index("erDiagram")
    diagram_block = html[diagram_start : html.index("</pre>", diagram_start)]
    # Arrow syntax reaches the browser literally, not HTML-escaped.
    assert "||--o{" in diagram_block
    assert "&gt;" not in diagram_block


def test_html_export_links_diagram_and_relationships(tmp_path: Path):
    """Schema tables link back to the diagram, and relationships link to the target column's anchor."""
    contract = """\
apiVersion: v3.2.0
kind: DataContract
id: legit
name: Orders
version: 1.0.0
status: active
schema:
  - name: orders
    logicalType: object
    properties:
      - name: customer_id
        logicalType: string
        relationships:
          - to: customers.id
  - name: customers
    logicalType: object
    properties:
      - name: id
        logicalType: string
        primaryKey: true
"""
    html = _export_html(tmp_path, contract)
    assert 'class="diagram-link' in html and 'data-entity="orders"' in html
    assert 'data-entity="customers"' in html
    assert 'id="customers.id"' in html
    assert 'href="#customers.id"' in html


def test_html_export_renders_array_items_recursively(tmp_path: Path):
    contract = """\
apiVersion: v3.1.0
kind: DataContract
id: nested
name: Products
version: 1.0.0
status: active
schema:
  - name: products
    logicalType: object
    properties:
      - name: pharmaceuticalContent
        logicalType: array
        items:
          logicalType: object
          properties:
            - name: extendedDescriptionEnglish
              logicalType: string
            - name: barcodeSymbologyMulti
              logicalType: array
              items:
                logicalType: object
                properties:
                  - name: symbologyCode
                    logicalType: string
"""
    html = _export_html(tmp_path, contract)
    assert ">extendedDescriptionEnglish<" in html
    assert ">barcodeSymbologyMulti<" in html
    assert ">symbologyCode<" in html
    assert 'id="products.pharmaceuticalContent.items.barcodeSymbologyMulti.items.symbologyCode"' in html
    assert 'href="#products.pharmaceuticalContent.items.barcodeSymbologyMulti.items.symbologyCode"' in html


def test_html_export_renders_schema_anchors(tmp_path: Path):
    contract = """\
apiVersion: v3.1.0
kind: DataContract
id: anchors
name: Orders
version: 1.0.0
status: active
schema:
  - name: orders
    logicalType: object
  - name: customers
    logicalType: object
"""
    html = _export_html(tmp_path, contract)
    assert 'id="orders"' in html
    assert 'href="#orders"' in html
    assert 'id="customers"' in html
    assert 'href="#customers"' in html


def test_html_export_links_the_entity_as_drawn_in_the_diagram(tmp_path: Path, monkeypatch):
    """Schema names rewritten by the Mermaid exporter (`$`) or cut in a reduced diagram still link to their entity."""
    from datacontract.export import mermaid_exporter

    contract = """\
apiVersion: v3.2.0
kind: DataContract
id: legit
name: Orders
version: 1.0.0
status: active
schema:
  - name: sales$2024
    logicalType: object
    properties:
      - name: id
        logicalType: string
"""
    html = _export_html(tmp_path, contract)
    assert 'data-entity="salesdollar2024"' in html
    assert html.count('data-entity="salesdollar2024"') == 2  # the table and its "↑ Diagram" link
    assert "function normalize" not in html

    monkeypatch.setattr(mermaid_exporter, "MAX_TEXT_SIZE", 10)
    monkeypatch.setattr(mermaid_exporter, "MAX_ENTITY_NAME_LENGTH", 8)
    html = _export_html(tmp_path, contract)
    assert html.count('data-entity="salesdol"') == 2


def test_html_export_resolves_relationships_by_id(tmp_path: Path):
    """A reference by id shows as `schema.column` and links to that column, like in the diagram."""
    contract = """\
apiVersion: v3.2.0
kind: DataContract
id: legit
name: Orders
version: 1.0.0
status: active
schema:
  - name: customers
    id: customers_tbl
    logicalType: object
    properties:
      - name: customer_id
        id: cust_id
        logicalType: string
  - name: orders
    logicalType: object
    properties:
      - name: customer_id
        logicalType: string
        relationships:
          - to: schema/customers_tbl/properties/cust_id
"""
    html = _export_html(tmp_path, contract)
    assert 'href="#customers.customer_id"' in html
    assert ">customers.customer_id</a>" in html


_MARKDOWN_CONTRACT = """\
apiVersion: v3.2.0
kind: DataContract
id: legit
name: Orders
version: 1.0.0
status: active
description:
  purpose: Orders **purpose**
  usage: Use it *daily*
  limitations: |
    - no history
    - no PII
customProperties:
  - property: doc
    value: "See [the guide](https://example.com/guide)"
schema:
  - name: orders
    logicalType: object
    description: "The *orders* table"
    properties:
      - name: status
        logicalType: string
        description: "One of `open` or **closed**"
"""


def test_html_export_marks_descriptions_and_custom_property_values_for_markdown_rendering(tmp_path: Path):
    """The browser renders the Markdown, so the page carries the text, escaped, in `.markdown` elements."""
    html = _export_html(tmp_path, _MARKDOWN_CONTRACT)
    assert '<div class="markdown text-sm font-normal text-gray-500 mt-1">The *orders* table</div>' in html
    assert '<div class="markdown">One of `open` or **closed**</div>' in html
    assert '<div class="markdown markdown-breaks mt-1 text-sm text-gray-700">Orders **purpose**</div>' in html
    assert '<div class="markdown markdown-breaks mt-1 text-sm text-gray-700">Use it *daily*</div>' in html
    assert "- no history\n- no PII" in html
    assert '<div class="markdown markdown-breaks">See [the guide](https://example.com/guide)</div>' in html
    # the renderer sanitizes what it produces
    assert "marked" in html and "DOMPurify.sanitize(" in html


def test_html_export_markdown_text_is_escaped_in_the_page(tmp_path: Path):
    contract = _MARKDOWN_CONTRACT.replace(
        "One of `open` or **closed**", "<script>alert(1)</script> <img src=x onerror=alert(2)>"
    )
    html = _export_html(tmp_path, contract)
    assert "<script>alert(1)" not in html
    assert "<img src=x" not in html
    # raw HTML in a Markdown text is escaped by the renderer too, not only sanitized
    assert "renderer: { html:" in html
    assert (
        '<div class="markdown">&lt;script&gt;alert(1)&lt;/script&gt; &lt;img src=x onerror=alert(2)&gt;</div>' in html
    )


def test_html_export_tags_show_the_property_as_text_and_the_value_for_markdown_rendering(tmp_path: Path):
    contract = _MARKDOWN_CONTRACT.replace(
        '    description: "The *orders* table"\n',
        '    description: "The *orders* table"\n    customProperties:\n      - property: owner<b>\n        value: "**finance** [wiki](https://example.com)"\n',
    )
    html = _export_html(tmp_path, contract)
    assert (
        'owner&lt;b&gt;:<span class="markdown markdown-inline markdown-breaks">**finance** [wiki](https://example.com)</span>'
        in html
    )
    assert "parseInline" in html
    # the property stays at the top left of the tag, next to the first line of a multi-line value
    assert '<span class="inline-flex items-start text-left rounded-md bg-amber-50' in html


def test_html_export_lays_out_structured_root_custom_properties_with_markdown_texts(tmp_path: Path):
    contract = """\
apiVersion: v3.2.0
kind: DataContract
id: legit
name: Orders
version: 1.0.0
status: active
customProperties:
  - property: context
    value:
      system: "**MBA** <b>x</b>"
      levels:
        - first
        - second
      flag: true
schema:
  - name: orders
    properties:
      - name: id
        logicalType: string
"""
    html = _export_html(tmp_path, contract)
    assert '<div class="shrink-0 font-medium text-gray-900">system:</div>' in html
    assert '<div class="markdown markdown-breaks">**MBA** &lt;b&gt;x&lt;/b&gt;</div>' in html
    assert '<li><div class="markdown markdown-breaks">first</div></li>' in html
    assert "flag:</div>" in html
    # no JSON dump of the value any more
    assert '{"system"' not in html and "&#34;system&#34;" not in html


def test_html_export_without_schema(tmp_path: Path):
    contract = """apiVersion: v3.1.0
kind: DataContract
id: no-schema
name: No schema
version: 1.0.0
status: draft
"""
    assert "No schema" in _export_html(tmp_path, contract)


@pytest.mark.parametrize(
    "url", ["javascript:alert(1)", " JavaScript:alert(1)", "java\tscript:alert(1)", "data:text/html,x"]
)
def test_html_export_does_not_link_a_url_that_runs_code(url):
    definitions = [{"type": "definition", "url": url}]
    contract = {
        "apiVersion": "v3.2.0",
        "kind": "DataContract",
        "id": "x",
        "version": "1.0.0",
        "status": "active",
        "authoritativeDefinitions": definitions,
        "description": {"purpose": "x", "authoritativeDefinitions": definitions},
        "support": [{"channel": "chat", "url": url, "invitationUrl": url}, {"channel": "ok", "url": "slack://channel"}],
        "team": {
            "name": "t",
            "authoritativeDefinitions": definitions,
            "members": [{"username": "u", "authoritativeDefinitions": definitions}],
        },
        "slaProperties": [{"property": "latency", "value": 1, "authoritativeDefinitions": definitions}],
        "schema": [
            {
                "name": "orders",
                "authoritativeDefinitions": definitions,
                "properties": [
                    {
                        "name": "id",
                        "logicalType": "string",
                        "authoritativeDefinitions": definitions,
                        "quality": [{"type": "text", "description": "x", "authoritativeDefinitions": definitions}],
                    }
                ],
            }
        ],
    }

    html = DataContract(data_contract_str=yaml.safe_dump(contract), inline_references=False).export("html")

    hrefs = [re.sub(r"\s", "", unescape(href)).lower() for href in re.findall(r'href="([^"]*)"', html)]
    assert not [href for href in hrefs if href.startswith(("javascript:", "data:"))]
    assert "slack://channel" in hrefs
