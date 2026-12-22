"""Direct unit tests for `field_to_data_tests`.

PR A leaned on the exporter's golden-file tests for coverage. Sync introduces
new caller behavior (different ``source_name``, ``supports_constraints=False``
on properties the exporter routes through ``constraints``) that isn't exercised
from the exporter side, so we cover each row of the master mapping table here.
"""

import re
from unittest import mock

import jinja2
import pytest
import sqlglot
from open_data_contract_standard.model import (
    CustomProperty,
    DataQuality,
    EnumValue,
    OpenDataContractStandard,
    Relationship,
    SchemaObject,
    SchemaProperty,
)

from datacontract.integration.dbt_test_mapping import (
    _for_dbt_templates,
    _plain_text,
    _template_text,
    field_to_data_tests,
)
from datacontract.model.exceptions import DataContractException


def _prop(**kwargs) -> SchemaProperty:
    return SchemaProperty(**kwargs)


def test_required_emits_not_null():
    tests = field_to_data_tests(_prop(name="x", required=True), supports_constraints=False)
    assert "not_null" in tests


def test_unique_emits_unique():
    tests = field_to_data_tests(_prop(name="x", unique=True), supports_constraints=False)
    assert "unique" in tests


def test_single_pk_emits_unique_and_not_null():
    tests = field_to_data_tests(
        _prop(name="x", primaryKey=True),
        is_primary_key=True,
        is_single_pk=True,
        supports_constraints=False,
    )
    assert "not_null" in tests
    assert "unique" in tests


def test_composite_pk_member_does_not_emit_unique():
    """Composite-PK members get not_null but not unique; uniqueness is enforced model-level."""
    tests = field_to_data_tests(
        _prop(name="x", primaryKey=True),
        is_primary_key=True,
        is_single_pk=False,
        supports_constraints=False,
    )
    assert "not_null" in tests
    assert "unique" not in tests


def test_supports_constraints_suppresses_not_null_and_unique():
    """When the caller emits these as dbt constraints, the helper must not double-emit."""
    tests = field_to_data_tests(
        _prop(name="x", required=True, unique=True),
        supports_constraints=True,
    )
    assert "not_null" not in tests
    assert "unique" not in tests


def test_enum_from_logical_type_options():
    tests = field_to_data_tests(
        _prop(name="x", logicalTypeOptions={"enum": ["a", "b"]}),
        supports_constraints=False,
    )
    assert {"accepted_values": {"arguments": {"values": ["a", "b"]}}} in tests


def test_enum_from_custom_property_string():
    tests = field_to_data_tests(
        _prop(name="x", customProperties=[CustomProperty(property="enum", value='["a", "b"]')]),
        supports_constraints=False,
    )
    assert {"accepted_values": {"arguments": {"values": ["a", "b"]}}} in tests


def test_enum_from_custom_property_list():
    tests = field_to_data_tests(
        _prop(name="x", customProperties=[CustomProperty(property="enum", value=["a", "b"])]),
        supports_constraints=False,
    )
    assert {"accepted_values": {"arguments": {"values": ["a", "b"]}}} in tests


def test_enum_from_quality_invalid_values():
    tests = field_to_data_tests(
        _prop(
            name="x",
            quality=[DataQuality(metric="invalidValues", arguments={"validValues": ["a", "b"]})],
        ),
        supports_constraints=False,
    )
    assert {"accepted_values": {"arguments": {"values": ["a", "b"]}}} in tests


def test_length_inclusive_range():
    tests = field_to_data_tests(
        _prop(name="x", logicalTypeOptions={"minLength": 3, "maxLength": 10}),
        supports_constraints=False,
    )
    assert {
        "dbt_expectations.expect_column_value_lengths_to_be_between": {"arguments": {"min_value": 3, "max_value": 10}}
    } in tests


def test_regex():
    tests = field_to_data_tests(
        _prop(name="x", logicalTypeOptions={"pattern": "^[A-Z]+$"}),
        supports_constraints=False,
    )
    assert {"dbt_expectations.expect_column_values_to_match_regex": {"arguments": {"regex": "^[A-Z]+$"}}} in tests


def test_inclusive_range():
    tests = field_to_data_tests(
        _prop(name="x", logicalTypeOptions={"minimum": 0, "maximum": 100}),
        supports_constraints=False,
    )
    assert {
        "dbt_expectations.expect_column_values_to_be_between": {"arguments": {"min_value": 0, "max_value": 100}}
    } in tests


def test_exclusive_range():
    tests = field_to_data_tests(
        _prop(name="x", logicalTypeOptions={"exclusiveMinimum": 0, "exclusiveMaximum": 100}),
        supports_constraints=False,
    )
    assert {
        "dbt_expectations.expect_column_values_to_be_between": {
            "arguments": {
                "min_value": 0,
                "max_value": 100,
                "strictly": True,
            }
        }
    } in tests


