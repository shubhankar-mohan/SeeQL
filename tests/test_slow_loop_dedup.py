"""The slow loop writes what changed, not a full copy every 30 minutes.

Before: every cycle stored a row per table in schema_snapshots and the full
unused/redundant index lists, though nearly all of it matched the cycle
before. Now a table's row is written when its hashes change, its size moves
meaningfully, a CREATE TABLE is stored, or its last row is older than
slow_loop.snapshot_heartbeat_hours; the index lists are written when they
differ from the last one written or it is older than the heartbeat.

Readers that took "the rows at the newest snapshot_time" as the full table
list now take each table's newest row in a window, and a dropped table gets
a marker row so it leaves the lists at once.

The monitored MySQL is a fake answering the slow-loop queries; everything
on the monitoring side (writer, SQLite, API, agent and MCP tools,
correlator) is real.
"""

import hashlib
import sqlite3
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

import config as config_module
from collectors.index_analysis import RedundantIndexCollector, UnusedIndexCollector
from collectors.slow_loop import SchemaSnapshotCollector

T0 = datetime(2026, 12, 1, 0, 0, 0)
SID = "srv"
HALF_HOUR = timedelta(minutes=30)


class FakeMySQL:
    """Answers the slow-loop queries from ``self.tables``:
    {(schema, table): {"cols": str, "indexes": [names], "data_mb", "index_mb",
    "rows", "pk": bool}}. ``unused`` / ``redundant`` are the sys view rows."""

    def __init__(self, n_tables=20):
        self.tables = {}
        for i in range(n_tables):
            self.tables[("shop", f"t{i:02d}")] = {
                "cols": "v1", "indexes": ["idx_a"], "data_mb": 100.0 + i,
                "index_mb": 10.0, "rows": 1000 * (i + 1), "pk": True,
            }
        self.unused = [
            {"object_schema": "shop", "table_name": f"t{i:02d}", "index_name": "idx_a"}
            for i in range(0, n_tables, 2)
        ]
        self.redundant = [
            {"table_schema": "shop", "table_name": f"t{i:02d}",
             "redundant_index_name": "idx_a", "redundant_index_columns": "a",
             "dominant_index_name": "idx_ab", "dominant_index_columns": "a,b",
             "subpart_exists": 0,
             "sql_drop_index": f"ALTER TABLE `shop`.`t{i:02d}` DROP INDEX `idx_a`"}
            for i in range(0, n_tables, 5)
        ]
        self.update_time = {}                                  # (schema, table) -> value
        self.show_create_calls = []
        self.executed = []

    def create_table(self, key):
        t = self.tables[key]
        lines = ["  `id` int NOT NULL", f"  `c_{t['cols']}` int"]
        if t["pk"]:
            lines.append("  PRIMARY KEY (`id`)")
        lines += [f"  KEY `{name}` (`c_{t['cols']}`)" for name in t["indexes"]]
        return f"CREATE TABLE `{key[1]}` (\n" + ",\n".join(lines) + "\n) ENGINE=InnoDB"

    def cursor(self, *args, **kwargs):
        return _FakeCursor(self)


def _only(params):
    """The (schema, table) pairs of a table filter's parameters, or None."""
    if not params:
        return None
    return set(zip(params[0::2], params[1::2]))


