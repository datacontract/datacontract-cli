import re

from sqlglot import Dialect, exp


_SQLGLOT_DIALECTS = {
    "mssql": "tsql",
    "postgresql": "postgres",
    "sqlserver": "tsql",
}


def sqlglot_dialect(server_type: str) -> str:
    """Return the sqlglot dialect that writes the export target's SQL."""
    return _SQLGLOT_DIALECTS.get(server_type, server_type)


def sql_identifier(identifier: str, server_type: str, *, always_quote: bool = False) -> str:
    """Render contract text as one identifier in the selected SQL dialect."""
    if always_quote and server_type in ("clickhouse", "mysql"):
        return f"`{identifier.replace('`', '``')}`"
    dialect = sqlglot_dialect(server_type)
    name_chars = re.escape("".join(Dialect.get_or_raise(dialect).tokenizer_class.VAR_SINGLE_TOKENS))
    bare = re.compile(rf"[_a-zA-Z][\w{name_chars}]*")
    return exp.to_identifier(identifier, quoted=always_quote or not bare.fullmatch(identifier)).sql(dialect=dialect)


def sql_qualified_identifier(identifier: str, server_type: str, *, always_quote: bool = False) -> str:
    """Render each dot-separated component as an identifier, never as SQL grammar."""
    return ".".join(
        sql_identifier(part, server_type, always_quote=always_quote) for part in identifier.split(".")
    )
