import re

import sqlglot
from sqlglot import Dialect, exp
from sqlglot.errors import SqlglotError, TokenError
from sqlglot.tokens import TokenType

_SQLGLOT_DIALECTS = {
    "mssql": "tsql",
    "postgresql": "postgres",
    "sqlserver": "tsql",
}
# BigQuery and ClickHouse read a backslash in a quoted name as an escape, but older sqlglot versions write it as is.
_UNESCAPED_BACKSLASH_DIALECTS = {
    dialect for dialect in ("bigquery", "clickhouse") if exp.to_identifier("\\", quoted=True).sql(dialect)[1:-1] == "\\"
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
# Types nest in angle brackets, as in ARRAY<STRUCT<a INT, b STRING>>, only in these dialects and after these words.
# Any other `<` may compare values, and a comma before the next `>` would start a new column.
_ANGLE_BRACKET_DIALECTS = {"bigquery", "databricks"}
_ANGLE_BRACKET_TYPES = {TokenType.ARRAY, TokenType.MAP, TokenType.STRUCT}
# A type may say how its values are stored and whether they may be null, but nothing that runs, such as a default, a
# check or a generated value.
_VALUE_ATTRIBUTES = (
    exp.CharacterSetColumnConstraint,
    exp.CollateColumnConstraint,
    exp.NotNullColumnConstraint,
    exp.ZeroFillColumnConstraint,
)
# sqlglot does not know the arguments of every type, such as Oracle's INTERVAL DAY(2) TO SECOND(6), so a type it cannot
# read is read again with a space for each of its numeric arguments, as numbers alone cannot run anything. The space
# keeps the words around an argument apart, such as numeric(10)DEFAULT.
_NUMERIC_ARGUMENTS = re.compile(r"\(\s*\d+(\s*,\s*\d+)*\s*\)")


def sqlglot_dialect(server_type: str) -> str | None:
    """Return the sqlglot dialect that writes the export target's SQL, or None for a server type sqlglot lacks."""
    dialect = _SQLGLOT_DIALECTS.get(server_type, server_type)
    return dialect if Dialect.get(dialect) else None


def sql_identifier(identifier: str, server_type: str, *, always_quote: bool = False) -> str:
    """Render contract text as one identifier in the selected SQL dialect."""
    if _CONTROL_CHARACTERS.search(identifier):
        raise ValueError(f"The name {identifier!r} contains a line break or another control character.")
    dialect = sqlglot_dialect(server_type)
    if (always_quote and server_type == "clickhouse") or dialect in _UNESCAPED_BACKSLASH_DIALECTS:
        identifier = identifier.replace("\\", "\\\\")
    if always_quote and server_type in ("clickhouse", "mysql"):
        return f"`{identifier.replace('`', '``')}`"
    name_chars = re.escape("".join(Dialect.get_or_raise(dialect).tokenizer_class.VAR_SINGLE_TOKENS))
    bare = re.compile(rf"[_a-zA-Z][\w{name_chars}]*")
    return exp.to_identifier(identifier, quoted=always_quote or not bare.fullmatch(identifier)).sql(dialect=dialect)


def sql_qualified_identifier(identifier: str, server_type: str, *, always_quote: bool = False) -> str:
    """Render each dot-separated component as an identifier, never as SQL grammar."""
    return ".".join(sql_identifier(part, server_type, always_quote=always_quote) for part in identifier.split("."))


def sql_type(type_: str | None, server_type: str) -> str | None:
    """Return a physicalType as written, if it is made of words, numbers, quoted text and type punctuation only,
    with balanced parentheses, and commas only inside them or inside a nested type's angle brackets, and if the
    dialect reads it as one type followed by nothing but attributes of its values. A type that sqlglot cannot read,
    such as Postgres' bit varying(10), must be made of words and numeric arguments, none of which starts a clause."""
    if type_ is None:
        return None
    dialect = sqlglot_dialect(server_type)
    try:
        tokens = Dialect.get_or_raise(dialect).tokenize(type_)
    except TokenError:
        tokens = []
    closers: list[TokenType] = []
    previous: TokenType | None = None
    for token in tokens:
        kind = token.token_type
        if token.comments or not (kind in _TYPE_TOKENS or re.fullmatch(r"[\w ]+", type_[token.start : token.end + 1])):
            break
        if closers[-1:] == [kind]:
            closers.pop()
        elif kind == TokenType.R_PAREN or (kind == TokenType.COMMA and not closers):
            break
        elif kind == TokenType.L_PAREN:
            closers.append(TokenType.R_PAREN)
        elif kind == TokenType.LT and previous in _ANGLE_BRACKET_TYPES and dialect in _ANGLE_BRACKET_DIALECTS:
            closers.append(TokenType.GT)
        previous = kind
    else:
        if tokens and not closers and not _CONTROL_CHARACTERS.search(type_):
            for candidate in (type_, _NUMERIC_ARGUMENTS.sub(" ", type_)):
                # In a column definition, sqlglot reads a name it does not know as a user-defined type.
                try:
                    statements = sqlglot.parse(f"CREATE TABLE t (c {candidate})", read=dialect)
                except SqlglotError:
                    continue
                schema = statements[0].this if len(statements) == 1 and isinstance(statements[0], exp.Create) else None
                columns = schema.expressions if isinstance(schema, exp.Schema) else []
                if (
                    len(columns) == 1
                    and isinstance(columns[0], exp.ColumnDef)
                    and isinstance(columns[0].args.get("kind"), exp.DataType)
                    and all(isinstance(constraint.kind, _VALUE_ATTRIBUTES) for constraint in columns[0].constraints)
                ):
                    return type_
                break
            else:
                # The words that sqlglot reads as the start of a clause in a column definition: the first four are
                # read outside of its CONSTRAINT_PARSERS.
                clause_words = {"AS", "ALIAS", "CONSTRAINT", "MATERIALIZED"} | {
                    key.split()[0] for key in Dialect.get_or_raise(dialect).parser_class.CONSTRAINT_PARSERS
                }
                words = _NUMERIC_ARGUMENTS.sub(" ", type_).split()
                if all(re.fullmatch(r"\w+(\.\w+)*", word) and word.upper() not in clause_words for word in words):
                    return type_
    raise ValueError(f"The physicalType {type_!r} cannot be written as a {server_type} type.")
