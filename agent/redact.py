"""
SQL-literal redaction (P0-9, P2-7).

Several paths put raw statement text in front of the LLM: `trx_query` in the
structured state report, the live `get_live_processlist`/`get_live_locks`/
`get_live_transactions` tools, `search_slow_log` (real SQL from the slow
query log), the replay timeline's lock-wait entries, and the EXPLAIN tools'
echoed query text. All of that can carry literal values from the workload —
emails, phone numbers, internal IDs — which is customer data, not schema
metadata.

`redact_sql` masks literal values (quoted strings, numbers, hex blobs),
comment text (`/* ... */`, `-- ...`, `# ...` — applications tag statements
with user ids and emails there) and unquoted email addresses, while leaving
keywords, identifiers, and structure intact, so the model still sees enough
to reason about the query shape. `maybe_redact` is the call site
helper: it reads `agent.redact_sql_literals` from config on every call (so
config changes/test monkeypatches take effect immediately) and applies
`redact_sql` only when the flag is on. The flag defaults to True — redaction
is privacy-first and opt-out, not opt-in.

Redaction is a presentation-layer concern: it must never be applied to SQL
text before it is executed against MySQL (e.g. `EXPLAIN FORMAT=JSON ...`).
Only the text that is returned to the model/prompt goes through
`maybe_redact`.
"""

import re

from config import get_config

# Match both single- and double-quoted string literals. In default MySQL
# sql_mode a double-quoted `"a@b.com"` is a *string literal* (same as single
# quotes), so it carries workload data and must be masked. (Under the rare
# ANSI_QUOTES sql_mode `"..."` is instead an identifier — SeeQL targets the
# default mode, so masking it there is an acceptable, safe over-redaction.)
#
# One left-to-right tokenizer so the first construct wins at each position:
# a `--` inside a string stays part of the string, a quote inside a comment
# can't open a "string" that swallows the real ones after it, and backtick
# identifiers are left alone. Strings and block comments that run off the
# end of the text (statement text is often cut at a fixed length) are
# masked to the end.
_TOKEN = re.compile(
    r"(?P<str>'(?:[^'\\]|\\.)*(?:'|$)|\"(?:[^\"\\]|\\.)*(?:\"|$))"
    r"|(?P<ident>`[^`]*`)"
    r"|(?P<block>/\*(?P<hint>\+)?.*?(?:\*/|$))"
    # `--` starts a comment only when followed by whitespace (MySQL rule).
    r"|(?P<line>(?P<lead>--(?=\s|$)|\#)[^\n]*)"
    # Bounded (RFC length limits) so a long unbroken run of word characters
    # can't make the scan quadratic.
    r"|(?P<email>[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){0,8}\.[A-Za-z]{2,24})"
    r"|(?P<hex>\b0x[0-9a-fA-F]+\b)"
    r"|(?P<num>\b\d+(?:\.\d+)?\b)",
    re.DOTALL,
)


def _mask_token(m: re.Match) -> str:
    if m.group("str") is not None:
        return "'?'"
    if m.group("ident") is not None:
        return m.group("ident")
    if m.group("block") is not None:
        return "/*+ ? */" if m.group("hint") else "/* ? */"
    if m.group("line") is not None:
        return f"{m.group('lead')} ?"
    return "?"  # email, hex blob, number


def redact_sql(sql: str | None) -> str | None:
    """Mask literal values in SQL text (strings, numbers, hex blobs),
    comment text and unquoted emails while keeping structure readable. Used
    before statement text reaches an LLM prompt when
    agent.redact_sql_literals is on."""
    if not sql:
        return sql
    return _TOKEN.sub(_mask_token, sql)


def maybe_redact(sql: str | None) -> str | None:
    """Return redact_sql(sql) when agent.redact_sql_literals is enabled
    (default: True), else return sql unchanged. Reads config fresh on every
    call — this is called per-row/per-field on small strings, so the cost
    of not caching is negligible and it keeps behavior correct if config
    is reloaded (or monkeypatched in tests) between calls."""
    enabled = get_config().get("agent", {}).get("redact_sql_literals", True)
    return redact_sql(sql) if enabled else sql


# --- Error text -------------------------------------------------------------
#
# MySQL error messages quote statement text and values: a syntax error prints
# the rest of the statement after `near '...'` (without escaping the quotes
# inside it), "Duplicate entry '...'" prints the value. Returning `str(e)` to
# the LLM or an MCP client put back exactly the literals redact_sql masks.

# mysql.connector's "1064 (42000): " prefix: kept, it says what went wrong.
_ERRNO_PREFIX = re.compile(r"^\s*(\d{3,5})\s*(?:\([0-9A-Z]{5}\))?\s*:\s*")
# An apostrophe inside an English contraction in MySQL's own message text
# ("doesn't", "Can't"): not a quote.
_CONTRACTION = re.compile(r"(?<=[A-Za-z])'(?=(?:t|s|re|ve|ll|d|m)\b)")
_APOSTROPHE = "’"

# Errors whose quoted parts MySQL fills with names (database, table, column,
# key), never values: unknown database, ambiguous column, unknown column, no
# such table, no such key. The name is what the model needs to fix its
# statement, and names are not masked anywhere else. The text is kept only
# when every quoted part looks like a name.
_NAME_ERRNOS = frozenset({1049, 1052, 1054, 1146, 1176})
_NAME = re.compile(r"(?=.*[A-Za-z_$])[\w$]+(?:\.[\w$]+)*")
# Where 1054 found the column.
_CLAUSES = frozenset({
    "field list", "where clause", "on clause", "order clause", "group statement",
    "having clause", "from clause", "IN on",
})
_QUOTED = re.compile(r"'([^']*)'")


def _names_only(body: str) -> bool:
    plain = _CONTRACTION.sub(_APOSTROPHE, body)
    parts = _QUOTED.findall(plain)
    if not parts or "'" in _QUOTED.sub("", plain):
        return False
    return all(part in _CLAUSES or _NAME.fullmatch(part) for part in parts)


def redact_error(text: str | None) -> str | None:
    """Mask literal values in database error text.

    Quoting in MySQL error text is not balanced (the `near '...'` excerpt
    is printed with its own quotes unescaped), so quote pairs can't be
    trusted: everything from the first single quote to the last one becomes
    '?' (to the end when there is only one). Errors that quote only names
    (unknown column, no such table, ...) are returned as they are. The rest
    goes through
    redact_sql (double-quoted strings, numbers, emails, comments); the
    errno/SQLSTATE prefix and the message wording are kept."""
    if not text:
        return text
    m = _ERRNO_PREFIX.match(text)
    prefix, body = (text[:m.end()], text[m.end():]) if m else ("", text)
    if m and int(m.group(1)) in _NAME_ERRNOS and _names_only(body):
        return text
    if _APOSTROPHE not in body:
        body = _CONTRACTION.sub(_APOSTROPHE, body)
        restore = True
    else:
        restore = False  # the text has its own; leave both kinds as they are
    first, last = body.find("'"), body.rfind("'")
    if first != -1:
        body = body[:first] + "'?'" + (body[last + 1:] if last > first else "")
    body = redact_sql(body)
    if restore:
        body = body.replace(_APOSTROPHE, "'")
    return prefix + body


def maybe_redact_error(error) -> str:
    """str(error) through redact_error when agent.redact_sql_literals is on
    (default), for error text returned to the LLM or an MCP client. Logs
    keep the raw text."""
    text = str(error)
    enabled = get_config().get("agent", {}).get("redact_sql_literals", True)
    return redact_error(text) if enabled else text
