"""Keep a contract's custom SQL to reading.

A `quality.type: sql` rule computes a number from the data, so a read-only query
is all it ever needs. Anything else -- DDL, DML, `COPY` (a file write on duckdb
and `COPY ... TO PROGRAM` on postgres), `ATTACH`, `INSTALL`/`LOAD`, `SET`,
`PRAGMA`, `CALL` -- is refused, for every data source: a data contract is not
always written by the person whose credentials run it.
"""

import re
from itertools import accumulate
from typing import Optional

import sqlglot
from sqlglot import exp
from sqlglot.dialects.dialect import Dialect
from sqlglot.tokens import TokenType

# `Subquery` covers a parenthesized select, `SetOperation` a UNION/INTERSECT/EXCEPT.
# A `WITH ... SELECT` parses as a Select carrying the CTEs.
_READ_ONLY = (exp.Select, exp.SetOperation, exp.Subquery)

# What still writes when nested in one of those: a data-modifying CTE, and `SELECT ... INTO`.
_WRITES = (exp.Insert, exp.Update, exp.Delete, exp.Merge, exp.Into)

# Hive's and Spark's `TRANSFORM ... USING '<command>'` pipes the rows through a program on the engine.
_RUNS_A_PROGRAM = (exp.QueryTransform,)

# DuckDB functions that run SQL given as text, which this guard cannot read. The mysql
# ones send it to the attached server as is, with what MySQL's own SQL can do.
_RUNS_SQL_TEXT = frozenset({"query", "json_execute_serialized_sql", "mysql_query", "mysql_execute"})

# DuckDB functions that return the settings of the server, which can hold its AWS login, or load that login.
_READS_THE_SERVERS_LOGIN = frozenset({"current_setting", "duckdb_settings", "load_aws_credentials"})

# What a DuckDB query may read its rows from without reading a file: a table by its name, a query, and the functions
# that make rows of their arguments. Any other function there can be one that reads a file.
_READS_NO_FILE = (
    exp.Identifier,
    exp.Table,
    exp.Lateral,
    exp.Query,
    exp.Subquery,
    exp.Values,
    exp.GenerateSeries,
    exp.Unnest,
)

# Postgres functions that act outside the tables a query reads. The connection of a test is read-only (`_read_only` in
# connect.py), which stops a write to a table by any other function, but not all of these.
_POSTGRES_FUNCTIONS = re.compile(
    r"""
    set_config                                          # changes how later queries are read
    | (query|cursor)_to_xml\w* | ts_stat | ts_rewrite    # SQL given as text
    | dblink\w* | crosstab\w* | connectby | xpath_table
    | nextval | setval | pg_notify
    | lo_(import|export|creat|create|from_bytea|put|unlink|truncate|truncate64) | lowrite
    | pg_read_(binary_)?file | pg_stat_file | pg_ls_\w+ | pg_file_\w+ | pg_logdir_ls
    | http | http_(get|head|post|put|patch|delete)      # extensions that reach other systems
    | query_export_to_s3 | table_import_from_s3 | invoke
    | pg_(cancel|terminate)_backend | pg_reload_conf | pg_rotate_logfile\w* | pg_promote
    | pg_switch_(wal|xlog) | pg_(wal|xlog)_replay_(pause|resume) | pg_create_restore_point
    | pg_(start|stop)_backup | pg_backup_(start|stop) | pg_stat_reset\w* | pg_stat_statements_reset
    | pg_(create|copy|drop)_\w*replication_slot | pg_replication_slot_advance | pg_replication_origin_\w+
    | pg_logical_slot_get_\w+ | pg_logical_emit_message | pg_log_backend_memory_contexts
    | pg_(try_)?advisory_\w+ | pg_import_system_collations | pg_sync_replication_slots
    | pg_(restore|clear)_(relation|attribute)_stats | gin_clean_pending_list | brin_(de)?summarize_\w+
    """,
    re.VERBOSE,
)

