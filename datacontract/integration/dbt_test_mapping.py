"""Pure helpers that map ODCS field/model attributes to dbt data_tests, and keep contract text out of dbt's
template step.

Shared between `datacontract export dbt` and `datacontract dbt sync` so the two paths cannot drift while both emit
dbt tests.
"""

import json
import re
from typing import Any, List, Optional

from open_data_contract_standard.model import OpenDataContractStandard, SchemaProperty

from datacontract.model.enum_values import get_enum_values
from datacontract.model.exceptions import DataContractException

# dbt reads every generated file as a Jinja template first, also inside SQL strings, comments and YAML values.
# `{{`, `{%` and `{#` in a contract would run there, so their `{` is written as this Jinja string.
_OPENING_BRACE = '{{ "{" }}'
# dbt also runs a test argument that starts like a call of one of these as Jinja, without any braces, so such
# text starts with this empty Jinja string instead.
_DBT_CALL = re.compile(r"\s*(?:env_var|ref|var|source|doc)\s*\(")
_NOTHING = '{{ "" }}'


def _template_text(text: str) -> str:
    """`text` as dbt's template step leaves it. A `{` at the end counts too: the next text may start a block."""
    text = re.sub(r"\{(?=[{%#]|$)", _OPENING_BRACE, text)
    return _NOTHING + text if _DBT_CALL.match(text) else text


def _plain_text(text: str) -> str:
    """The text that `_template_text` was given, for a place inside a Jinja block of ours."""
    return text.replace(_NOTHING, "").replace(_OPENING_BRACE, "{")


# dbt targets whose string literals read a backslash as an escape but not `''` as a quote, those that read both
# (where MySQL's `NO_BACKSLASH_ESCAPES` mode turns the backslash off), and those that read a backslash as itself.
_ESCAPED_QUOTE_TARGETS = ["bigquery", "databricks", "fabricspark", "glue", "hive", "spark"]
_DOUBLED_QUOTE_TARGETS = [
    "clickhouse",
    "doris",
    "mariadb",
    "mysql",
    "redshift",
    "singlestore",
    "snowflake",
    "starrocks",
    "tidb",
]
_PLAIN_TARGETS = [
    "athena",
    "dremio",
    "duckdb",
    "exasol",
    "fabric",
    "greenplum",
    "materialize",
    "oracle",
    "postgres",
    "risingwave",
    "sqlite",
    "sqlserver",
    "synapse",
    "teradata",
    "trino",
]
_UNKNOWN_BACKSLASH = (
    "{{ exceptions.raise_compiler_error('datacontract: a text with a backslash is not written for '"
    " ~ target.type ~ ', which may read it as an escape') }}"
)


def _sql_string_content(text: str) -> str:
    """`text` as the inside of a single-quoted SQL string, escaped when dbt runs for the target it runs on."""
    if "'" not in text and "\\" not in text:
        return text
    plain = text.replace("'", "''")
    escaped_quote = text.replace("\\", "\\\\").replace("'", "\\'")
    doubled_quote = plain.replace("\\", "\\\\")
    # dbt Fusion renders a test argument only when it contains `{{`, hence the `_NOTHING` in front.
    if "\\" not in text:
        return (
            f"{_NOTHING}{{% if target.type in {_ESCAPED_QUOTE_TARGETS} %}}{escaped_quote}"
            f"{{% else %}}{plain}{{% endif %}}"
        )
    return (
        f"{_NOTHING}{{% if target.type in {_ESCAPED_QUOTE_TARGETS} %}}{escaped_quote}"
        f"{{% elif target.type in {_PLAIN_TARGETS} %}}{plain}"
        f"{{% elif target.type in {_DOUBLED_QUOTE_TARGETS} %}}{doubled_quote}"
        f"{{% else %}}{_UNKNOWN_BACKSLASH}{{% endif %}}"
    )


# The first branch after the `if` of `_sql_string_content`, the one for targets that read a backslash as itself;
# text in it has no `{%`.
_PLAIN_BRANCH = re.compile(r"\{% (?:else|elif target\.type in \[[^\]]*\]) %\}(.*?)\{% (?:else|elif|endif)\b", re.DOTALL)


