"""Read the Iceberg tables of an Athena server at a tag, branch, or snapshot ID (``DATACONTRACT_ATHENA_REF``).

Athena reads an Iceberg table at an older snapshot with ``FOR VERSION AS OF <snapshot ID>`` and
documents no syntax for a tag or branch name, so the ref is resolved to a snapshot ID first: it is
looked up as a tag or branch in the table's ``$refs`` metadata table, and only when the table has
no tag or branch by that name is a numeric ref read as a snapshot ID, which ``$snapshots`` must list.

The tables of the contract are read at their snapshot by every check, SQL quality rules included.
Other tables a SQL quality rule reads keep their current state.
"""

from __future__ import annotations

from typing import Iterable

from datacontract.model.run import Run


def pin_tables_to_ref(con, ref: str, tables: Iterable[str], server_schema: str, server_catalog: str, run: Run) -> None:
    """Make the connection read the contract's ``tables`` at ``ref``."""
    import ibis.expr.datatypes as dt
    import sqlglot as sg
    import sqlglot.expressions as sge

    contract_tables = {table.lower() for table in tables}
    table, sql, raw_sql = con.table, con.sql, con.raw_sql
    snapshot_ids: dict[tuple[str, str, str], int] = {}

    def rows(query: sge.Expression) -> list[tuple]:
        cursor = raw_sql(query.sql(con.dialect))
        try:
            return cursor.fetchall()
        finally:
            cursor.close()

    def in_contract(location: sge.Table) -> bool:
        return (
            location.name.lower() in contract_tables
            and location.db.lower() in ("", server_schema.lower())
            and location.catalog.lower() in ("", server_catalog.lower())
        )

    def snapshot_id(location: sge.Table) -> int:
        key = (location.catalog.lower(), location.db.lower(), location.name.lower())
        if key not in snapshot_ids:

            def metadata(suffix: str) -> sge.Table:
                return sg.table(f"{location.name}${suffix}", db=location.db, catalog=location.catalog, quoted=True)

            found = rows(sg.select("snapshot_id").from_(metadata("refs")).where(sge.column("name").eq(ref)))
            if not found and ref.isdigit():
                found = rows(
                    sg.select("snapshot_id")
                    .from_(metadata("snapshots"))
                    .where(sge.column("snapshot_id").eq(sge.Literal.number(ref)))
                )
            if not found:
                raise ValueError(
                    f"Table '{location.name}' has no tag, branch, or snapshot '{ref}' (DATACONTRACT_ATHENA_REF)."
                )
            snapshot_ids[key] = int(found[0][0])
            run.log_info(f"Reading Athena table {location.name} at {ref} (snapshot {snapshot_ids[key]})")
        return snapshot_ids[key]

    def pin(location: sge.Table, subject: str) -> sge.Table:
        """The table at the ref's snapshot; ``subject`` opens the message when the table has no such ref."""
        found = snapshot_id(location)
        if found is None:
            raise ValueError(f"{subject} no tag, branch, or snapshot '{ref}' (DATACONTRACT_ATHENA_REF).")
        pinned = location.copy()
        pinned.set("version", sge.Version(this="VERSION", kind="AS OF", expression=sge.Literal.number(found)))
        return pinned

    def table_at_ref(name: str, /, *, database=None):
        current = table(name, database=database)
        table_catalog, db = database if isinstance(database, tuple) else (None, database)
        location = sg.table(name, db=db, catalog=table_catalog, quoted=True)
        if not in_contract(location):
            return current
        query = sg.select("*").from_(pin(location, f"Table '{name}' has"))
        # The snapshot can have other columns than the table has now; the catalog only
        # knows the current types, so a column it no longer has is typed from the result.
        cursor = raw_sql(query.where("1 = 0").sql(con.dialect))
        try:
            description = cursor.description
        finally:
            cursor.close()
        schema = {}
        for column, athena_type, *_ in description:
            if column in current.columns:
                schema[column] = current.schema()[column]
            else:
                try:
                    schema[column] = con.compiler.type_mapper.from_string(athena_type)
                except Exception:
                    schema[column] = dt.unknown
        return sql(query.sql(con.dialect), schema=schema)

    def pin_query(query: str, dialect) -> str:
        tree = sg.parse_one(query, dialect=dialect)
        ctes = {cte.alias_or_name.lower() for cte in tree.find_all(sge.CTE)}
        for location in list(tree.find_all(sge.Table)):
            if in_contract(location) and location.name.lower() not in ctes and not location.args.get("version"):
                location.replace(pin(location, f"The SQL quality rule reads '{location.name}', which has"))
        return tree.sql(dialect=dialect)

    def sql_at_ref(query: str, /, *, schema=None, dialect=None):
        return sql(pin_query(query, dialect or con.dialect), schema=schema, dialect=dialect)

    def raw_sql_at_ref(query, **kwargs):
        if isinstance(query, str):
            query = pin_query(query, con.dialect)
        return raw_sql(query, **kwargs)

    con.table, con.sql, con.raw_sql = table_at_ref, sql_at_ref, raw_sql_at_ref