# Spark's and Hive's: methods of Java classes, SQL given as text, other systems, a file of the server, and secrets.
_SPARK_FUNCTIONS = re.compile(
    r"""
    reflect2? | try_reflect | java_method | remote_query | http_request | read_(kafka|kinesis|pubsub|pulsar)
    | get_splits | get_llap_splits | get_sql_schema | ai_generate_text(_default)? | in_file | secret | try_secret | list_secrets
    """,
    re.VERBOSE,
)

# The functions of each dialect that act outside the tables a query reads: they run SQL given as text, which this guard
# cannot read, reach other systems, the files, programs or secrets of the server, or administer it. Each pattern
# matches a whole name in lower case. DuckDB's are above.
_ACTS_OUTSIDE_THE_TABLES = {
    "postgres": _POSTGRES_FUNCTIONS,
    "redshift": _POSTGRES_FUNCTIONS,
    "databricks": _SPARK_FUNCTIONS,
    "hive": _SPARK_FUNCTIONS,
    "spark": _SPARK_FUNCTIONS,
    "athena": re.compile("query|raw_query|procedure"),
    "trino": re.compile("query|raw_query|procedure"),
    "bigquery": re.compile("external_query"),
    "dremio": re.compile("external_query"),
    "clickhouse": re.compile(
        r"""
        url | urlcluster | file | filecluster | s3 | s3cluster | s3queue | gcs | oss | cosn? | (azureblobstorage|hdfs)(cluster)?
        | (iceberg|deltalake|hudi|paimon)(s3|azure|hdfs|local)?(cluster)? | remote | remotesecure
        | hive | mysql | postgresql | mongodb | redis | sqlite | jdbc | odbc | ytsaurus | arrowflight
        | executable | catboostevaluate | reversednsquery
        """,
        re.VERBOSE,
    ),
    # Mostly functions of packages, so this matches the names of the packages
    "oracle": re.compile(
        r"""
        utl_(http|tcp|smtp|mail|file|inaddr|dbws) | httpuritype | dburitype | xdburitype | urifactory | bfilename
        | dbms_(xmlgen|xmlquery|xslprocessor|sql|ldap|pipe|java\w*|cloud\w*)
        """,
        re.VERBOSE,
    ),
    "snowflake": re.compile(r"system\$((abort|cancel)_\w+|pipe_force_resume|task_dependents_enable)"),
    "tsql": re.compile(
        r"""
        openquery | openrowset | opendatasource | fn_xe_file_target_read_file | fn_trace_gettable
        | fn_get_audit_file(_v2)? | fn_dump_dblog | dm_os_file_exists | dm_os_enumerate_filesystem
        """,
        re.VERBOSE,
    ),
}

# The dialects whose functions of these only read, from another system or a file. Those are refused in the query of an
# untrusted contract only, like the functions of DuckDB that read files.
_ONLY_READS_ELSEWHERE = frozenset({"athena", "bigquery", "clickhouse", "dremio", "oracle", "trino", "tsql"})

# The dialects whose engines read the content of a `/*+ ... */` comment as SQL tokens, and a hint without anything in it
# that they could read past its end: a quote that is not closed, a comment, or a backslash.
_READS_HINTS = frozenset({"databricks", "dremio", "hive", "spark"})
_PLAIN_HINT = re.compile(r"""(?:[\w \t\r\n,.()=]|'[\w \t.$-]*'|"[\w \t.$-]*"|`[\w \t.$-]*`)*""")

# Reserved words that start a statement of T-SQL, which needs no `;` in front of it. sqlglot reads one as an alias, as in
# `SELECT 1 FROM orders EXEC ('...')`. Being reserved, none of them can be a name without quotes.
_STARTS_A_TSQL_STATEMENT = frozenset(
    """
    ALTER BACKUP BEGIN BREAK BULK CHECKPOINT COMMIT CONTINUE CREATE DBCC DEALLOCATE DECLARE DELETE DENY DROP DUMP EXEC
    EXECUTE GOTO GRANT IF INSERT KILL LOAD MERGE PRINT RAISERROR READTEXT RECONFIGURE RESTORE RETURN REVERT REVOKE
    ROLLBACK SAVE SET SETUSER SHUTDOWN TRUNCATE UPDATE UPDATETEXT USE WAITFOR WHILE WRITETEXT
    """.split()
)
# The join hints that hold one of these words: `INNER MERGE JOIN`, `OPTION (MERGE UNION)`
_TSQL_HINT = re.compile(r"MERGE\s+(JOIN|UNION)\b", re.IGNORECASE)

