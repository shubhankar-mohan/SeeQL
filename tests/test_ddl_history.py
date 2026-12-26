"""ddl_changes.old_ddl must hold the table's last known CREATE TABLE.

Before: the schema collector only had a CREATE TABLE for tables that had
changed (or appeared) in the previous cycle, so almost every ddl_changes row
had old_ddl NULL and the "a dropped index caused the regression" check in
the missing-index correlator never fired.

The monitored MySQL is a fake that answers the slow-loop queries from an
in-memory schema; rows go to a real monitoring SQLite database through the
real writer.
"""

import hashlib
import sqlite3
from datetime import datetime, timedelta

import pytest

import config as config_module
from alerting.correlators.missing_index import _identify_dropped_index
from collectors import slow_loop
from collectors.slow_loop import SchemaSnapshotCollector

T0 = datetime(2026, 12, 1, 0, 0, 0)
SID = "srv"


class FakeMySQL:
    """Answers TABLE_DISCOVERY, the fingerprint and size queries, and SHOW
    CREATE TABLE from ``self.tables``: {(schema, table): [index names]}."""

    def __init__(self, n_tables=3):
        self.tables = {("shop", f"t{i}"): ["idx_email"] for i in range(n_tables)}
        self.show_create_calls = []

    def create_table(self, key):
        lines = ["  `id` int NOT NULL", "  `email` varchar(100)", "  PRIMARY KEY (`id`)"]
        lines += [f"  KEY `{name}` (`email`)" for name in self.tables[key]]
        return f"CREATE TABLE `{key[1]}` (\n" + ",\n".join(lines) + "\n) ENGINE=InnoDB"

    def cursor(self, *args, **kwargs):
        return _FakeCursor(self)


class _FakeCursor:
    def __init__(self, db):
        self.db = db
        self.result = []

    def execute(self, sql, params=None):
        db = self.db
        if sql.startswith("SHOW CREATE TABLE"):
            schema, table = [p.strip("`") for p in sql.split()[-1].split(".")]
            db.show_create_calls.append((schema, table))
            self.result = [(table, db.create_table((schema, table)))]
        elif "information_schema.STATISTICS" in sql:
            self.result = [
                {"table_schema": s, "table_name": t,
                 "index_hash": hashlib.md5(",".join(idx).encode()).hexdigest()}
                for (s, t), idx in db.tables.items()
            ]
        elif "information_schema.COLUMNS" in sql:
            self.result = [{"table_schema": s, "table_name": t, "schema_hash": "cols-v1"}
                           for (s, t) in db.tables]
        elif "DATA_LENGTH" in sql:
            self.result = [{"table_schema": s, "table_name": t, "table_rows": 10,
                            "data_mb": 1.0, "index_mb": 0.5} for (s, t) in db.tables]
        elif "information_schema.TABLES" in sql:
            self.result = [{"table_schema": s, "table_name": t, "update_time": None}
                           for (s, t) in db.tables]
        else:
            self.result = []

    def fetchall(self):
        return self.result

    def fetchone(self):
        return self.result[0] if self.result else None


class _Ctx:
    server_id = SID

    def __init__(self, mysql):
        self.mysql = mysql

    def get_connection(self):
        mysql = self.mysql

        class _CM:
            def __enter__(self):
                return mysql

            def __exit__(self, *exc):
                return False
        return _CM()


@pytest.fixture
def mon(mon_db):
    _, db_path = mon_db
    config_module._config = {
        "monitoring_db": {"path": str(db_path), "wal_mode": False, "busy_timeout_ms": 5000},
        "excluded_schemas": ["mysql", "sys"],
    }
    return db_path


def _cycle(collector, mysql, at):
    data = collector.collect(at, _Ctx(mysql))
    collector.store(data)
    return data


def _ddl_changes(db_path):
    con = sqlite3.connect(str(db_path))
    con.row_factory = sqlite3.Row
    rows = [dict(r) for r in con.execute("SELECT * FROM ddl_changes ORDER BY id")]
    con.close()
    return rows


