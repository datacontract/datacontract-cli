import re

from sqlglot import Dialect, exp
from sqlglot.errors import TokenError
from sqlglot.tokens import TokenType

_SQLGLOT_DIALECTS = {
    "mssql": "tsql",
    "postgresql": "postgres",
    "sqlserver": "tsql",
}

# SQL*Plus and sqlcmd split a script into lines before parsing, so a line break ends even a quoted name.
_CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_TYPE_TOKENS = {
    TokenType.COLON,
    TokenType.COMMA,
    TokenType.DASH,
    TokenType.DOT,
    TokenType.EQ,
    TokenType.GT,
    TokenType.IDENTIFIER,
    TokenType.L_BRACKET,
    TokenType.L_PAREN,
    TokenType.LT,
    TokenType.NUMBER,
    TokenType.R_BRACKET,
    TokenType.R_PAREN,
    TokenType.STAR,
    TokenType.STRING,
}


def sqlglot_dialect(server_type: str) -> str | None:
    """Return the sqlglot dialect that writes the export target's SQL, or None for a server type sqlglot lacks."""
    dialect = _SQLGLOT_DIALECTS.get(server_type, server_type)
    return dialect if Dialect.get(dialect) else None


def sql_identifier(identifier: str, server_type: str, *, always_quote: bool = False) -> str:
    """Render contract text as one identifier in the selected SQL dialect."""
    if _CONTROL_CHARACTERS.search(identifier):
        raise ValueError(f"The name {identifier!r} contains a line break or another control character.")
    if always_quote and server_type in ("clickhouse", "mysql"):
        return f"`{identifier.replace('`', '``')}`"
    dialect = sqlglot_dialect(server_type)
    name_chars = re.escape("".join(Dialect.get_or_raise(dialect).tokenizer_class.VAR_SINGLE_TOKENS))
    bare = re.compile(rf"[_a-zA-Z][\w{name_chars}]*")
    return exp.to_identifier(identifier, quoted=always_quote or not bare.fullmatch(identifier)).sql(dialect=dialect)


def sql_qualified_identifier(identifier: str, server_type: str, *, always_quote: bool = False) -> str:
    """Render each dot-separated component as an identifier, never as SQL grammar."""
    return ".".join(sql_identifier(part, server_type, always_quote=always_quote) for part in identifier.split("."))


def sql_type(type_: str | None, server_type: str) -> str | None:
    """Return a physicalType as written, if it is made of words, numbers, quoted text and type punctuation only."""
    if type_ is None:
        return None
    try:
        tokens = Dialect.get_or_raise(sqlglot_dialect(server_type)).tokenize(type_)
    except TokenError:
        tokens = []
    depth = 0
    for token in tokens:
        depth += (token.token_type == TokenType.L_PAREN) - (token.token_type == TokenType.R_PAREN)
        is_type_token = token.token_type in _TYPE_TOKENS or re.fullmatch(r"[\w ]+", type_[token.start : token.end + 1])
        if token.comments or not is_type_token or depth < 0:
            depth = -1
            break
    # psql and mysql run a backslash command even in the middle of a line.
    if not tokens or depth != 0 or _CONTROL_CHARACTERS.search(type_) or "\\" in type_:
        raise ValueError(f"The physicalType {type_!r} cannot be written as a {server_type} type.")
    return type_