# A string of PostgreSQL in which a backslash escapes the next character. After a line break it goes on at the next quote.
_ESCAPED_STRING = (
    r"'(?:[^'\\]|\\.|''|'(?:[ \t\f\v]|--[^\n\r]*(?=[\n\r]))*[\n\r](?:[ \t\n\r\f\v]|--[^\n\r]*[\n\r])*')*(?:'|\Z)"
)


def _postgres_lexer(plain_string: str) -> re.Pattern:
    """Matches the next token as PostgreSQL's lexer reads it, or what the lexer skips."""
    letter = r"A-Za-z_\x80-\U0010ffff"
    return re.compile(
        "|".join(
            [
                # With a Jinja comment, which sqlglot skips, the text is no SQL, so the server runs nothing of it.
                r"(?P<skipped>[ \t\n\r\f\v]+|--[^\n\r]*|/\*(?:(?!/\*|\*/).)*(?:\*/|\Z)|\{#.*?(?:#\}|\Z))",
                r"(?P<nested_comment>/\*)",
                rf"[eE]{_ESCAPED_STRING}",
                rf"(?:[bBnNxX]|[uU]&)?{plain_string}",
                r'(?:[uU]&)?"(?:[^"]|"")*(?:"|\Z)',
                rf"(?P<tag>\$(?:[{letter}][{letter}0-9]*)?\$).*?(?:(?P=tag)|\Z)",
                rf"[{letter}][{letter}0-9$]*",
                r"[0-9]+(?:\.[0-9]*)?(?:[eE][+-]?[0-9]+)?",
                r".",
            ]
        ),
        re.DOTALL,
    )


_POSTGRES_LEXER = _postgres_lexer(r"'(?:[^']|'')*(?:'|\Z)")
# Redshift reads backslash escapes in every string.
_REDSHIFT_LEXER = _postgres_lexer(_ESCAPED_STRING)

# The part of a sqlglot token before the content of a string or a quoted name, or all of any other token.
_BEFORE_THE_CONTENT = re.compile(r"\$|[^'\"]*['\"]?")

# The functions of _READS_NO_FILE, by the names they have in DuckDB's parse tree.
_DUCKDB_FUNCTIONS_READING_NO_FILE = frozenset({"generate_series", "range", "unnest"})

# What DuckDB's own parser finds in a query, which it does not run: why there is no parse tree, the functions,
# those that rows are read from, and the parts of the table names.
_DUCKDB_PARSE_TREE = """
    SELECT tree ->> '$.error_type', tree ->> '$..function_name', tree ->> '$..function.function_name',
           tree ->> '$..catalog_name', tree ->> '$..schema_name', tree ->> '$..table_name'
    FROM (SELECT json_serialize_sql(?::VARCHAR) AS tree)
"""

# The SQL dialect a quality rule is written in, per ODCS server type. Without it a
# dialect-specific query is parsed as generic SQL and refused for syntax its own
# data source accepts -- BigQuery's backticks, Snowflake's SAMPLE, SQL Server's TOP.
#
# It is the dialect the query is run in, which is not always the server's own:
# the guard must read the query exactly as the engine running it will.
_DIALECT_BY_SERVER_TYPE = {
    # read through duckdb
    "local": "duckdb",
    "s3": "duckdb",
    "gcs": "duckdb",
    "azure": "duckdb",
    "kafka": "duckdb",
    "api": "duckdb",
    "iceberg": "duckdb",
    "duckdb": "duckdb",
    "mysql": "duckdb",
    # spark session backends
    "dataframe": "spark",
    # named by a different spelling in sqlglot
    "sqlserver": "tsql",
    "mssql": "tsql",
    "impala": "hive",
    # same name in sqlglot
    "athena": "athena",
    "bigquery": "bigquery",
    "clickhouse": "clickhouse",
    "databricks": "databricks",
    "dremio": "dremio",
    "exasol": "exasol",
    "hive": "hive",
    "oracle": "oracle",
    "postgres": "postgres",
    "redshift": "redshift",
    "snowflake": "snowflake",
    "trino": "trino",
}


