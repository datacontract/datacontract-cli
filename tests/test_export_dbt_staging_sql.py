from unittest import mock

import jinja2
import yaml
from open_data_contract_standard.model import SchemaProperty
from typer.testing import CliRunner

from datacontract.cli import app
from datacontract.data_contract import DataContract
from datacontract.export.dbt_exporter import to_dbt_staging_sql

# logging.basicConfig(level=logging.DEBUG, force=True)


def test_cli():
    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "export",
            "dbt-staging-sql",
            "./fixtures/dbt/export/datacontract.odcs.yaml",
            "--schema-name",
            "orders",
        ],
    )
    print(result.stdout)
    assert result.exit_code == 0


def test_to_dbt_staging():
    data_contract = DataContract(data_contract_file="fixtures/dbt/export/datacontract.odcs.yaml").get_data_contract()
    expected = """
select
    order_id,
    order_total,
    order_status,
    user_id
from {{ source("orders-unit-test", "orders") }}
"""

    # Find the orders schema
    orders_schema = next((s for s in data_contract.schema_ if s.name == "orders"), None)
    result = to_dbt_staging_sql(data_contract, "orders", orders_schema)

    assert yaml.safe_load(result) == yaml.safe_load(expected)


def test_to_dbt_staging_quotes_hostile_property_names():
    data_contract = DataContract(data_contract_file="fixtures/dbt/export/datacontract.odcs.yaml").get_data_contract()
    orders_schema = next(s for s in data_contract.schema_ if s.name == "orders")
    hostile_name = "safe') }} {{ config(pre_hook='drop table sensitive') }}\n{% set injected = true %}; --"
    orders_schema.properties = [SchemaProperty(name="order_id"), SchemaProperty(name=hostile_name)]

    generated = to_dbt_staging_sql(data_contract, "orders", orders_schema)
    adapter = mock.Mock()
    adapter.quote.return_value = '"hostile_name"'
    source = mock.Mock(return_value='"safe_source"')
    config = mock.Mock()

    rendered = jinja2.Template(generated, keep_trailing_newline=True).render(
        adapter=adapter, source=source, config=config
    )

    adapter.quote.assert_called_once_with(hostile_name)
    source.assert_called_once_with("orders-unit-test", "orders")
    config.assert_not_called()
    assert (
        rendered
        == """
    select
        order_id, "hostile_name"
    from "safe_source"
"""
    )


def test_to_dbt_staging_escapes_hostile_source_names():
    data_contract = DataContract(data_contract_file="fixtures/dbt/export/datacontract.odcs.yaml").get_data_contract()
    orders_schema = next(s for s in data_contract.schema_ if s.name == "orders")
    orders_schema.properties = [SchemaProperty(name="order_id")]
    contract_id = 'contract") }} {{ config(pre_hook="drop table sensitive") }} {{ source("injected'
    model_name = 'orders" %}{% set injected = true %}\n; --'
    data_contract.id = contract_id

    generated = to_dbt_staging_sql(data_contract, model_name, orders_schema)
    adapter = mock.Mock()
    source = mock.Mock(return_value='"safe_source"')
    config = mock.Mock()

    rendered = jinja2.Template(generated, keep_trailing_newline=True).render(
        adapter=adapter, source=source, config=config
    )

    adapter.quote.assert_not_called()
    source.assert_called_once_with(contract_id, model_name)
    config.assert_not_called()
    assert (
        rendered
        == """
    select
        order_id
    from "safe_source"
"""
    )
