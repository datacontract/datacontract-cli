r"""The SQL that ibis sends to Redshift, with string literals that end where Redshift ends them.

Redshift rides ibis's Postgres backend (see ``redshift_patch``). Postgres reads a
backslash in an ordinary string as itself, Redshift reads it as an escape. The
Postgres literal for a value that starts with ``\'`` is ``'\''...'``, which ends at
its third quote on Redshift, so the rest of the value would run as SQL.
"""

import re

from ibis.backends.sql.compilers.postgres import PostgresCompiler
from ibis.backends.sql.dialects import Postgres
from sqlglot import exp


class RedshiftOverPostgres(Postgres):
    """The Postgres dialect, except that a backslash before a quote is an escape in every string.

    Strings without such a backslash are read and written as in the Postgres dialect.
    """

    class Tokenizer(Postgres.Tokenizer):
        # Ends a string where `refusal_reason` does, which reads custom SQL and row filters as sqlglot's `redshift`.
        STRING_ESCAPES = ["'", "\\"]
        # Newer versions of sqlglot resolve these escapes, so that a `\\d` in a pattern would be sent as `\d`.
        NUMERIC_ESCAPES = {}
        DROP_UNKNOWN_ESCAPES = False

    class Generator(Postgres.Generator):
        def escape_str(self, text, *args, **kwargs):
            # After an even number of backslashes a quote ends the string whether or not they are escapes.
            text = re.sub(r"(?<!\\)\\+(?='|\Z)", lambda run: run[0] + "\\" * (len(run[0]) % 2), text)
            return super().escape_str(text, *args, **kwargs)

        def rawstring_sql(self, expression):
            # The inherited method doubles every backslash of a `$$...$$` string when STRING_ESCAPES has one.
            return self.literal_sql(exp.Literal.string(expression.this))

        def bytestring_sql(self, expression):
            # The Postgres tokenizer has already resolved the escapes of an `E'...'` string at this point.
            expression = expression.copy()
            unescaped = Postgres.UNESCAPED_SEQUENCES
            expression.set("this", re.sub(r"\\.", lambda pair: unescaped.get(pair[0], pair[0]), expression.this))
            return super().bytestring_sql(expression)


# sqlglot derives these from STRING_ESCAPES when it creates the class. As they would be, the dialect would also read
# `\n` or `\\` in an ordinary string as one character, and write every backslash twice.
RedshiftOverPostgres.UNESCAPED_SEQUENCES = {}
RedshiftOverPostgres.ESCAPED_SEQUENCES = Postgres.ESCAPED_SEQUENCES
RedshiftOverPostgres.STRINGS_SUPPORT_ESCAPED_SEQUENCES = False


class RedshiftCompiler(PostgresCompiler):
    __slots__ = ()

    dialect = RedshiftOverPostgres
