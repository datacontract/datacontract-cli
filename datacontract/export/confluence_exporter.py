from typing import Any

from jinja2 import Environment, PackageLoader
from markupsafe import Markup, escape
from open_data_contract_standard.model import OpenDataContractStandard, SchemaProperty

from datacontract.export.exporter import Exporter

# The colours of the Confluence status macro are Grey, Red, Yellow, Green and Blue
STATUS_COLOURS = {
    "proposed": "Blue",
    "draft": "Grey",
    "active": "Green",
    "deprecated": "Yellow",
    "retired": "Red",
}

QUALITY_OPERATORS = [
    "mustBe",
    "mustNotBe",
    "mustBeGreaterThan",
    "mustBeGreaterOrEqualTo",
    "mustBeLessThan",
    "mustBeLessOrEqualTo",
    "mustBeBetween",
    "mustNotBeBetween",
]


class ConfluenceExporter(Exporter):
    def export(self, data_contract, schema_name, server, sql_server_type, export_args) -> str:
        return to_confluence(data_contract)


def to_confluence(data_contract: OpenDataContractStandard) -> str:
    """Render a data contract as the body of a Confluence page in the Confluence Storage Format."""
    env = Environment(
        loader=PackageLoader("datacontract", "templates"),
        autoescape=True,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters["nl2br"] = _nl2br
    env.filters["cdata"] = _cdata
    env.filters["quality_conditions"] = _quality_conditions
    template = env.get_template("datacontract_confluence.xhtml")

    team = data_contract.team
    servers = [
        (
            server,
            server.model_dump(
                exclude_none=True,
                by_alias=True,
                exclude={"id", "server", "type", "description", "environment", "roles", "customProperties"},
            ),
        )
        for server in data_contract.servers or []
    ]
    schemas = [
        (
            schema,
            _property_rows([(prop.name or "", prop) for prop in schema.properties or []]),
            _quality_rows(schema.name or "", schema),
        )
        for schema in data_contract.schema_ or []
    ]
    return template.render(
        datacontract=data_contract,
        status_colour=STATUS_COLOURS.get((data_contract.status or "").lower(), "Grey"),
        description=None if isinstance(data_contract.description, str) else data_contract.description,
        team_name=None if team is None or isinstance(team, list) else team.name,
        team_members=(team if isinstance(team, list) else team.members or []) if team else [],
        servers=servers,
        schemas=schemas,
    )


def _nl2br(value: Any) -> Markup:
    """Escape a text and keep its line breaks."""
    if value is None:
        return Markup("")
    return Markup("<br />").join(escape(line) for line in str(value).strip("\n").split("\n"))


def _cdata(value: Any) -> Markup:
    """Wrap a text in a CDATA section, as the plain-text body of a code macro needs it."""
    text = "" if value is None else str(value).strip("\n")
    # a `]]>` in the text would end the section, so it is split across two sections
    return Markup("<![CDATA[" + text.replace("]]>", "]]]]><![CDATA[>") + "]]>")


def _quality_conditions(rule) -> list[str]:
    conditions = []
    for operator in QUALITY_OPERATORS:
        value = getattr(rule, operator, None)
        if value is not None:
            if isinstance(value, list) and len(value) == 2:
                value = f"{value[0]} and {value[1]}"
            conditions.append(f"{operator}: {value}")
    return conditions


def _property_rows(properties: list[tuple[str, SchemaProperty]], level: int = 0) -> list:
    """Flatten (name, property) pairs, their nested properties and array items into (name, level, property) rows."""
    rows = []
    for name, prop in properties:
        rows.append((name, level, prop))
        children = [(child.name or "", child) for child in prop.properties or []]
        if prop.items:
            children.append(("items", prop.items))
        rows += _property_rows(children, level + 1)
    return rows


def _quality_rows(path: str, obj) -> list:
    """The (element, rule) pairs of the quality rules of a schema or property and of its nested properties."""
    rows = [(path, rule) for rule in obj.quality or []]
    for prop in obj.properties or []:
        rows += _quality_rows(f"{path}.{prop.name}" if path else prop.name or "", prop)
    if getattr(obj, "items", None):
        rows += _quality_rows(f"{path}.items", obj.items)
    return rows
