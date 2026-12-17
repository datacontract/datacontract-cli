import xml.etree.ElementTree as ET
from pathlib import Path

from typer.testing import CliRunner

from datacontract.cli import app
from datacontract.data_contract import DataContract

AC = "http://atlassian.com/content"


def _parse(storage_format: str) -> ET.Element:
    """A Confluence page body is a fragment, so it is wrapped in a root that declares the `ac` prefix."""
    return ET.fromstring(f'<root xmlns:ac="{AC}">{storage_format}</root>')


def _export(contract_yaml: str) -> str:
    return DataContract(data_contract_str=contract_yaml).export("confluence")


def test_cli_with_output(tmp_path: Path):
    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "export",
            "confluence",
            "./fixtures/export/datacontract.odcs.yaml",
            "--output",
            tmp_path / "datacontract.xhtml",
        ],
    )
    assert result.exit_code == 0, result.output
    root = _parse((tmp_path / "datacontract.xhtml").read_text())

    assert "".join(root.find("h1").itertext()).startswith("Orders Unit Test")
    status = root.find(f"h1/{{{AC}}}structured-macro[@{{{AC}}}name='status']")
    assert {p.get(f"{{{AC}}}name"): p.text for p in status} == {"colour": "Green", "title": "active"}

    fields = ["".join(row[0].itertext()) for row in root.find("table[3]/tbody").findall("tr")[1:]]
    assert fields == ["order_id", "order_total", "order_status"]

    quality = [[("".join(cell.itertext())) for cell in row[:3]] for row in root.find("table[4]/tbody")[1:]]
    assert quality == [
        ["orders", "sql", "Row Count"],
        ["orders.order_total", "sql", "95% of all order total values are expected to be between 10 and 499 EUR."],
    ]
    code = root.findall(f".//{{{AC}}}structured-macro[@{{{AC}}}name='code']/{{{AC}}}plain-text-body")
    assert code[0].text == "SELECT COUNT(*) AS row_count\nFROM orders"


def test_escapes_contract_text():
    """Markup in the contract is text on the page, and a query cannot end its CDATA section early."""
    storage_format = _export("""\
apiVersion: v3.1.0
kind: DataContract
id: escaping
name: "Orders <ac:structured-macro ac:name='html'>"
version: 1.0.0
status: draft
description:
  purpose: "Line one & <b>bold</b>\\nLine two"
schema:
  - name: orders
    properties:
      - name: "order_id</td><script>alert(1)</script>"
        logicalType: string
    quality:
      - type: sql
        query: "SELECT ']]><script>' FROM orders"
        mustBe: 0
""")
    root = _parse(storage_format)
    assert root.find(".//script") is None

    assert "".join(root.find("h1").itertext()).startswith("Orders <ac:structured-macro ac:name='html'>")
    assert len(root.findall(f".//{{{AC}}}structured-macro[@{{{AC}}}name='html']")) == 0
    assert "".join(root.find("p").itertext()) == "Line one & <b>bold</b>Line two"
    assert root.find("p/br") is not None
    assert root.find("table[2]/tbody/tr[2]/td/code").text == "order_id</td><script>alert(1)</script>"
    assert root.find(f".//{{{AC}}}plain-text-body").text == "SELECT ']]><script>' FROM orders"
    status = root.find(f"h1/{{{AC}}}structured-macro/{{{AC}}}parameter[@{{{AC}}}name='colour']")
    assert status.text == "Grey"


def test_renders_nested_properties_and_their_quality():
    root = _parse(
        _export("""\
apiVersion: v3.1.0
kind: DataContract
id: nested
name: Products
version: 1.0.0
status: active
schema:
  - name: products
    properties:
      - name: dimensions
        logicalType: object
        properties:
          - name: width
            logicalType: number
            required: true
            quality:
              - type: library
                metric: nullValues
                mustBe: 0
      - name: tags
        logicalType: array
        items:
          logicalType: string
""")
    )
    rows = root.find("table[2]/tbody").findall("tr")[1:]
    assert ["".join(row[0].itertext()) for row in rows] == [
        "dimensions",
        "↳ width",
        "tags",
        "↳ items",
    ]
    assert rows[1][5].find(f"{{{AC}}}emoticon").get(f"{{{AC}}}name") == "tick"
    quality = root.find("table[3]/tbody")[1]
    assert "".join(quality[0].itertext()) == "products.dimensions.width"
    assert "".join(quality[3].itertext()) == "metric: nullValuesmustBe: 0"
