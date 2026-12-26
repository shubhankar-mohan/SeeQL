"""Above slow_loop.max_tables_per_cycle, every table still gets checked.

Before: the schema collector fingerprinted the same top-N tables by
UPDATE_TIME every cycle. UPDATE_TIME is cached for a day and NULL for
tables not written since a restart, so the rest were never checked and DDL
on them was never detected (settings.yaml said they "get picked up on a
later cycle"; they did not).

Now the tables are taken round-robin, `cap` per cycle, from a position kept
in the monitoring DB, so each table is checked within ceil(N / cap) cycles,
across restarts too. The unused-index query is limited to the same kind of
slice and merged into the full list; the redundant-index query, which can't
be limited, runs once per rotation.
"""

import sqlite3
from datetime import datetime, timedelta

import config as config_module
import pytest

from collectors.index_analysis import RedundantIndexCollector, UnusedIndexCollector
from collectors.slow_loop import SchemaSnapshotCollector
from tests.test_slow_loop_dedup import SID, FakeMySQL, _config, _count, _cycle, _only

T0 = datetime(2026, 12, 1, 0, 0, 0)
HALF_HOUR = timedelta(minutes=30)


@pytest.fixture
def mon(mon_db):
    _, db_path = mon_db
    config_module._config = _config(db_path, max_tables_per_cycle=3)
    return db_path


def _fingerprinted(mysql):
    """Tables each COLUMNS fingerprint query was limited to, per query."""
    return [_only(params) for sql, params in mysql.executed
            if "information_schema.COLUMNS" in sql]


def test_every_table_is_checked_within_ceil_n_over_cap_cycles(mon):
    mysql = FakeMySQL(n_tables=10)
    # A few recently written tables: the old order always picked these.
    for i in (7, 8, 9):
        mysql.update_time[("shop", f"t{i:02d}")] = datetime(2026, 11, 30)
    collector = SchemaSnapshotCollector()
    for n in range(4):                                        # ceil(10 / 3)
        _cycle(collector, mysql, T0 + HALF_HOUR * n)
    slices = _fingerprinted(mysql)
    assert all(len(s) <= 3 for s in slices)
    assert set().union(*slices) == set(mysql.tables)


def test_ddl_on_a_table_the_old_order_never_reached_is_detected(mon):
    mysql = FakeMySQL(n_tables=10)
    for i in (7, 8, 9):
        mysql.update_time[("shop", f"t{i:02d}")] = datetime(2026, 11, 30)
    collector = SchemaSnapshotCollector()
    for n in range(4):
        _cycle(collector, mysql, T0 + HALF_HOUR * n)          # one full rotation
    mysql.tables[("shop", "t01")]["indexes"] = []             # DROP INDEX on a cold table
    for n in range(4, 8):
        _cycle(collector, mysql, T0 + HALF_HOUR * n)
    con = sqlite3.connect(str(mon))
    rows = con.execute("SELECT table_name, old_ddl FROM ddl_changes").fetchall()
    con.close()
    assert [r[0] for r in rows] == ["t01"]
    assert "KEY `idx_a`" in rows[0][1]


def test_rotation_position_survives_a_restart(mon):
    mysql = FakeMySQL(n_tables=10)
    _cycle(SchemaSnapshotCollector(), mysql, T0)              # t00..t02
    _cycle(SchemaSnapshotCollector(), mysql, T0 + HALF_HOUR)  # new process: t03..t05
    first, second = _fingerprinted(mysql)
    assert first == {("shop", f"t{i:02d}") for i in range(3)}
    assert second == {("shop", f"t{i:02d}") for i in range(3, 6)}


def test_under_the_cap_queries_are_not_limited(mon):
    config_module._config = _config(mon, max_tables_per_cycle=2000)
    mysql = FakeMySQL(n_tables=10)
    _cycle(SchemaSnapshotCollector(), mysql, T0)
    assert _fingerprinted(mysql) == [None]


def test_unused_index_list_is_checked_in_slices_and_stored_whole(mon):
    from mcp_server.tools.schema import _list_unused_indexes_impl
    mysql = FakeMySQL(n_tables=10)                            # idx_a unused on t00,t02,..,t08
    collector = UnusedIndexCollector()
    for n in range(4):
        _cycle(collector, mysql, T0 + HALF_HOUR * n)
    queried = [_only(p) for sql, p in mysql.executed if "sys.schema_unused_indexes" in sql]
    assert all(q is not None and len(q) <= 3 for q in queried)
    assert set().union(*queried) == set(mysql.tables)
    listed = {r["table_name"] for r in _list_unused_indexes_impl(SID, 50)}
    assert listed == {"t00", "t02", "t04", "t06", "t08"}

    # idx_a on t04 gets used: it leaves the list on t04's next turn.
    mysql.unused = [r for r in mysql.unused if r["table_name"] != "t04"]
    for n in range(4, 8):
        _cycle(collector, mysql, T0 + HALF_HOUR * n)
    listed = {r["table_name"] for r in _list_unused_indexes_impl(SID, 50)}
    assert listed == {"t00", "t02", "t06", "t08"}


def test_redundant_index_query_runs_once_per_rotation(mon):
    mysql = FakeMySQL(n_tables=10)
    collector = RedundantIndexCollector()
    for n in range(8):
        _cycle(collector, mysql, T0 + HALF_HOUR * n)
    runs = [sql for sql, _ in mysql.executed if "sys.schema_redundant_indexes" in sql]
    assert len(runs) == 2                                     # 8 cycles / ceil(10 / 3)
    assert _count(mon, "redundant_index_snapshots") == len(mysql.redundant)


def test_first_rotation_does_not_report_existing_tables_as_new(mon, caplog):
    import logging
    mysql = FakeMySQL(n_tables=10)
    collector = SchemaSnapshotCollector()
    with caplog.at_level(logging.INFO, logger="collectors.slow_loop"):
        for n in range(4):
            _cycle(collector, mysql, T0 + HALF_HOUR * n)
        assert not [r for r in caplog.records if "New table detected" in r.message]

        mysql.tables[("shop", "t10")] = dict(mysql.tables[("shop", "t00")])
        for n in range(4, 8):
            _cycle(collector, mysql, T0 + HALF_HOUR * n)
    new = [r.message for r in caplog.records if "New table detected" in r.message]
    assert new == ["New table detected: `shop`.`t10`"]