def test_mixed_inclusive_and_exclusive_range():
    tests = field_to_data_tests(
        _prop(name="x", logicalTypeOptions={"minimum": 0, "exclusiveMaximum": 100}),
        supports_constraints=False,
    )
    assert {"dbt_expectations.expect_column_values_to_be_between": {"arguments": {"min_value": 0}}} in tests
    assert {
        "dbt_expectations.expect_column_values_to_be_between": {"arguments": {"max_value": 100, "strictly": True}}
    } in tests


def test_relationships_uses_source_name():
    tests = field_to_data_tests(
        _prop(name="order_id", relationships=[Relationship(to="customers.id")]),
        source_name="orders-contract",
        supports_constraints=False,
    )
    assert {
        "relationships": {
            "arguments": {
                "to": 'source("orders-contract", "customers")',
                "field": "id",
            }
        }
    } in tests


def test_relationships_malformed_to_no_dot():
    """Single-segment `to` falls into the `(None, x)` branch and emits no relationship test."""
    tests = field_to_data_tests(
        _prop(name="x", relationships=[Relationship(to="customers")]),
        source_name="src",
        supports_constraints=False,
    )
    rel_tests = [t for t in tests if isinstance(t, dict) and "relationships" in t]
    assert rel_tests == []


def test_no_quality_returns_empty():
    assert field_to_data_tests(_prop(name="x"), supports_constraints=False) == []


@pytest.mark.parametrize(
    "text",
    [
        "env_var('DB_PASSWORD')",
        '  ref("orders")  ',
        "var('x', run_query('DROP TABLE orders'))",
        "source('raw', 'orders')",
        "doc('orders')",
    ],
)
def test_text_dbt_would_call_as_a_test_argument_stays_text(text):
    """dbt renders a test argument that looks like a call to env_var, ref, var, source or doc as Jinja."""
    value = _template_text(text)
    if re.match(r"^\s*(env_var|ref|var|source|doc)\s*\(.+\)\s*$", value):
        value = "{{ " + value + " }}"
    calls = mock.Mock()
    names = {name: getattr(calls, name) for name in ("env_var", "ref", "var", "source", "doc", "run_query")}

    assert jinja2.Environment().from_string(value).render(names) == text
    assert calls.mock_calls == []
    assert _plain_text(_template_text(text)) == text


def _escaped_property(prop: SchemaProperty) -> SchemaProperty:
    """`prop` as dbt sync and the dbt exports see it."""
    contract = OpenDataContractStandard(
        apiVersion="v3.1.0",
        kind="DataContract",
        id="orders",
        version="1.0.0",
        status="active",
        schema=[SchemaObject(name="orders", properties=[prop])],
    )
    return _for_dbt_templates(contract).schema_[0].properties[0]


def test_an_enum_custom_property_is_decoded_before_the_template_step():
    """JSON spells `{` as `\u007b` too, so a JSON string of values is escaped once it is decoded."""
    encoded = '["\\u007b\\u007b env_var(\\"DB_PASSWORD\\") }}"]'
    prop = _escaped_property(
        SchemaProperty(
            name="status", logicalType="string", customProperties=[CustomProperty(property="enum", value=encoded)]
        )
    )
    values = field_to_data_tests(prop)[0]["accepted_values"]["arguments"]["values"]
    calls = mock.Mock()

    assert [jinja2.Template(value).render(env_var=calls.env_var) for value in values] == [
        '{{ env_var("DB_PASSWORD") }}'
    ]
    assert calls.mock_calls == []


def test_keys_in_a_contract_are_escaped_for_the_template_step():
    """A mapping can end up in generated text as a whole, keys included."""
    code = '{{ env_var("DB_PASSWORD") }}'
    prop = _escaped_property(
        SchemaProperty(name="amount", logicalType="number", logicalTypeOptions={"minimum": {code: 1}})
    )
    calls = mock.Mock()

    jinja2.Template(str(prop.logicalTypeOptions["minimum"])).render(env_var=calls.env_var)

    assert calls.mock_calls == []


@pytest.mark.parametrize(
    "source_name, target",
    [(None, mock.call.ref), ("orders", lambda table: mock.call.source("orders", table))],
)
@pytest.mark.parametrize(
    "table",
    [
        "customers') ~ run_query(\"DROP TABLE customers\") ~ ref('orders",
        'customers\n{{ run_query("DROP TABLE customers") }}',
    ],
)
def test_a_relationship_is_data_in_the_test_arguments(source_name, target, table):
    """dbt runs `to` as an expression when it looks like a call on one line, and otherwise renders it as text,
    and renders `field` like any other test argument."""
    column = "env_var('DB_PASSWORD')"
    prop = _escaped_property(SchemaProperty(name="customer_id", relationships=[Relationship(to=f"{table}.{column}")]))
    arguments = field_to_data_tests(prop, source_name=source_name)[0]["relationships"]["arguments"]
    calls = mock.Mock()
    names = {name: getattr(calls, name) for name in ("env_var", "ref", "source", "run_query")}
    names["adapter"] = mock.Mock(quote=lambda name: name)
    rendered = {}
    for key, value in arguments.items():
        if re.match(r"^\s*(env_var|ref|var|source|doc)\s*\(.+\)\s*$", value):
            value = "{{ " + value + " }}"
        rendered[key] = jinja2.Environment().from_string(value).render(names)

    assert calls.mock_calls == [target(table)]
    assert rendered["field"] == column