def _quoted_values(values: list) -> list:
    """`values` for dbt's `accepted_values`, which writes each into a quoted SQL string as it is."""
    if any(isinstance(value, (list, dict)) for value in values):
        raise DataContractException(
            type="dbt",
            name="generate dbt tests",
            reason="An allowed value is a list or a mapping, which a dbt test cannot compare with.",
            engine="datacontract-cli",
        )
    return [value if isinstance(value, (bool, int, float)) else _sql_string_content(str(value)) for value in values]


def _jinja_escaped(text: str) -> str:
    """`text` escaped for a single-quoted Jinja string literal on one line."""
    return _plain_text(text).replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n").replace("\r", "\\r")


# The quote characters of `adapter.quote` across dbt adapters, and BigQuery's escape: many adapter versions write
# them into the quoted name as they are.
_UNQUOTABLE_CHARACTERS = re.compile(r'["`\]\\]')


def _check_quotable(name: str) -> None:
    """Refuse a name that dbt's quoting may not keep a single identifier."""
    if _UNQUOTABLE_CHARACTERS.search(name):
        raise DataContractException(
            type="dbt",
            name="quote a column for dbt",
            reason=f'The column {name!r} has a ", `, ] or \\, which dbt may write into its SQL as it is.',
            engine="datacontract-cli",
        )


def _is_must_quote_name(name: str) -> bool:
    """A name no supported platform reads unquoted; reserved words and case are left to the user. Refuses a name
    that cannot be quoted."""
    name = _plain_text(name)
    _check_quotable(name)
    return not re.fullmatch(r"[^\W\d][\w$#@]*", name)


def _column_argument(name: str) -> str:
    """A column as an argument of a dbt test, which writes it into the test SQL as it is."""
    if _is_must_quote_name(name):
        return f"{{{{ adapter.quote('{_jinja_escaped(name)}') }}}}"
    return _template_text(_plain_text(name))


def _for_dbt_templates(odcs: OpenDataContractStandard) -> OpenDataContractStandard:
    """The contract with every text as dbt's template step leaves it."""

    def safe(value: Any) -> Any:
        if isinstance(value, str):
            return _template_text(value)
        if isinstance(value, list):
            return [safe(item) for item in value]
        if isinstance(value, dict):
            if value.get("property") == "enum" and isinstance(value.get("value"), str):
                # Decoded as `get_enum_values` decodes it, as JSON can spell `{` as `\u007b`.
                try:
                    decoded = json.loads(value["value"])
                except json.JSONDecodeError:
                    decoded = None
                if isinstance(decoded, list):
                    value = {**value, "value": decoded}
            return {safe(key): safe(item) for key, item in value.items()}
        return value

    return OpenDataContractStandard.model_validate(safe(odcs.model_dump(by_alias=True)))


def _get_custom_property_value(prop: SchemaProperty, key: str) -> Optional[str]:
    if prop.customProperties is None:
        return None
    for cp in prop.customProperties:
        if cp.property == key:
            return cp.value
    return None


def get_logical_type_option(prop: SchemaProperty, key: str) -> Any:
    if prop.logicalTypeOptions is None:
        return None
    return prop.logicalTypeOptions.get(key)


def get_table_name_and_column_name(references: str) -> tuple:
    parts = references.split(".")
    if len(parts) < 2:
        return None, parts[0]
    return parts[-2], parts[-1]