def test_dropped_index_change_carries_the_previous_create_table(mon):
    mysql = FakeMySQL()
    collector = SchemaSnapshotCollector()
    _cycle(collector, mysql, T0)                       # first sight of every table
    for n in range(1, 4):                              # quiet cycles
        _cycle(collector, mysql, T0 + timedelta(minutes=30 * n))

    mysql.tables[("shop", "t1")] = []                  # DROP INDEX idx_email
    _cycle(collector, mysql, T0 + timedelta(hours=2))

    (change,) = _ddl_changes(mon)
    assert change["table_name"] == "t1"
    assert "KEY `idx_email`" in (change["old_ddl"] or "")
    assert "KEY `idx_email`" not in change["new_ddl"]
    # The correlator's check now has what it needs.
    assert _identify_dropped_index([change]) == "idx_email"


def test_unchanged_tables_are_not_fetched_every_cycle(mon):
    mysql = FakeMySQL(n_tables=5)
    collector = SchemaSnapshotCollector()
    _cycle(collector, mysql, T0)
    assert len(mysql.show_create_calls) == 5           # one-off first capture
    mysql.show_create_calls.clear()

    for n in range(1, 10):
        _cycle(collector, mysql, T0 + timedelta(minutes=30 * n))
    assert mysql.show_create_calls == []


def test_restart_reads_the_last_create_table_from_the_database(mon):
    mysql = FakeMySQL()
    _cycle(SchemaSnapshotCollector(), mysql, T0)
    _cycle(SchemaSnapshotCollector(), mysql, T0 + timedelta(minutes=30))
    mysql.show_create_calls.clear()

    restarted = SchemaSnapshotCollector()              # new process
    _cycle(restarted, mysql, T0 + timedelta(hours=1))
    assert mysql.show_create_calls == []               # nothing re-fetched

    mysql.tables[("shop", "t2")] = []
    _cycle(restarted, mysql, T0 + timedelta(hours=2))
    (change,) = _ddl_changes(mon)
    assert "KEY `idx_email`" in (change["old_ddl"] or "")


def test_history_without_any_create_table_is_backfilled_once(mon):
    """A database written by the old collector: snapshots, no DDL text."""
    mysql = FakeMySQL()
    old = SchemaSnapshotCollector()
    data = old.collect(T0, _Ctx(mysql))
    for row in data["snapshots"]:
        row["create_stmt"] = None
    old.store(data)
    mysql.show_create_calls.clear()

    upgraded = SchemaSnapshotCollector()
    _cycle(upgraded, mysql, T0 + timedelta(minutes=30))
    assert len(mysql.show_create_calls) == 3
    mysql.show_create_calls.clear()
    _cycle(upgraded, mysql, T0 + timedelta(minutes=60))
    assert mysql.show_create_calls == []

    mysql.tables[("shop", "t0")] = []
    _cycle(upgraded, mysql, T0 + timedelta(minutes=90))
    (change,) = _ddl_changes(mon)
    assert "KEY `idx_email`" in (change["old_ddl"] or "")


def test_background_captures_are_capped_per_cycle(mon, monkeypatch):
    monkeypatch.setattr(slow_loop, "_MAX_BACKGROUND_DDL_PER_CYCLE", 2)
    mysql = FakeMySQL(n_tables=5)
    collector = SchemaSnapshotCollector()
    per_cycle = []
    for n in range(4):
        mysql.show_create_calls.clear()
        _cycle(collector, mysql, T0 + timedelta(minutes=30 * n))
        per_cycle.append(len(mysql.show_create_calls))
    assert per_cycle == [2, 2, 1, 0]


def test_stored_create_table_is_refreshed_before_retention_can_prune_it(mon):
    mysql = FakeMySQL(n_tables=2)
    collector = SchemaSnapshotCollector()
    _cycle(collector, mysql, T0)
    mysql.show_create_calls.clear()

    _cycle(collector, mysql, T0 + slow_loop._DDL_REFRESH - timedelta(hours=1))
    assert mysql.show_create_calls == []
    _cycle(collector, mysql, T0 + slow_loop._DDL_REFRESH + timedelta(minutes=1))
    assert len(mysql.show_create_calls) == 2
