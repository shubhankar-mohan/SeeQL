"""
Round-robin over a server's tables for the slow loop's large-schema cap.

Above ``slow_loop.max_tables_per_cycle`` a collector checks ``cap`` tables
per cycle, taken in (schema, table) order after the last table it checked,
wrapping around, so every table is checked within ceil(N / cap) cycles. The
position is kept in the monitoring DB, so a restart continues where the last
process stopped instead of starting over at the first table.
"""

from __future__ import annotations

import json
import logging
from bisect import bisect_right

from storage.state import get_state, set_state

logger = logging.getLogger(__name__)

DEFAULT_MAX_TABLES_PER_CYCLE = 2000

TableKey = tuple[str, str]


class TableRotation:
    def __init__(self, name: str):
        self.name = name
        self._last: dict[str, TableKey | None] = {}

    def _state_key(self, sid: str) -> str:
        return f"slow_loop.rotation.{self.name}.{sid}"

    def _position(self, sid: str) -> TableKey | None:
        if sid not in self._last:
            raw = get_state(self._state_key(sid))
            try:
                schema, table = json.loads(raw) if raw else (None, None)
                self._last[sid] = (schema, table) if schema is not None else None
            except (TypeError, ValueError):
                self._last[sid] = None
        return self._last[sid]

    def select(self, sid: str, tables, cap: int) -> tuple[list[TableKey] | None, TableKey | None]:
        """The tables to check this cycle, or None for all of them (N <= cap),
        and the position to save once the cycle's rows are stored."""
        keys = sorted(set(tables))
        cap = max(1, int(cap))
        if len(keys) <= cap:
            return None, None
        last = self._position(sid)
        start = bisect_right(keys, last) if last is not None else 0
        if start >= len(keys):
            start = 0
        chosen = keys[start:start + cap]
        if len(chosen) < cap:
            chosen += keys[:cap - len(chosen)]
        return chosen, chosen[-1]

    def advance(self, sid: str, position: TableKey | None) -> None:
        """Save the position after a stored cycle (a failed one is retried)."""
        if position is None:
            return
        self._last[sid] = position
        try:
            set_state(self._state_key(sid), json.dumps(list(position)))
        except Exception as e:
            logger.warning(f"Could not save the {self.name} table rotation for '{sid}': {e}")


def rotation_cycles(n_tables: int, cap: int) -> int:
    """Cycles one full rotation takes: ceil(N / cap), at least 1."""
    cap = max(1, int(cap))
    return max(1, -(-n_tables // cap))


def max_tables_per_cycle(slow_cfg: dict) -> int:
    try:
        return max(1, int(slow_cfg.get("max_tables_per_cycle", DEFAULT_MAX_TABLES_PER_CYCLE)))
    except (TypeError, ValueError):
        return DEFAULT_MAX_TABLES_PER_CYCLE


def table_filter_clause(selected_keys, columns=("TABLE_SCHEMA", "TABLE_NAME")) -> tuple[str, list]:
    """A parameterized ``AND (schema_col, table_col) IN (...)`` clause for
    an explicit table subset, plus its flat params; ("", []) for none."""
    if not selected_keys:
        return "", []
    placeholders = ", ".join(["(%s, %s)"] * len(selected_keys))
    params = [value for pair in selected_keys for value in pair]
    return f"AND ({columns[0]}, {columns[1]}) IN ({placeholders})", params