class _FakeCursor:
    def __init__(self, db):
        self.db = db
        self.result = []

    def execute(self, sql, params=None):
        db = self.db
        db.executed.append((sql, params))
        only = _only(params)
        tables = {k: v for k, v in db.tables.items() if only is None or k in only}
        if sql.startswith("SHOW CREATE TABLE"):
            schema, table = [p.strip("`") for p in sql.split()[-1].split(".")]
            db.show_create_calls.append((schema, table))
            self.result = [(table, db.create_table((schema, table)))]
        elif "sys.schema_unused_indexes" in sql:
            self.result = [dict(r) for r in db.unused
                           if only is None or (r["object_schema"], r["table_name"]) in only]
        elif "sys.schema_redundant_indexes" in sql:
            self.result = [dict(r) for r in db.redundant]
        elif "information_schema.STATISTICS" in sql:
            self.result = [
                {"table_schema": s, "table_name": t,
                 "index_hash": hashlib.md5(",".join(v["indexes"]).encode()).hexdigest()}
                for (s, t), v in tables.items()
            ]
        elif "information_schema.COLUMNS" in sql:
            self.result = [
                {"table_schema": s, "table_name": t,
                 "schema_hash": hashlib.md5((v["cols"] + str(v["pk"])).encode()).hexdigest()}
                for (s, t), v in tables.items()
            ]
        elif "DATA_LENGTH" in sql:
            self.result = [
                {"table_schema": s, "table_name": t, "table_rows": v["rows"],
                 "data_mb": v["data_mb"], "index_mb": v["index_mb"]}
                for (s, t), v in tables.items()
            ]
        elif "information_schema.TABLES" in sql:
            self.result = [{"table_schema": s, "table_name": t,
                            "update_time": db.update_time.get((s, t))}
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


def _config(db_path, **slow_loop):
    cfg = {
        "monitoring_db": {"path": str(db_path), "wal_mode": False, "busy_timeout_ms": 5000},
        "excluded_schemas": ["mysql", "sys"],
        "production_db": {"host": "127.0.0.1", "port": 3307, "user": "u",
                          "password": "p", "database": "shop"},
        "servers": {SID: {"host": "127.0.0.1", "port": 3307, "user": "u",
                          "password": "p", "database": "shop"}},
    }
    if slow_loop:
        cfg["slow_loop"] = slow_loop
    return cfg


@pytest.fixture
def mon(mon_db, monkeypatch):
    _, db_path = mon_db
    config_module._config = _config(db_path)
    # Readers that take no server resolve the default one from the registry;
    # another test's registry would point them at its servers.
    import config.server_registry as server_registry
    monkeypatch.setattr(server_registry, "_registry", None)
    return db_path


def _cycle(collector, mysql, at):
    data = collector.collect(at, _Ctx(mysql))
    collector.store(data)
    return data


def _count(db_path, table, where="1=1", params=()):
    con = sqlite3.connect(str(db_path))
    n = con.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", params).fetchone()[0]
    con.close()
    return n


def _quiet_day(collector, mysql, start=T0, cycles=11):
    """First sight at ``start`` then ``cycles`` quiet cycles (5.5 h by default)."""
    for n in range(cycles + 1):
        _cycle(collector, mysql, start + HALF_HOUR * n)


# ---------------------------------------------------------------------------
# schema_snapshots: write what changed
# ---------------------------------------------------------------------------

def test_quiet_cycles_store_no_new_rows(mon):
    mysql = FakeMySQL(n_tables=20)
    _quiet_day(SchemaSnapshotCollector(), mysql)
    assert _count(mon, "schema_snapshots") == 20


def test_unchanged_tables_are_written_again_after_the_heartbeat(mon):
    mysql = FakeMySQL(n_tables=20)
    collector = SchemaSnapshotCollector()
    _quiet_day(collector, mysql)                              # up to 5.5 h
    _cycle(collector, mysql, T0 + timedelta(hours=6))
    assert _count(mon, "schema_snapshots") == 40
    assert _count(mon, "schema_snapshots", "snapshot_time = ?",
                  ((T0 + timedelta(hours=6)).isoformat(),)) == 20


def test_heartbeat_is_configurable(mon):
    config_module._config = _config(mon, snapshot_heartbeat_hours=1)
    mysql = FakeMySQL(n_tables=5)
    collector = SchemaSnapshotCollector()
    _quiet_day(collector, mysql, cycles=2)                    # 0, 0.5 h, 1 h
    assert _count(mon, "schema_snapshots") == 10


def test_only_a_meaningful_size_change_writes_a_row(mon):
    mysql = FakeMySQL(n_tables=20)
    collector = SchemaSnapshotCollector()
    _cycle(collector, mysql, T0)
    mysql.tables[("shop", "t03")]["data_mb"] += 5.0           # +5 MB on ~113 MB
    mysql.tables[("shop", "t04")]["data_mb"] += 0.4           # under 1 MB / 1%
    _cycle(collector, mysql, T0 + HALF_HOUR)
    assert _count(mon, "schema_snapshots") == 21
    assert _count(mon, "schema_snapshots", "table_name = 't03'") == 2
    assert _count(mon, "schema_snapshots", "table_name = 't04'") == 1


def test_small_size_changes_add_up_against_the_last_written_size(mon):
    mysql = FakeMySQL(n_tables=3)
    collector = SchemaSnapshotCollector()
    _cycle(collector, mysql, T0)
    for n in range(1, 6):
        mysql.tables[("shop", "t01")]["data_mb"] += 0.4       # 2 MB over 5 cycles
        _cycle(collector, mysql, T0 + HALF_HOUR * n)
    assert _count(mon, "schema_snapshots", "table_name = 't01'") == 2


# ---------------------------------------------------------------------------
# The collector's own reads
# ---------------------------------------------------------------------------

def test_restart_after_quiet_cycles_knows_every_table(mon):
    """The newest snapshot_time holds one table; a restarted collector must
    still know all of them (not treat 19 as new and fetch their DDL)."""
    mysql = FakeMySQL(n_tables=20)
    first = SchemaSnapshotCollector()
    _quiet_day(first, mysql, cycles=3)
    mysql.tables[("shop", "t01")]["indexes"] = []             # DROP INDEX
    _cycle(first, mysql, T0 + timedelta(hours=2))
    assert _count(mon, "ddl_changes") == 1
    mysql.show_create_calls.clear()

    restarted = SchemaSnapshotCollector()
    _cycle(restarted, mysql, T0 + timedelta(hours=2, minutes=30))
    assert mysql.show_create_calls == []
    assert _count(mon, "ddl_changes") == 1

    mysql.tables[("shop", "t02")]["indexes"] = []
    _cycle(restarted, mysql, T0 + timedelta(hours=3))
    con = sqlite3.connect(str(mon))
    old_ddl = con.execute(
        "SELECT old_ddl FROM ddl_changes WHERE table_name = 't02'").fetchone()[0]
    con.close()
    assert "KEY `idx_a`" in old_ddl


def test_dropped_and_recreated_table(mon):
    mysql = FakeMySQL(n_tables=5)
    collector = SchemaSnapshotCollector()
    _quiet_day(collector, mysql, cycles=2)
    gone = mysql.tables.pop(("shop", "t03"))
    _cycle(collector, mysql, T0 + timedelta(hours=2))
    assert _count(mon, "schema_snapshots", "table_name = 't03' AND schema_hash = 'dropped'") == 1
    _cycle(collector, mysql, T0 + timedelta(hours=2, minutes=30))
    # One marker, not one per cycle.
    assert _count(mon, "schema_snapshots", "table_name = 't03' AND schema_hash = 'dropped'") == 1

    mysql.tables[("shop", "t03")] = gone
    mysql.show_create_calls.clear()
    _cycle(collector, mysql, T0 + timedelta(hours=3))
    assert mysql.show_create_calls == [("shop", "t03")]       # seen as a new table


# ---------------------------------------------------------------------------
# Readers
# ---------------------------------------------------------------------------

@pytest.fixture
def api(mon):
    from api.app import create_app
    import api.query_helpers as qh
    qh.reset_reader()
    yield TestClient(create_app())
    qh.reset_reader()


def _seed_newest_snapshot_with_one_table(mysql):
    """Quiet cycles, then one change: the newest snapshot_time holds only t01."""
    collector = SchemaSnapshotCollector()
    _quiet_day(collector, mysql, cycles=5)
    mysql.tables[("shop", "t01")]["indexes"] = []
    _cycle(collector, mysql, T0 + timedelta(hours=3))
    return collector


def _table_names(rows, key="table_name"):
    return {r[key] for r in rows}


def test_table_sizes_api_lists_every_table(api):
    mysql = FakeMySQL(n_tables=20)
    _seed_newest_snapshot_with_one_table(mysql)
    rows = api.get("/api/v1/schema/table-sizes", params={"server": SID}).json()
    assert _table_names(rows) == {t for _, t in mysql.tables}
    assert rows[0]["table_name"] == "t19"                     # largest first


def test_schema_list_api_lists_every_table(api):
    mysql = FakeMySQL(n_tables=20)
    _seed_newest_snapshot_with_one_table(mysql)
    body = api.get("/api/v1/schemas", params={"server": SID}).json()
    assert "shop" in body["schemas"]
    assert _table_names(body["tables"], "name") == {t for _, t in mysql.tables}


def test_dashboard_schema_page_lists_every_table(api):
    mysql = FakeMySQL(n_tables=20)
    _seed_newest_snapshot_with_one_table(mysql)
    html = api.get("/dashboard/schema").text
    for _, table in mysql.tables:
        assert f".</span>{table}" in html


def test_todo_page_finds_the_table_without_a_primary_key(api):
    mysql = FakeMySQL(n_tables=20)
    mysql.tables[("shop", "t07")]["pk"] = False
    _seed_newest_snapshot_with_one_table(mysql)
    html = api.get("/dashboard/todo").text
    assert "shop.t07</span>" in html
    assert "shop.t08</span>" not in html
    # The largest-tables insight reads the same list.
    assert "shop.t19" in html


def test_guess_schema_finds_a_table_outside_the_newest_snapshot(api):
    from api.remediation import _guess_schema
    mysql = FakeMySQL(n_tables=20)
    mysql.tables[("billing", "invoices")] = dict(mysql.tables[("shop", "t00")])
    _seed_newest_snapshot_with_one_table(mysql)
    assert _guess_schema("invoices") == "billing"


def test_dropped_table_leaves_every_list(api):
    from agent.tools import _tool_get_table_schema, set_current_server
    from api.remediation import _guess_schema
    mysql = FakeMySQL(n_tables=20)
    collector = _seed_newest_snapshot_with_one_table(mysql)
    mysql.tables.pop(("shop", "t05"))
    _cycle(collector, mysql, T0 + timedelta(hours=3, minutes=30))

    sizes = api.get("/api/v1/schema/table-sizes", params={"server": SID}).json()
    assert "t05" not in _table_names(sizes) and len(sizes) == 19
    tables = api.get("/api/v1/schemas", params={"server": SID}).json()["tables"]
    assert "t05" not in _table_names(tables, "name")
    assert ".</span>t05" not in api.get("/dashboard/schema").text
    assert _guess_schema("t05") == ""

    set_current_server(SID)
    try:
        # No cached DDL for a dropped table: the tool goes live (and fails here).
        result = _tool_get_table_schema({"schema_name": "shop", "table_name": "t05"})
    finally:
        set_current_server(None)
    assert result.get("source") != "snapshot"


def test_agent_table_schema_tool_uses_the_stored_ddl(api):
    from agent.tools import _tool_get_table_schema, set_current_server
    mysql = FakeMySQL(n_tables=20)
    _seed_newest_snapshot_with_one_table(mysql)
    set_current_server(SID)
    try:
        result = _tool_get_table_schema({"schema_name": "shop", "table_name": "t01"})
    finally:
        set_current_server(None)
    assert result["source"] == "snapshot"
    assert "KEY `idx_a`" not in result["create_statement"]   # the DDL after the change



def test_agent_table_schema_tool_uses_the_stored_ddl_after_a_heartbeat(api, mon):
    """A heartbeat row carries no CREATE TABLE: the tool must still find the
    one stored earlier instead of querying MySQL."""
    from agent.tools import _tool_get_table_schema, set_current_server
    mysql = FakeMySQL(n_tables=20)
    collector = SchemaSnapshotCollector()
    _quiet_day(collector, mysql)                              # 0 .. 5.5 h
    _cycle(collector, mysql, T0 + timedelta(hours=6))         # heartbeat
    newest = sqlite3.connect(str(mon)).execute(
        "SELECT create_stmt FROM schema_snapshots WHERE table_name = 't02' "
        "ORDER BY snapshot_time DESC LIMIT 1").fetchone()
    assert newest[0] is None, "the newest row should be a heartbeat without DDL"
    set_current_server(SID)
    try:
        result = _tool_get_table_schema({"schema_name": "shop", "table_name": "t02"})
    finally:
        set_current_server(None)
    assert result.get("source") == "snapshot"
    assert "CREATE TABLE" in result["create_statement"]

# ---------------------------------------------------------------------------
# unused / redundant index lists
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("cls,table", [
    (UnusedIndexCollector, "unused_index_snapshots"),
    (RedundantIndexCollector, "redundant_index_snapshots"),
])
def test_unchanged_index_list_is_written_once_per_heartbeat(mon, cls, table):
    mysql = FakeMySQL(n_tables=20)
    size = len(mysql.unused if cls is UnusedIndexCollector else mysql.redundant)
    collector = cls()
    _quiet_day(collector, mysql)                              # 0 .. 5.5 h
    assert _count(mon, table) == size
    _cycle(collector, mysql, T0 + timedelta(hours=6))
    assert _count(mon, table) == 2 * size


@pytest.mark.parametrize("cls,table", [
    (UnusedIndexCollector, "unused_index_snapshots"),
    (RedundantIndexCollector, "redundant_index_snapshots"),
])
def test_restart_does_not_rewrite_an_unchanged_index_list(mon, cls, table):
    mysql = FakeMySQL(n_tables=20)
    _cycle(cls(), mysql, T0)
    before = _count(mon, table)
    _cycle(cls(), mysql, T0 + timedelta(hours=1))             # new process
    assert _count(mon, table) == before


def test_changed_index_list_is_written_in_full_and_readers_see_it(mon):
    from alerting.correlators.missing_index import _fetch_unused_indexes
    from mcp_server.tools.schema import _list_unused_indexes_impl
    mysql = FakeMySQL(n_tables=20)
    collector = UnusedIndexCollector()
    _quiet_day(collector, mysql, cycles=3)
    mysql.unused = [r for r in mysql.unused if r["table_name"] != "t04"]
    _cycle(collector, mysql, T0 + timedelta(hours=2))
    assert _count(mon, "unused_index_snapshots") == 10 + 9

    listed = _list_unused_indexes_impl(SID, 50)
    assert _table_names(listed) == {r["table_name"] for r in mysql.unused}
    con = sqlite3.connect(str(mon))
    con.row_factory = sqlite3.Row
    assert _fetch_unused_indexes(con, SID, "shop", "t04") == []
    assert [r["index_name"] for r in _fetch_unused_indexes(con, SID, "shop", "t06")] == ["idx_a"]
    con.close()


def test_redundant_list_reader_sees_the_full_list_after_quiet_cycles(mon):
    from mcp_server.tools.schema import _list_redundant_indexes_impl
    mysql = FakeMySQL(n_tables=20)
    _quiet_day(RedundantIndexCollector(), mysql, cycles=3)
    listed = _list_redundant_indexes_impl(SID, 50)
    assert _table_names(listed) == {r["table_name"] for r in mysql.redundant}


def _pad_without_ddl(db_path, start, days):
    """Rows every 30 minutes for `days` days from `start`, without a CREATE
    TABLE, like the history an older build wrote for every table."""
    con = sqlite3.connect(str(db_path))
    con.execute("""
        WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < ?)
        INSERT INTO schema_snapshots (snapshot_time, server_id, table_schema, table_name,
                                      schema_hash, index_hash, create_stmt,
                                      table_rows, data_mb, index_mb)
        SELECT strftime('%Y-%m-%dT%H:%M:%f', ?, '+' || (i * 30) || ' minutes'),
               s.server_id, s.table_schema, s.table_name, s.schema_hash, s.index_hash, NULL,
               s.table_rows, s.data_mb, s.index_mb
        FROM n, (SELECT * FROM schema_snapshots WHERE create_stmt IS NOT NULL
                 GROUP BY table_schema, table_name) s
    """, (days * 48, start.isoformat()))
    con.commit()
    con.close()


def _no_pk_steps(db_path):
    from storage.schema_tables import LAST_CREATE_STMT_SQL, current_tables_sql
    steps = [0]
    con = sqlite3.connect(str(db_path))

    def tick():
        steps[0] += 1
        return 0
    con.set_progress_handler(tick, 100)
    con.execute(f"""
        SELECT DISTINCT table_schema, table_name FROM ({current_tables_sql()}) c
        WHERE {LAST_CREATE_STMT_SQL} NOT LIKE '%PRIMARY KEY%' LIMIT 10
    """, (SID, SID)).fetchall()
    con.close()
    return steps[0]


def test_no_pk_list_does_not_walk_old_history_for_a_missing_copy(mon):
    """A table whose last stored CREATE TABLE is older than the refresh
    period used to make the no-PK list walk every row of its history (an
    install upgraded from a build that seldom stored one walked 90 days of
    rows per table). The collector refreshes the copy weekly, so the lookup
    reads at most a little more than that."""
    mysql = FakeMySQL(n_tables=20)
    _quiet_day(SchemaSnapshotCollector(), mysql, cycles=1)   # copies stored at T0
    _pad_without_ddl(mon, T0 + timedelta(hours=1), days=10)
    short = _no_pk_steps(mon)
    _pad_without_ddl(mon, T0 + timedelta(days=10, hours=1), days=50)
    long = _no_pk_steps(mon)
    assert long < short * 1.5, (short, long)
