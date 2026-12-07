from pathlib import Path
from typing import Optional

import typer
from open_data_contract_standard.model import OpenDataContractStandard
from rich import box
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from datacontract.model.run import Run
from datacontract.model.server import get_server_type
from datacontract.output.json_test_results import write_json_test_results
from datacontract.output.junit_test_results import write_junit_test_results
from datacontract.output.oors_test_results import write_oors_test_results
from datacontract.output.output_format import OutputFormat

# The server types with a page under docs/docs/reference/, linked when a test run fails.
REFERENCE_DOCS_SERVER_TYPES = {
    "api",
    "athena",
    "azure",
    "bigquery",
    "clickhouse",
    "databricks",
    "dataframe",
    "dremio",
    "exasol",
    "gcs",
    "hive",
    "iceberg",
    "impala",
    "kafka",
    "local",
    "mysql",
    "oracle",
    "postgres",
    "redshift",
    "s3",
    "snowflake",
    "sqlserver",
    "trino",
}


def write_test_result(
    run: Run,
    console: Console,
    output_format: Optional[OutputFormat],
    output_path: Optional[Path],
    data_contract: Optional[OpenDataContractStandard] = None,
    process: str = "datacontract test",
    logs: bool = False,
):
    if output_format is not None and not output_path:
        console.print(f"No output path specified for {output_format.value} test results. Skip writing test results.")
    elif output_format == OutputFormat.json:
        write_json_test_results(run, output_path)
        console.print(f"Written {output_format.value} test results to {output_path}")
    elif output_format == OutputFormat.junit:
        write_junit_test_results(run, output_path)
        console.print(f"Written {output_format.value} test results to {output_path}")
    elif output_format == OutputFormat.oors:
        write_oors_test_results(run, output_path, process)
        console.print(f"Written {output_format.value} test results to {output_path}")

    server = None
    if run.server and data_contract and data_contract.servers:
        server = next((s for s in data_contract.servers if s.server == run.server), None)
    if server:
        details = []
        if server.type:
            details.append(f"type={server.type}")
        if server.format:
            details.append(f"format={server.format}")
        if server.host:
            details.append(f"host={server.host}")
        if server.port:
            details.append(f"port={server.port}")
        if server.database:
            details.append(f"database={server.database}")
        if server.schema_:
            details.append(f"schema={server.schema_}")
        if server.catalog:
            details.append(f"catalog={server.catalog}")
        if server.dataset:
            details.append(f"dataset={server.dataset}")
        if server.project:
            details.append(f"project={server.project}")
        if server.account:
            details.append(f"account={server.account}")
        method = next((p.value for p in server.customProperties or [] if p.property == "method"), None)
        if server.type == "api" and method:
            details.append(f"method={method}")
        if server.location:
            details.append(f"location={server.location}")
        if server.path:
            details.append(f"path={server.path}")
        details_str = ", ".join(details) if details else ""
        if details_str:
            console.print(f"Server: {run.server} ({details_str})")

    if logs:
        console.print("\nLogs:")
        for log in run.logs:
            console.print(log.timestamp.strftime("%y-%m-%d %H:%M:%S"), log.level.ljust(5), log.message)

    if run.filters:
        for schema_name, predicate in run.filters.items():
            console.print(f"Row filter: {schema_name} WHERE {escape(predicate)}")

    print_test_results_table(run, console)
    if run.result == "passed":
        skipped = sum(1 for check in run.checks if check.result == "skipped")
        skipped_info = f" ({skipped} skipped)" if skipped else ""
        console.print(
            f"🟢 Data contract is valid. Ran {len(run.checks)} checks{skipped_info}. Took {(run.timestampEnd - run.timestampStart).total_seconds()} seconds."
        )
    elif run.result in ("skipped", "unknown"):
        if run.result == "skipped" and run.dryRun:
            reason = f"Planned {len(run.checks)} checks. "
        elif run.result == "skipped":
            reason = "All checks were skipped. "
        else:
            reason = ""
        console.print(
            f"⚪ No checks were executed. {reason}"
            f"Took {(run.timestampEnd - run.timestampStart).total_seconds()} seconds."
        )
    elif run.result == "warning":
        console.print("🟠 Data contract has warnings. Found the following warnings:")
        print_findings(run, console)
    else:
        console.print("🔴 Data contract is invalid, found the following errors:")
        print_findings(run, console)
        server_type = get_server_type(server)
        if server_type in REFERENCE_DOCS_SERVER_TYPES:
            console.print(
                f"See https://cli.datacontract.com/reference/{server_type} "
                f"for {server_type} connection, authentication, and type mapping options."
            )
        raise typer.Exit(code=1)


def print_findings(run, console):
    """List every check that did not pass, folding checks that share a reason into one line."""
    findings = [check for check in run.checks if check.result not in ("passed", "skipped")]
    by_reason = {}
    for check in findings:
        by_reason.setdefault(check.reason, []).append(check)
    i = 1
    for check in findings:
        group = by_reason[check.reason] if check.reason else [check]
        if len(group) > 1:
            if group[0] is not check:
                continue
            fields = ", ".join(dict.fromkeys(f for f in (to_field(run, c) for c in group) if f))
            fields_info = f" on {escape(fields)}" if fields else ""
            console.print(f"{i}) {len(group)} checks{fields_info}: {escape(str(check.reason))}")
        else:
            field = to_field(run, check)
            field = field + " " if field else ""
            console.print(f"{i}) {escape(field)}{escape(str(check.name))}: {escape(str(check.reason))}")
        i += 1


def print_test_results_table(run, console):
    table = Table(box=box.ROUNDED)
    table.add_column("Result", no_wrap=True)
    table.add_column("Check", max_width=100)
    table.add_column("Field", max_width=32)
    table.add_column("Details", max_width=50)
    for check in sorted(run.checks, key=lambda c: (c.result or "", c.model or "", c.field or "")):
        table.add_row(
            with_markup(check.result),
            escape(str(check.name)),
            escape(to_field(run, check) or ""),
            escape(str(check.reason)) if check.reason else None,
        )
    console.print(table)


def to_field(run, check):
    models = [c.model for c in run.checks]
    if len(set(models)) > 1:
        if check.field is None:
            return check.model
        return check.model + "." + check.field
    else:
        return check.field


def with_markup(result):
    if result == "passed":
        return "[green]passed[/green]"
    if result == "warning":
        return "[yellow]warning[/yellow]"
    if result == "failed":
        return "[red]failed[/red]"
    if result == "error":
        return "[red]error[/red]"
    if result == "skipped":
        return "[dim blue]skipped[/dim blue]"
    return result
