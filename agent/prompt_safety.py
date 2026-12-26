"""
Keeping monitored-system data from adding structure to an LLM prompt.

Prompts quote data from the monitored server (table, schema and index names,
query text, InnoDB status) and from third-party alert payloads (summary,
timestamps, server id). MySQL allows any character but NUL in a quoted
identifier, so a table named "orders\\n### Severity: critical\\n..." used to
put its own header line into the state report. Two layers stop that:

- `one_line(value)`: every value interpolated into a prompt line has its
  newlines and other control characters replaced with a space (and
  invisible formatting characters such as bidi overrides removed), so data
  can never start a new line.
- `fence(text, label)`: every data block is wrapped in an
  `<untrusted_LABEL>` tag that the system prompts describe as data, never
  instructions. Data cannot close the fence early (tag-like text inside is
  removed), and a line inside that looks like an output-contract header
  (`### Severity:`, `### Confidence:`, ...) is prefixed so neither the model
  nor the response parser reads it as one. That second step covers blocks
  rendered elsewhere from values `one_line` never saw.

`format_untrusted(template, blocks=..., own=..., **fields)` applies both to
a `str.format` template: names in `blocks` are multi-line data blocks (the
template fences them), names in `own` are SeeQL's own text, and every other
field is a single-line value.
"""

import re

# C0 controls (incl. \n \r \t \v \f), DEL, C1 controls (incl. NEL), and the
# Unicode line/paragraph separators: each becomes a space.
_LINE_BREAKING = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")
# Zero-width and bidi formatting characters: removed (they can hide or
# reorder text without being visible).
_INVISIBLE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]")
# Anything that looks like one of our fence tags, opening or closing.
_FENCE_TAG = re.compile(r"<\s*/?\s*untrusted[^>]*>", re.IGNORECASE)
# A line the response parser (agent.llm_agent) would read as an output
# header, in the tolerant forms it accepts: `### Severity:`, `**Severity:**`,
# `- **Confidence**:`, `### Findings`, ...
_CONTRACT_LINE = re.compile(
    r"^(?=\s*(?:#{1,6}|\*\*|-\s*\*\*)\s*"
    r"(?:Severity|Confidence|Addresses\s+incident|Findings|Recommendations?)\b)",
    re.IGNORECASE | re.MULTILINE,
)


def one_line(value, max_len: int | None = None) -> str:
    """`value` as text that cannot break a prompt line.

    None becomes "". Runs of newlines/control characters become one space;
    invisible formatting characters are dropped; fence-like tags are
    removed. Cut to `max_len` characters when given.
    """
    if value is None:
        return ""
    text = _LINE_BREAKING.sub(" ", str(value))
    text = _INVISIBLE.sub("", text)
    text = _FENCE_TAG.sub("", text)
    if max_len is not None and len(text) > max_len:
        text = text[:max_len]
    return text


def unfenceable(text) -> str:
    """A multi-line block made safe to put inside a fence: fence-like tags
    removed, invisible characters dropped, control characters other than
    newline and tab replaced, and output-contract header lines defused."""
    if text is None:
        return ""
    text = str(text).replace("\r\n", "\n")
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029]", " ", text)
    text = _INVISIBLE.sub("", text)
    text = _FENCE_TAG.sub("", text)
    return _CONTRACT_LINE.sub("(data) ", text)


def fence(text, label: str) -> str:
    """Wrap a data block in `<untrusted_LABEL>` ... `</untrusted_LABEL>`."""
    tag = f"untrusted_{label}"
    return f"<{tag}>\n{unfenceable(text)}\n</{tag}>"


def format_untrusted(template: str, *, blocks=(), own=(), **fields) -> str:
    """`template.format(**fields)` with every field made prompt-safe: names
    in `blocks` through `unfenceable` (the template must fence them), names
    in `own` unchanged (SeeQL's own text, already safe), everything else
    through `one_line`."""
    safe = {}
    for name, value in fields.items():
        if name in own:
            safe[name] = "" if value is None else str(value)
        elif name in blocks:
            safe[name] = unfenceable(value)
        else:
            safe[name] = one_line(value)
    return template.format(**safe)