_TRICKY_TEXTS = ["x') or (1 = 1", "it's", "ends with \\", "\\' OR 1 = 1 --"]
# dbt targets, each with the sqlglot dialect that reads string literals as it does.
_TARGETS = [
    ("bigquery", "bigquery"),
    ("databricks", "databricks"),
    ("dremio", "dremio"),
    ("duckdb", "duckdb"),
    ("greenplum", "postgres"),
    ("hive", "hive"),
    ("materialize", "materialize"),
    ("mysql", "mysql"),
    ("postgres", "postgres"),
    ("snowflake", "snowflake"),
]


def _accepted_values(texts: list) -> list:
    prop = _escaped_property(
        SchemaProperty(name="status", logicalType="string", enum=[EnumValue(value=text) for text in texts])
    )
    return field_to_data_tests(prop)[0]["accepted_values"]["arguments"]["values"]


def _in_list_literals(values: list, target: str, dialect: str) -> list:
    rendered = [jinja2.Template(value).render(target=mock.Mock(type=target)) for value in values]
    in_list = ", ".join("'" + value + "'" for value in rendered)
    sql = sqlglot.parse_one(f"SELECT 1 WHERE c NOT IN ({in_list})", read=dialect)
    return [literal.this for literal in sql.find(sqlglot.exp.In).expressions]


@pytest.mark.parametrize("target, dialect", _TARGETS)
def test_accepted_values_are_one_literal_each_in_the_test_sql(target, dialect):
    """dbt's `accepted_values` writes each value into a quoted SQL string as it is."""
    assert _in_list_literals(_accepted_values(_TRICKY_TEXTS), target, dialect) == _TRICKY_TEXTS


@pytest.mark.parametrize("target", ["mariadb", "mysql"])
def test_accepted_values_stay_one_literal_each_when_mysql_reads_a_backslash_as_itself(target):
    """MySQL's `NO_BACKSLASH_ESCAPES` mode reads string literals as PostgreSQL does, apart from the doubled
    backslash then being two."""
    literals = _in_list_literals(_accepted_values(_TRICKY_TEXTS), target, "postgres")

    assert literals == [text.replace("\\", "\\\\") for text in _TRICKY_TEXTS]


def test_a_value_with_a_template_block_is_rendered_by_dbt_fusion():
    """dbt Fusion renders a test argument only when it contains `{{`."""
    values = _accepted_values(_TRICKY_TEXTS)

    assert all("{{" in value for value in values if "{%" in value)


@pytest.mark.parametrize("target, dialect", _TARGETS)
@pytest.mark.parametrize("pattern", _TRICKY_TEXTS)
def test_a_pattern_is_one_literal_in_the_test_sql(target, dialect, pattern):
    prop = _escaped_property(
        SchemaProperty(name="status", logicalType="string", logicalTypeOptions={"pattern": pattern})
    )
    (test,) = field_to_data_tests(prop)
    regex = test["dbt_expectations.expect_column_values_to_match_regex"]["arguments"]["regex"]
    rendered = jinja2.Template(regex).render(target=mock.Mock(type=target))

    assert sqlglot.parse_one(f"SELECT '{rendered}'", read=dialect).expressions[0].this == pattern


@pytest.mark.parametrize("option", ["minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "minLength"])
def test_a_bound_that_is_not_a_number_is_refused(option):
    """dbt_expectations writes bounds into the test SQL as expressions."""
    prop = SchemaProperty(name="amount", logicalType="number", logicalTypeOptions={option: "0 OR 1 = 1"})

    with pytest.raises(DataContractException):
        field_to_data_tests(prop)


@pytest.mark.parametrize("value", [{"a": "b') or (1 = 1"}, ["a', 'b"]])
def test_an_accepted_value_that_is_a_list_or_a_mapping_is_refused(value):
    prop = SchemaProperty(name="status", logicalType="string", enum=[EnumValue(value="a")])
    prop.enum[0].value = value

    with pytest.raises(DataContractException):
        field_to_data_tests(prop)


@pytest.mark.parametrize("column, written", [("id", "id"), ("a) or (1 = 1", '"a) or (1 = 1"'), ("it's", '"it\'s"')])
def test_a_relationship_field_is_quoted_where_dbt_would_need_it(column, written):
    """dbt's `relationships` writes `field` into the test SQL as it is."""
    prop = _escaped_property(SchemaProperty(name="customer_id", relationships=[Relationship(to=f"customers.{column}")]))
    field = field_to_data_tests(prop, source_name="orders")[0]["relationships"]["arguments"]["field"]

    assert jinja2.Template(field).render(adapter=mock.Mock(quote=lambda name: f'"{name}"')) == written
