"""Keep the Postgres and Redshift connections of a test to reading, also when a query gets past `sql_guard`.

ibis finds the columns of a query by creating a temporary view of it, which a read-only transaction refuses. This module
re-binds ``_get_schema_using_query`` on a connected backend with one that asks for the query's result without its rows.
"""

import types


def make_read_only(con) -> None:
    # psycopg opens each transaction as READ ONLY. ibis runs its queries in one, also on an autocommit connection.
    con.con.read_only = True
    con._get_schema_using_query = types.MethodType(_get_schema_using_query, con)


def use_standard_strings(con) -> None:
    """Read a backslash in an ordinary string as itself, as `sql_guard` and ibis do, whatever the database is set to.

    Redshift always reads it as an escape and has no such setting."""
    if not is_redshift(con):
        with con.con.transaction(), con.con.cursor() as cursor:
            cursor.execute("SET standard_conforming_strings = on")


def is_redshift(con) -> bool:
    from datacontract.engines.ibis.connections.redshift_compiler import RedshiftCompiler

    return isinstance(con.compiler, RedshiftCompiler)


def _get_schema_using_query(self, query: str):
    """Drop-in for ``Backend._get_schema_using_query`` without the temporary view."""
    import ibis.expr.schema as sch
    import sqlglot

    written = sqlglot.parse_one(query, read=self.dialect).sql(self.dialect)
    with self.con.cursor() as cursor, self.con.transaction():
        # The server refuses to prepare several statements at once.
        cursor.execute(f"SELECT * FROM ({written}) AS t LIMIT 0", prepare=True)
        names = [column.name for column in cursor.description]
        result = cursor.pgresult
        columns = [(result.ftype(i), result.fmod(i)) for i in range(len(names))]
        if len(set(names)) != len(names):
            raise ValueError("The query has several columns of the same name.")
        # Redshift has no enum types
        is_enum = (
            "FALSE" if is_redshift(self) else "EXISTS(SELECT 1 FROM pg_catalog.pg_enum WHERE enumtypid = %(type)s)"
        )
        data_types = [
            cursor.execute(
                f"SELECT CASE WHEN {is_enum} THEN 'enum' ELSE pg_catalog.format_type(%(type)s, %(modifier)s) END",
                {"type": data_type, "modifier": modifier},
            ).fetchone()[0]
            for data_type, modifier in columns
        ]
    type_mapper = self.compiler.type_mapper
    return sch.Schema({name: type_mapper.from_string(text, nullable=True) for name, text in zip(names, data_types)})
