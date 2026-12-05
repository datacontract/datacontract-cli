import copy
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

NOT_DQX_CHECKS = (
    "Skipped quality rules that are not DQX checks (type: custom, engine: dqx): {}. "
    f"DQX can generate checks from them with its DataContractRulesGenerator: {DQX_CONTRACT_GUIDE}"
)
DQX_CHECKS_WITHOUT_FUNCTION = "Skipped DQX quality rules without an implementation.check.function: {}"
DQX_CHECKS_ON_ITEMS = "Skipped DQX checks on array items, as DQX checks an array column only as a whole: {}"


class DqxDumper(yaml.Dumper):
    """Writes strings with a single quote, such as the DQX string literal "'click'", in double quotes."""

    def ignore_aliases(self, data):
        return True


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
    skipped: Dict[str, List[Tuple[str, str]]] = {}
    checks = []
    for prop in model_value.properties or []:
        checks.extend(extract_quality_rules_from_property(prop, prop.name, False, skipped))
    checks.extend(dqx_checks(model_value.quality, "", False, skipped))

    for message, rules in skipped.items():
        names = [f"{column_path or model_value.name} ({label})" for column_path, label in rules]
        listed = ", ".join(names) if len(names) <= 6 else ", ".join(names[:5]) + f" and {len(names) - 5} others"
        logger.warning(message.format(listed))

    return yaml.dump(checks, Dumper=DqxDumper, sort_keys=False, allow_unicode=True, default_flow_style=False)


def dqx_checks(
    quality: List[DataQuality] | None, column_path: str, in_items: bool, skipped: Dict[str, List[Tuple[str, str]]]
) -> List[Dict[str, Any]]:
    """
    Returns the DQX checks of the given quality rules, with the column path filled in where the check names no column.

    Args:
        quality (List[DataQuality] | None): The quality rules of a schema or property.
        column_path (str): The full path to the column the rules are on, empty for schema rules.
        in_items (bool): Whether the rules are on array items, which DQX cannot check.
        skipped (Dict[str, List[Tuple[str, str]]]): Collects the column path and a label of each skipped rule,
            by the warning to show for it.

    Returns:
        List[Dict[str, Any]]: The DQX checks.
    """
    checks = []
    for rule in quality or []:
        if (rule.engine or "").lower() != "dqx":
            label = rule.name or rule.metric or rule.rule or rule.type or "quality rule"
            skipped.setdefault(NOT_DQX_CHECKS, []).append((column_path, label))
            continue

        if isinstance(rule.implementation, str):
            try:
                implementation = yaml.safe_load(rule.implementation)
            except yaml.YAMLError:
                implementation = None
        else:
            # A copy, as properties can share an implementation through a YAML anchor
            implementation = copy.deepcopy(rule.implementation)
        check = implementation.get(DqxKeys.CHECK) if isinstance(implementation, dict) else None
        function = check.get(DqxKeys.FUNCTION) if isinstance(check, dict) else None
        if not function:
            skipped.setdefault(DQX_CHECKS_WITHOUT_FUNCTION, []).append((column_path, rule.name or "custom"))
            continue
        if in_items:
            skipped.setdefault(DQX_CHECKS_ON_ITEMS, []).append((column_path, function))
            continue

        arguments = check.get(DqxKeys.ARGUMENTS) or {}
        if (
            column_path
            and function not in NO_COLUMN_FUNCTIONS
            and DqxKeys.COL_NAMES not in check
            and DqxKeys.COL_NAME not in arguments
            and DqxKeys.COLUMNS not in arguments
        ):
            if function in COLUMNS_FUNCTIONS:
                check[DqxKeys.ARGUMENTS] = {**arguments, DqxKeys.COLUMNS: [column_path]}
            else:
                check[DqxKeys.ARGUMENTS] = {**arguments, DqxKeys.COL_NAME: column_path}
        checks.append(implementation)
    return checks


def extract_quality_rules_from_property(
    prop: SchemaProperty, column_path: str, in_items: bool, skipped: Dict[str, List[Tuple[str, str]]]
) -> List[Dict[str, Any]]:
    """
    Recursively extracts the DQX checks of a property and its nested properties, and skips those on array items.

    Args:
        prop (SchemaProperty): The property to process.
        column_path (str): The current path in the schema hierarchy.
        in_items (bool): Whether the property is (inside) the items of an array.
        skipped (Dict[str, List[Tuple[str, str]]]): Collects the quality rules that are skipped.

    Returns:
        List[Dict[str, Any]]: A list of DQX checks.
    """
    checks = []
    for nested_prop in prop.properties or []:
        nested_path = f"{column_path}.{nested_prop.name}"
        checks.extend(extract_quality_rules_from_property(nested_prop, nested_path, in_items, skipped))
    if prop.items is not None:
        checks.extend(extract_quality_rules_from_property(prop.items, f"{column_path}[]", True, skipped))
    checks.extend(dqx_checks(prop.quality, column_path, in_items, skipped))
    return checks
