"""SQL text as the dashboard displays it: literal values masked.

Lock waits, open transactions, slow-log rows, query samples and EXPLAIN
conditions are statement text as MySQL ran it, so they carry the workload's
values (emails, passwords, card numbers). The dashboard shows them through
display_sql, which masks string and number literals, comments and emails
with agent.redact.redact_sql and keeps keywords and identifiers, unless
`dashboard.show_sql_literals: true`.

Only text shown for reading goes through here. Statements the dashboard
builds for the operator to copy and run (KILL <pid>, ALTER TABLE ... ADD
INDEX) are made from ids and identifiers and are left as they are.
"""

import json

from agent.redact import redact_sql
from config import get_config


def show_sql_literals() -> bool:
    """`dashboard.show_sql_literals` (default false), read on every call."""
    return bool((get_config().get("dashboard") or {}).get("show_sql_literals", False))


def display_sql(sql):
    """`sql` with literals masked, unless dashboard.show_sql_literals."""
    if not sql or not isinstance(sql, str) or show_sql_literals():
        return sql
    return redact_sql(sql)


def _mask_conditions(node):
    if isinstance(node, dict):
        return {k: (redact_sql(v) if isinstance(v, str) and "condition" in k
                    else _mask_conditions(v))
                for k, v in node.items()}
    if isinstance(node, list):
        return [_mask_conditions(v) for v in node]
    return node


def display_explain(explain_json):
    """EXPLAIN FORMAT=JSON text with the literals in its conditions masked
    (attached_condition, index_condition, ...: MySQL prints them with the
    values of the statement that was explained). Costs, row estimates and
    names are kept. Text that isn't JSON is masked as SQL."""
    if not explain_json or show_sql_literals():
        return explain_json
    try:
        plan = json.loads(explain_json)
    except (TypeError, ValueError):
        return display_sql(explain_json)
    return json.dumps(_mask_conditions(plan), indent=2)
