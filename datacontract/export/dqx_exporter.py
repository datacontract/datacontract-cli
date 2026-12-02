import logging
from typing import Any, Dict, List, Tuple

import yaml
from open_data_contract_standard.model import DataQuality, OpenDataContractStandard, SchemaObject, SchemaProperty

from datacontract.export.exporter import Exporter, _check_schema_name_for_export

logger = logging.getLogger(__name__)

DQX_CONTRACT_GUIDE = "https://databrickslabs.github.io/dqx/docs/guide/data_contract_quality_rules_generation/"

# DQX check functions that take a list of `columns` instead of a single `column`
COLUMNS_FUNCTIONS = ("is_unique", "foreign_key", "compare_datasets", "has_valid_schema", "sql_expression")
# DQX check functions that take no column argument
NO_COLUMN_FUNCTIONS = ("sql_query", "is_older_than_col2_for_n_days")


class DqxDumper(yaml.Dumper):
    """Writes strings with a single quote, such as the DQX string literal "'click'", in double quotes."""


DqxDumper.add_representer(
    str,
    lambda dumper, value: dumper.represent_scalar("tag:yaml.org,2002:str", value, style='"' if "'" in value else None),
)


class DqxKeys:
    CHECK = "check"
    ARGUMENTS = "arguments"
    COL_NAME = "column"
    COL_NAMES = "for_each_column"
    COLUMNS = "columns"
    FUNCTION = "function"


class DqxExporter(Exporter):
    """Exporter implementation for converting data contracts to DQX YAML file."""

    def export(
        self,
        data_contract: OpenDataContractStandard,
        schema_name: str,
        server: str,
        sql_server_type: str,
        export_args: Dict[str, Any],
    ) -> str:
        """Exports a data contract to DQX format."""
        model_name, model_value = _check_schema_name_for_export(data_contract, schema_name, self.export_format)
        return to_dqx_yaml(model_value)


def to_dqx_yaml(model_value: SchemaObject) -> str:
    """
    Converts the DQX quality rules of a schema to a DQX check file and warns about the skipped other rules.

    Args:
        model_value (SchemaObject): The schema object to convert.

    Returns:
        str: YAML representation of the schema's DQX checks.
    """
    skipped: List[Tuple[str, str]] = []
    checks = []
    for prop in model_value.properties or []:
        checks.extend(extract_quality_rules_from_property(prop, prop.name, skipped))
    checks.extend(dqx_checks(model_value.quality, "", skipped))

    if skipped:
        names = [f"{column_path or model_value.name} ({label})" for column_path, label in skipped]
        listed = ", ".join(names) if len(names) <= 6 else ", ".join(names[:5]) + f" and {len(names) - 5} others"
        logger.warning(
            f"Skipped quality rules that are not DQX checks (type: custom, engine: dqx): {listed}. "
            f"DQX can generate checks from them with its DataContractRulesGenerator: {DQX_CONTRACT_GUIDE}"
        )

    return yaml.dump(checks, Dumper=DqxDumper, sort_keys=False, allow_unicode=True, default_flow_style=False)


def process_quality_rule(rule: DataQuality, column_name: str) -> Dict[str, Any]:
    """
    Processes a single quality rule by injecting the column path into its arguments if absent.

    Args:
        rule (DataQuality): The quality rule to process.
        column_name (str): The full path to the current column.

    Returns:
        dict: The processed quality rule specification.
    """
    implementation = rule.implementation
    check = implementation[DqxKeys.CHECK]
    function = check[DqxKeys.FUNCTION]

    if column_name and function not in NO_COLUMN_FUNCTIONS:
        arguments = check.setdefault(DqxKeys.ARGUMENTS, {})

        if (
            DqxKeys.COL_NAME not in arguments
            and DqxKeys.COL_NAMES not in arguments
            and DqxKeys.COLUMNS not in arguments
        ):
            if function in COLUMNS_FUNCTIONS:
                arguments[DqxKeys.COLUMNS] = [column_name]
            else:
                arguments[DqxKeys.COL_NAME] = column_name

    return implementation


def dqx_checks(quality: List[DataQuality] | None, column_path: str, skipped: List[Tuple[str, str]]) -> List[Dict]:
    """
    Returns the DQX checks of the given quality rules and adds all other rules (library, SQL, text) to skipped.

    Args:
        quality (List[DataQuality] | None): The quality rules of a schema or property.
        column_path (str): The full path to the column the rules are on, empty for schema rules.
        skipped (List[Tuple[str, str]]): Collects the column path and a label of each skipped rule.

    Returns:
        List[Dict]: The DQX checks.
    """
    checks = []
    for rule in quality or []:
        if rule.engine == "dqx" and isinstance(rule.implementation, dict):
            checks.append(process_quality_rule(rule, column_path))
        else:
            skipped.append((column_path, rule.name or rule.metric or rule.rule or rule.type or "quality rule"))
    return checks


def extract_quality_rules_from_property(
    prop: SchemaProperty, column_path: str, skipped: List[Tuple[str, str]]
) -> List[Dict[str, Any]]:
    """
    Recursively extracts the DQX checks of a property, its nested properties, and its array items.

    Args:
        prop (SchemaProperty): The property to process.
        column_path (str): The current path in the schema hierarchy.
        skipped (List[Tuple[str, str]]): Collects the quality rules that are not DQX checks.

    Returns:
        List[Dict[str, Any]]: A list of DQX checks.
    """
    checks = []
    for nested_prop in prop.properties or []:
        checks.extend(extract_quality_rules_from_property(nested_prop, f"{column_path}.{nested_prop.name}", skipped))
    if prop.items is not None:
        # A check on the array items runs on the array column
        checks.extend(extract_quality_rules_from_property(prop.items, column_path, skipped))
    checks.extend(dqx_checks(prop.quality, column_path, skipped))
    return checks