_CHANGES_ITS_MEANING = "The query changes its meaning when it is prepared for the data source, so it was not executed."
_READS_FILES = "The query reads files itself instead of the tables of the contract, so it was not executed."


def dialect_for_server_type(server_type: Optional[str]) -> Optional[str]:
    """The SQL dialect a quality rule on this server type is written in.

    ODCS has no per-rule dialect field, so the server the rule runs against is
    what determines it.
    """
    if server_type is None:
        return None
    return _DIALECT_BY_SERVER_TYPE.get(server_type.lower())


def sqlglot_dialect_by_name(dialect: Optional[str]):
    """The sqlglot dialect to read and write `dialect` SQL with."""
    if dialect == "exasol":
        # ibis registers its own Postgres-based `exasol` dialect over sqlglot's, so by
        # name the dialect would depend on whether ibis has been imported yet.
        from sqlglot.dialects.exasol import Exasol

        return Exasol
    if dialect == "athena":
        # Athena runs queries on Trino. sqlglot's Athena tokenizer also reads Hive's backslash escapes,
        # so it misreads a Trino string such as 'a\'.
        return "trino"
    return dialect


def refusal_reason(query: str, dialect: Optional[str] = None, untrusted_contract: bool = False) -> Optional[str]:
    """Why `query` is refused, or None when it is a single read-only statement. A query of an untrusted contract
    may also only read tables on DuckDB, not files.

    Fails closed: a query that does not parse is refused rather than passed
    through, and so is one that holds a second statement -- a trailing
    `; DROP TABLE orders` must never reach the data source.
    """
    refusal = _refusal_of_text(query, dialect, untrusted_contract)
    if refusal is not None:
        return refusal
    if dialect == "duckdb":
        return _refusal_by_duckdb(query, untrusted_contract)
    # ibis runs sqlglot's rewrite of the query, and so does `_run_scalar` on T-SQL. It writes some strings as SQL: on
    # SQL Server, `FROM orders WITH ('NOLOCK) DELETE FROM orders; SELECT (1')` becomes two statements.
    read = sqlglot_dialect_by_name(dialect)
    if isinstance(read, str) and not Dialect.get(read):
        read = None
    rewritten = sqlglot.parse_one(query, read=read).sql(read)
    if _refusal_of_text(rewritten, dialect, untrusted_contract) is not None:
        return _CHANGES_ITS_MEANING
    return None


def changes_when_ibis_writes_it(query: str, dialect: Optional[str]) -> bool:
    r"""Whether a query that `refusal_reason` accepts is refused as ibis runs it on Postgres and Redshift.

    ibis runs a query as sqlglot writes it back, which can end a string early: E'a\\' becomes e'a\'. What was text in the
    query would then run as SQL."""
    if dialect == "redshift":
        from datacontract.engines.ibis.connections.redshift_compiler import RedshiftOverPostgres as ibis_dialect
    elif dialect == "postgres":
        ibis_dialect = "postgres"
    else:
        return False
    try:
        written = sqlglot.parse_one(query, read=ibis_dialect).sql(ibis_dialect)
    except Exception:
        return False  # ibis cannot write it either
    return _refusal_of_text(written, dialect, untrusted_contract=False) is not None