def field_to_data_tests(
    prop: SchemaProperty,
    *,
    is_primary_key: bool = False,
    is_single_pk: bool = False,
    supports_constraints: bool = False,
    source_name: Optional[str] = None,
    include_dbt_expectations_bounds: bool = True,
    include_quality_rule: bool = True,
) -> List[Any]:
    """Build the list of dbt data_tests for an ODCS property.

    When ``supports_constraints`` is True, the caller is expected to emit
    ``not_null`` / ``unique`` as dbt column ``constraints`` instead, so they
    are skipped here.
    """
    tests: List[Any] = []

    if not supports_constraints:
        if prop.required or is_primary_key:
            tests.append("not_null")
        if prop.unique or (is_primary_key and is_single_pk):
            tests.append("unique")

    enum_values = get_enum_values(prop, include_quality_rule)
    if enum_values and len(enum_values) > 0:
        tests.append({"accepted_values": {"arguments": {"values": _quoted_values(enum_values)}}})

    if include_dbt_expectations_bounds:
        # dbt_expectations writes the bounds into the test SQL as expressions.
        for option in ("minLength", "maxLength", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"):
            bound = get_logical_type_option(prop, option)
            if bound is not None and (isinstance(bound, bool) or not isinstance(bound, (int, float))):
                raise DataContractException(
                    type="dbt",
                    name="generate dbt tests",
                    reason=f"The {option} of {prop.name} is not a number.",
                    engine="datacontract-cli",
                )
        min_length = get_logical_type_option(prop, "minLength")
        max_length = get_logical_type_option(prop, "maxLength")
        if min_length is not None or max_length is not None:
            length_test = {}
            if min_length is not None:
                length_test["min_value"] = min_length
            if max_length is not None:
                length_test["max_value"] = max_length
            tests.append({"dbt_expectations.expect_column_value_lengths_to_be_between": {"arguments": length_test}})

        pattern = get_logical_type_option(prop, "pattern")
        if pattern is not None:
            tests.append(
                {
                    "dbt_expectations.expect_column_values_to_match_regex": {
                        "arguments": {"regex": _sql_string_content(str(pattern))}
                    }
                }
            )

        minimum = get_logical_type_option(prop, "minimum")
        maximum = get_logical_type_option(prop, "maximum")
        exclusive_minimum = get_logical_type_option(prop, "exclusiveMinimum")
        exclusive_maximum = get_logical_type_option(prop, "exclusiveMaximum")

        if (minimum is not None or maximum is not None) and exclusive_minimum is None and exclusive_maximum is None:
            range_test = {}
            if minimum is not None:
                range_test["min_value"] = minimum
            if maximum is not None:
                range_test["max_value"] = maximum
            tests.append({"dbt_expectations.expect_column_values_to_be_between": {"arguments": range_test}})
        elif (exclusive_minimum is not None or exclusive_maximum is not None) and minimum is None and maximum is None:
            range_test = {}
            if exclusive_minimum is not None:
                range_test["min_value"] = exclusive_minimum
            if exclusive_maximum is not None:
                range_test["max_value"] = exclusive_maximum
            range_test["strictly"] = True
            tests.append({"dbt_expectations.expect_column_values_to_be_between": {"arguments": range_test}})
        else:
            if minimum is not None:
                tests.append(
                    {"dbt_expectations.expect_column_values_to_be_between": {"arguments": {"min_value": minimum}}}
                )
            if maximum is not None:
                tests.append(
                    {"dbt_expectations.expect_column_values_to_be_between": {"arguments": {"max_value": maximum}}}
                )
            if exclusive_minimum is not None:
                tests.append(
                    {
                        "dbt_expectations.expect_column_values_to_be_between": {
                            "arguments": {
                                "min_value": exclusive_minimum,
                                "strictly": True,
                            }
                        }
                    }
                )
            if exclusive_maximum is not None:
                tests.append(
                    {
                        "dbt_expectations.expect_column_values_to_be_between": {
                            "arguments": {
                                "max_value": exclusive_maximum,
                                "strictly": True,
                            }
                        }
                    }
                )

    references = None
    if prop.relationships:
        for rel in prop.relationships:
            if hasattr(rel, "to") and rel.to:
                references = rel.to
                break
    if references is not None:
        table_name, column_name = get_table_name_and_column_name(references)
        if table_name is not None and column_name is not None:
            # dbt runs `to` as an expression when it is a call on one line, so the names in it are Jinja strings.
            if source_name is None:
                to = f"ref('{_jinja_escaped(table_name)}')"
            else:
                source, table = (
                    json.dumps(_plain_text(name), ensure_ascii=False) for name in (source_name, table_name)
                )
                to = f"source({source}, {table})"
            tests.append({"relationships": {"arguments": {"to": to, "field": _column_argument(column_name)}}})

    return tests
