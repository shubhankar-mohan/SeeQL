"""The dashboard's SQLite reader must not be shared across request threads.

FastAPI runs sync routes on a thread pool. One module-level connection opened
with check_same_thread=False was shared by every request: under 8 concurrent
clients /dashboard/todo returned 500 with `sqlite3.InterfaceError: bad
parameter or other API misuse`, and a 25 ms partial queued 800 ms behind a
heavy query. Each thread now gets its own read-only connection.
"""

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

import config as config_module


@pytest.fixture
def reader_db(mon_db, monkeypatch):
    conn, db_path = mon_db
    conn.executemany(
        "INSERT INTO query_digest_snapshots (snapshot_time, server_id, digest, digest_text, "
        "exec_count, total_time_sec) VALUES (strftime('%Y-%m-%dT%H:%M:%f','now'), 'default', ?, ?, 1, 1.0)",
        [(f"d{i}", f"SELECT {i}") for i in range(200)],
    )
    conn.commit()
    monkeypatch.setattr(config_module, "_config",
                        {"monitoring_db": {"path": str(db_path), "wal_mode": False,
                                           "busy_timeout_ms": 5000}})
    import api.query_helpers as qh
    qh.reset_reader()
    yield db_path
    qh.reset_reader()


def _in_thread(fn):
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(fn).result()


def test_each_thread_gets_its_own_reader(reader_db):
    from api.query_helpers import _get_reader
    here = _get_reader()
    assert _get_reader() is here, "a thread reuses its own connection"
    there = _in_thread(_get_reader)
    assert there is not here


def test_a_reader_cannot_be_used_from_another_thread(reader_db):
    from api.query_helpers import _get_reader
    other = _in_thread(_get_reader)
    with pytest.raises(sqlite3.ProgrammingError):
        other.execute("SELECT 1")


def test_reader_keeps_its_pragmas(reader_db):
    from api.query_helpers import _get_reader
    conn = _get_reader()
    assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
    assert conn.execute("PRAGMA cache_size").fetchone()[0] == -16000


def test_reader_follows_a_new_db_path(reader_db, tmp_path, monkeypatch):
    from api.query_helpers import _get_reader, query_single
    first = _get_reader()
    other = tmp_path / "other.db"
    c = sqlite3.connect(other)
    c.execute("CREATE TABLE marker (v INTEGER)")
    c.execute("INSERT INTO marker VALUES (7)")
    c.commit()
    c.close()
    monkeypatch.setattr(config_module, "_config", {"monitoring_db": {"path": str(other)}})
    assert _get_reader() is not first
    assert query_single("SELECT v FROM marker")["v"] == 7


def test_concurrent_readers_do_not_error(reader_db):
    from api.query_helpers import query_rows, query_single
    errors = []
    start = threading.Barrier(8)

    def worker():
        try:
            start.wait()
            for _ in range(150):
                rows = query_rows("SELECT digest, exec_count FROM query_digest_snapshots ORDER BY digest")
                assert len(rows) == 200
                one = query_single("SELECT COUNT(*) AS n FROM query_digest_snapshots WHERE exec_count = ?", (1,))
                assert one["n"] == 200
        except Exception as e:  # noqa: BLE001 - any error is the failure
            errors.append(repr(e))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors[:3]