def _refusal_of_text(query: str, dialect: Optional[str], untrusted_contract: bool) -> Optional[str]:
    if "\0" in query:
        return "The query has a NUL character, at which some data sources stop reading, so it was not executed."
    read = sqlglot_dialect_by_name(dialect)
    if isinstance(read, str) and not Dialect.get(read):
        # An unknown dialect name is about the parser, not the query, so read it as generic SQL
        # rather than refuse a query for how it was labelled.
        read, dialect = None, None
    try:
        statements = sqlglot.parse(query, dialect=read)
        tokens = Dialect.get_or_raise(read).tokenize(query)
        misread = dialect in ("duckdb", "postgres", "redshift") and _is_misread(query, tokens, dialect)
    except Exception as e:
        return _unreadable(e, dialect)

    # A trailing semicolon parses as an extra empty statement.
    statements = [statement for statement in statements if statement is not None]
    if len(statements) != 1 or not isinstance(statements[0], _READ_ONLY) or statements[0].find(*_WRITES):
        return "A quality rule query must be a single read-only query, so it was not executed."
    if statements[0].find(*_RUNS_A_PROGRAM):
        return "The query runs a program with TRANSFORM, so it was not executed."
    comments = [comment for token in tokens for comment in token.comments]
    # Some engines end a block comment at the first `*/`, others nest them, so a `/*` inside a block comment can hide
    # a statement from this guard. A line comment ends at the line break, apart from the case below. The tokens hold
    # the text of both kinds, as it stands between the delimiters.
    if any("/*" in comment and f"/*{comment}*/" in query for comment in comments):
        return (
            "The query has a block comment that contains `/*`, which data sources end in different places, "
            "so it was not executed."
        )
    if dialect in _READS_HINTS:
        for comment in comments:
            is_hint = f"/*+{comment}*/" in query
            # Impala, which is read as Hive, also takes `-- +straight_join` and `/* +straight_join */` as hints
            if dialect == "hive" and comment.lstrip().startswith("+"):
                is_hint, comment = True, comment.lstrip()[1:]
            if is_hint and not _PLAIN_HINT.fullmatch(comment):
                return (
                    "The query has a hint that is more than words, numbers and quoted names, which data sources can "
                    "read past its end, so it was not executed."
                )
    # The parser of Dremio takes `/***/` as the start of a comment, not as all of it.
    if dialect == "dremio" and "*" in comments:
        return "The query has the comment `/***/`, which Dremio reads past its end, so it was not executed."
    if dialect == "tsql":
        for token in tokens:
            # sqlglot reads `0x1USE` as one name, SQL Server as the number 0x1 and the word USE
            text = re.sub(r"^0[xX][0-9a-fA-F]*", "", query[token.start : token.end + 1])
            if (
                text[:1].isalpha()
                and token.token_type != TokenType.NATIONAL_STRING
                and not _STARTS_A_TSQL_STATEMENT.isdisjoint(text.upper().split())
                and not _TSQL_HINT.match(query, token.start)
            ):
                return f"The query has the statement {text.upper()} in it, so it was not executed."
    # Impala and BigQuery read a backslash in a quoted name as an escape, so the name goes on after "\`".
    if dialect in ("bigquery", "hive") and any(
        token.token_type == TokenType.IDENTIFIER and query[token.start : token.end + 1].endswith("\\`")
        for token in tokens
    ):
        return "The query has a name that ends in a backslash, which the data source reads past its end, so it was not executed."
    # Spark continues a `--` comment onto the next line when the line ends in a backslash. Comments of both kinds
    # count, as a block comment of the same text elsewhere in the query would make a line comment look like one.
    if dialect in ("databricks", "hive", "spark") and any(comment.endswith("\\") for comment in comments):
        return (
            "The query has a comment that ends in a backslash, which Spark continues on the next line, "
            "so it was not executed."
        )
    if misread:
        return (
            f"The query has a string, a comment or a name that {dialect} reads differently from this check, "
            "which can hide a statement, so it was not executed."
        )
    if dialect in _ACTS_OUTSIDE_THE_TABLES and (untrusted_contract or dialect not in _ONLY_READS_ELSEWHERE):
        called = []
        for function in statements[0].find_all(exp.Func):
            name = function.name if isinstance(function, exp.Anonymous) else function.sql_name()
            # Of Postgres' ts_rewrite, only the form with two arguments takes SQL
            if name.lower() != "ts_rewrite" or len(function.expressions) == 2:
                called.append(name)
        if dialect in ("postgres", "redshift"):
            # Postgres reads `(x).f` as f(x) when x has no column f, and so `x.f` for a whole row x. Two of the names are
            # too likely to be a column to refuse them there.
            attributes = [dot.name for dot in statements[0].find_all(exp.Dot)]
            attributes += [column.name for column in statements[0].find_all(exp.Column) if len(column.parts) > 1]
            called += [name for name in attributes if name.lower() not in ("http", "invoke")]
            # sqlglot reads U&"\0066" as `U & "\0066"`, for Postgres it is the name f
            if re.search(r'(?<![\w$])u&"', query, re.IGNORECASE):
                return 'The query has a name with Unicode escapes (U&"..."), so it was not executed.'
        if dialect == "oracle":
            called += [identifier.name for identifier in statements[0].find_all(exp.Identifier)]
        for name in called:
            if _ACTS_OUTSIDE_THE_TABLES[dialect].fullmatch(name.lower()):
                return f"The query uses {name}, which acts outside the tables it reads, so it was not executed."
    if dialect == "duckdb":
        for function in statements[0].find_all(exp.Anonymous):
            if (refusal := _refusal_of_duckdb_function(function.name)) is not None:
                return refusal
        if untrusted_contract:
            # DuckDB takes S3 options such as the endpoint from the query string of a URL, also of one a query builds,
            # so reading a file of the allowed location could send the request, signed with the server's login, to
            # any host. DuckDB also reads a file that is named as a table, joining the parts of a qualified name.
            for row_source in statements[0].find_all(exp.Table, exp.Lateral, exp.From, exp.Join):
                names_a_url = isinstance(row_source, exp.Table) and any("://" in part.name for part in row_source.parts)
                if not isinstance(row_source.this, _READS_NO_FILE) or names_a_url:
                    return _READS_FILES
    return None


def _refusal_of_duckdb_function(name: str) -> Optional[str]:
    if name.lower() in _RUNS_SQL_TEXT:
        return f"The query runs SQL given as text with {name}, so it was not executed."
    if name.lower() in _READS_THE_SERVERS_LOGIN:
        return f"The query reads the settings or the login of the server with {name}, so it was not executed."
    return None


def _with_plain_spaces(query: str) -> str:
    """The query with each no-break or similar space that DuckDB reads as a plain one replaced by it."""
    if query.isascii():
        return query
    import duckdb

    # DuckDB replaces them except where it takes them to be in quotes. It does not know block comments there, so a query
    # put into one comes back with just that done.
    in_a_comment = f"/* {query.replace('/*', '  ').replace('*/', '  ')} */ SELECT 1"
    replaced = duckdb.extract_statements(in_a_comment)[0].query[3:]
    return "".join(old if old.isascii() else new for old, new in zip(query, replaced))


def _refusal_by_duckdb(query: str, untrusted_contract: bool) -> Optional[str]:
    """Why DuckDB's own parser refuses `query`. sqlglot takes some of what DuckDB reads as the name of a file for
    something else, such as an alias in `FROM (TABLE 's3://...')`, and ibis runs the query as sqlglot writes it, where a
    quoted name can turn into SQL."""
    try:
        import duckdb
        import ibis
    except ImportError:
        return None  # nothing can run the query; connecting reports the missing package

    with duckdb.connect(config={"enable_external_access": "false"}) as con:
        # What ibis runs for a quality rule, and what it writes for a row filter
        backend = ibis.duckdb.from_connection(con)
        texts = [query]
        for write in (
            # without a schema, ibis would run the query to get it
            lambda: backend.compile(backend.sql(query, schema={"value": "int64"})),
            lambda: sqlglot.parse_one(query, read="duckdb").sql("duckdb"),
        ):
            try:
                texts.append(write())
            except RecursionError:
                if untrusted_contract:  # depends on the depth of the call, so it may work when the query runs
                    return "The query is nested too deeply to check what it reads, so it was not executed."
            except Exception:
                pass  # fails when the query runs, too, so that DuckDB does not get this text
        for text in texts:
            try:
                types = [statement.type for statement in con.extract_statements(text)]
            except duckdb.Error:
                continue  # DuckDB cannot run it either
            # DuckDB splits a PIVOT without a list of values into CREATE TYPE statements and the SELECT.
            if types[-1:] != [duckdb.StatementType.SELECT] or set(types[:-1]) - {duckdb.StatementType.CREATE}:
                return _CHANGES_ITS_MEANING
            if len(types) > 1:
                text = _with_pivot_values(text, con)
            error, functions, row_functions, *names = con.execute(_DUCKDB_PARSE_TREE, [text]).fetchone()
            if error:
                if untrusted_contract:
                    return "DuckDB could not list what the query reads, so it was not executed."
                continue
            for function in functions:
                if (refusal := _refusal_of_duckdb_function(function)) is not None:
                    return refusal
            if untrusted_contract and (
                any("://" in name for part in names for name in part)
                or not _DUCKDB_FUNCTIONS_READING_NO_FILE.issuperset(row_functions)
            ):
                return _READS_FILES
    return None


def _with_pivot_values(query: str, con) -> str:
    """The query with a list of values for each PIVOT that takes its columns from the data, as DuckDB gives no parse tree
    without one. DuckDB makes a CREATE TYPE statement of each such column, so there is one less after a list at the right
    place, and any other place changes nothing."""
    import duckdb

    text = _with_plain_spaces(query).encode()
    missing = len(con.extract_statements(text.decode())) - 1
    for offset in sorted((offset for offset, _ in duckdb.tokenize(text.decode())), reverse=True):
        candidate = text[:offset] + b" IN (NULL) " + text[offset:]
        try:
            still_missing = len(con.extract_statements(candidate.decode())) - 1
        except duckdb.Error:
            continue
        if still_missing < missing:
            text, missing = candidate, still_missing
        if not missing:
            break
    return text.decode()


def _is_misread(query: str, tokens: list, dialect: str) -> bool:
    """Whether the database reads SQL in what sqlglot reads as a string, a quoted name, a comment or a space, or reads
    the `$` that starts a string as part of a name."""
    if dialect == "duckdb":
        try:
            import duckdb
        except ImportError:
            return False  # nothing can run the query; connecting reports the missing package

        query = _with_plain_spaces(query)
        byte_offsets = {offset for offset, _ in duckdb.tokenize(query)}
        offsets = accumulate((len(character.encode()) for character in query), initial=0)
        starts = {index for index, offset in enumerate(offsets) if offset in byte_offsets}
    else:
        starts = set()
        for token in (_REDSHIFT_LEXER if dialect == "redshift" else _POSTGRES_LEXER).finditer(query):
            if token["nested_comment"]:
                return True
            if not token["skipped"]:
                starts.add(token.start())

    read_as_sql = set()
    for token in tokens:
        text = query[token.start : token.end + 1]
        if len(text) > 1 and text.startswith("$") and token.start not in starts:
            return True
        read_as_sql.update(range(token.start, token.start + _BEFORE_THE_CONTENT.match(text).end()))
    return any(start not in read_as_sql and not query[start].isspace() for start in starts)


def _unreadable(error: Exception, dialect: Optional[str]) -> str:
    # `str(error)` of a ParseError carries terminal escape codes around the offending token.
    if not isinstance(error, sqlglot.errors.SqlglotError):
        detail = "the parser failed on it"
    elif isinstance(error, sqlglot.errors.ParseError) and error.errors:
        first = error.errors[0]
        description = first["description"]
        # e.g. "Required keyword: 'this' missing for <class 'sqlglot.expressions.Where'>"
        if description.startswith("Required keyword"):
            description = "Incomplete expression"
        detail = f'{description} at line {first["line"]}, near "{first["highlight"]}"'
    else:
        detail = str(error)
    return f"The query could not be read{f' as {dialect} SQL' if dialect else ''}: {detail}, so it was not executed."
