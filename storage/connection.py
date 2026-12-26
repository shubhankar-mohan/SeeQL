"""
Database connection manager for MySQL DBA Agent.

Two separate backends:
    - Production MySQL (Cloud SQL): per-server connection pools via mysql-connector.
    - Monitoring SQLite: local file database for storing collected metrics.

Multi-server support:
    - ConnectionManager maintains a dict of pools keyed by server_id.
    - get_prod_connection(server_id) returns a connection for a specific server.
    - get_prod_connection() with no argument uses the default/legacy server.

SQLite design notes:
    - WAL mode enables concurrent readers + one writer without blocking.
    - We use a single shared connection for writes (SQLite is single-writer anyway).
    - busy_timeout prevents "database is locked" errors during brief contention.
    - Connection is created once and reused — no pool needed for SQLite.
"""

import os
import sqlite3
import logging
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Generator

import mysql.connector
from mysql.connector import errors as mysql_errors, pooling
from mysql.connector.constants import ClientFlag, DEFAULT_CONFIGURATION as _CONNECTOR_OPTIONS

from config import get_config, get_mon_db_config

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Production MySQL — Multi-Server Connection Pools
# ---------------------------------------------------------------------------

# Limits for every monitoring session; override per server or under
# `production_db:`. 0 turns a limit off. The server's own default
# lock_wait_timeout is a year, so without this one EXPLAIN queued behind a
# pending ALTER held its pool slot, and stalled the medium loop, for as long
# as the ALTER waited.
_SESSION_LIMIT_DEFAULTS = {
    "lock_wait_timeout": 5,         # s, metadata-lock wait
    "max_execution_time_ms": 10000,  # ms, SELECT run time
    "read_timeout": 30,             # s, socket read (connector option)
    "write_timeout": 30,            # s, socket write (connector option)
}


def _limit(db_config: dict, key: str) -> int:
    """A session limit from the server's config, then `production_db:`,
    then the built-in default. An invalid value falls back to the default."""
    if key in db_config:
        value = db_config[key]
    else:
        value = (get_config().get("production_db") or {}).get(
            key, _SESSION_LIMIT_DEFAULTS[key]
        )
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        logger.warning(
            f"Invalid MySQL session limit {key}={value!r}; "
            f"using {_SESSION_LIMIT_DEFAULTS[key]}"
        )
        return _SESSION_LIMIT_DEFAULTS[key]


def _session_limits_sql(db_config: dict) -> str | None:
    """The SET statement run on every checkout, or None if both are off."""
    parts = []
    lock_wait = _limit(db_config, "lock_wait_timeout")
    if lock_wait:
        parts.append(f"lock_wait_timeout = {lock_wait}")
    max_exec = _limit(db_config, "max_execution_time_ms")
    if max_exec:
        parts.append(f"max_execution_time = {max_exec}")
    return "SET SESSION " + ", ".join(parts) if parts else None


class ConnectionManager:
    """Manages MySQL connection pools for multiple monitored servers."""

    def __init__(self):
        self._pools: dict[str, pooling.MySQLConnectionPool] = {}
        self._session_sql: dict[str, str | None] = {}
        self._limits_warned: set[str] = set()
        self._lock = threading.Lock()

    def _create_pool(self, server_id: str, db_config: dict) -> pooling.MySQLConnectionPool:
        """Create a connection pool for a specific server."""
        pool_size = db_config.get("pool_size", 5)
        connect_timeout = db_config.get("connect_timeout", 10)

        mysql_params = {
            "host": db_config["host"],
            "port": db_config.get("port", 3306),
            "user": db_config["user"],
            "password": db_config["password"],
            "database": db_config.get("database"),
            "connect_timeout": connect_timeout,
            # One statement per execute(). The connector asks for
            # CLIENT_MULTI_STATEMENTS by default, which would let SQL text
            # such as "SELECT 1; SET GLOBAL ..." run its second statement.
            "client_flags": [-ClientFlag.MULTI_STATEMENTS],
        }
        # Socket timeouts so a hung server cannot block a collector thread
        # forever (connector 9.x; older versions don't know the options).
        for option in ("read_timeout", "write_timeout"):
            if option in _CONNECTOR_OPTIONS:
                mysql_params[option] = _limit(db_config, option) or None

        pool = pooling.MySQLConnectionPool(
            pool_name=f"seeql_{server_id}",
            pool_size=pool_size,
            pool_reset_session=True,
            **mysql_params,
        )
        logger.info(
            f"Created MySQL connection pool for '{server_id}' "
            f"({db_config['host']}:{db_config.get('port', 3306)}) "
            f"with {pool_size} connections."
        )
        return pool

    def get_pool(self, server_id: str) -> pooling.MySQLConnectionPool:
        """Get or lazily create the pool for a server."""
        if server_id not in self._pools:
            with self._lock:
                if server_id not in self._pools:
                    from config.server_registry import get_server_registry
                    server = get_server_registry().get_server(server_id)
                    if not server:
                        raise ValueError(f"Unknown server_id: {server_id}")
                    self._session_sql[server_id] = _session_limits_sql(server.db_config)
                    self._pools[server_id] = self._create_pool(server_id, server.db_config)
        return self._pools[server_id]

    def session_sql(self, server_id: str) -> str | None:
        """SET statement for the server's session limits (defaults if the
        server's pool was not created through get_pool())."""
        if server_id not in self._session_sql:
            self._session_sql[server_id] = _session_limits_sql({})
        return self._session_sql[server_id]

    def checkout(self, server_id: str):
        """Take a connection from the server's pool with session limits set.

        The pool resets the session when a connection is returned, which
        wipes session variables, so the limits are set on every checkout.
        A connection error while setting them is raised (after the slot is
        returned); a server that rejects the SET is logged and used as is.
        """
        conn = self.get_pool(server_id).get_connection()
        sql = self.session_sql(server_id)
        if not sql:
            return conn
        try:
            cursor = conn.cursor()
            try:
                cursor.execute(sql)
            finally:
                cursor.close()
        except mysql.connector.Error as e:
            if isinstance(e, (mysql_errors.OperationalError, mysql_errors.InterfaceError)):
                _return_to_pool(conn, server_id)
                raise
            if server_id not in self._limits_warned:
                self._limits_warned.add(server_id)
                logger.warning(f"Could not set session limits on '{server_id}' ({sql}): {e}")
        except BaseException:
            _return_to_pool(conn, server_id)
            raise
        return conn

    def health_check(self, server_id: str) -> bool:
        """Check if a specific server is reachable."""
        try:
            conn = self.checkout(server_id)
            try:
                cursor = conn.cursor()
                cursor.execute("SELECT 1")
                cursor.fetchone()
                return True
            finally:
                _return_to_pool(conn, server_id)
        except Exception as e:
            logger.error(f"Health check failed for '{server_id}': {e}")
            return False

    def close_all(self) -> None:
        """Close all connection pools."""
        self._pools.clear()
        self._session_sql.clear()
        self._limits_warned.clear()


def _return_to_pool(conn, server_id: str) -> None:
    """Give a checked-out connection back to its pool, even a dead one.

    PooledMySQLConnection.close() is the only way the pool gets its slot
    back. Skipping it for a connection that died mid-query (KILL, server
    restart, network drop) leaked one slot per death until every checkout
    failed with "pool exhausted" while MySQL was up. close() re-queues the
    connection even when its session reset fails on the dead socket, and
    the pool reconnects it on the next checkout, so the reset error is only
    logged here; it must not hide the error that killed the query.
    """
    try:
        conn.close()
    except Exception as e:
        logger.debug(f"Returned a dead connection to the pool ({server_id}): {e}")


# Module-level singleton
_connection_manager = ConnectionManager()


def get_connection_manager() -> ConnectionManager:
    return _connection_manager


@contextmanager
def get_prod_connection(server_id: str | None = None) -> Generator:
    """
    Get a read-only connection to a production MySQL database.

    Args:
        server_id: Which server to connect to. None = default/legacy server.

    Usage:
        with get_prod_connection("prod-main") as conn:
            cursor = conn.cursor(dictionary=True)
            cursor.execute("SHOW PROCESSLIST")
            rows = cursor.fetchall()
    """
    if server_id is None:
        from config.server_registry import get_server_registry
        server_id = get_server_registry().get_default_server_id()

    conn = None
    try:
        conn = _connection_manager.checkout(server_id)
        yield conn
    except mysql.connector.Error as e:
        logger.error(f"Production DB connection error ({server_id}): {e}")
        raise
    finally:
        if conn is not None:
            _return_to_pool(conn, server_id)


# ---------------------------------------------------------------------------
# Monitoring SQLite — Single Connection with WAL
# ---------------------------------------------------------------------------

_mon_conn: sqlite3.Connection | None = None
_mon_lock = threading.Lock()

# WAL rewinding. SQLite rewinds the WAL to its start only when no reader is
# still using it. Readers that overlap back to back (dashboard, API, MCP,
# agent) always are, so the automatic PASSIVE checkpoints copy pages back
# but never rewind it, and the WAL grows for as long as the reads go on
# (fastest during a retention purge). Once the file passes
# monitoring_db.wal_max_mb, the writer runs a RESTART checkpoint after its
# commit, and the next write starts the WAL over; journal_size_limit (half
# of wal_max_mb) then cuts the file back.
#
# A RESTART copies pages back up to the oldest snapshot a reader holds, then
# waits for every reader to leave the WAL. If a reader held an old snapshot
# during the copy, the copy is partial, so new readers keep using the WAL
# and the wait can't end however long it is. A fresh attempt copies
# everything (that reader has moved on) and then only waits for the queries
# already running. So: short attempts, repeated for up to
# _WAL_RESTART_BUDGET_SEC (collectors wait that long at most). If readers
# outlast that, the next try is when the WAL has grown by wal_max_mb again.
DEFAULT_WAL_MAX_MB = 64
_WAL_RESTART_WAIT_MS = 50           # per attempt
_WAL_RESTART_BUDGET_SEC = 2.0       # all attempts together
_wal_path: str | None = None
_wal_max_bytes = 0
_wal_retry_at = 0                   # WAL size for the next try after a failed one


def _get_mon_connection_raw() -> sqlite3.Connection:
    """
    Get or create the shared SQLite connection for the monitoring database.

    Configures:
        - WAL journal mode (concurrent reads + single writer)
        - busy_timeout to wait instead of failing on lock
        - Foreign keys ON
        - Row factory for dict-like access
    """
    global _mon_conn
    if _mon_conn is not None:
        return _mon_conn

    config = get_mon_db_config()
    db_path = Path(config["path"])

    # Create parent directory if needed (skip for in-memory databases)
    if str(db_path) != ":memory:":
        db_path.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(
        str(db_path),
        # check_same_thread=False because APScheduler runs collectors
        # in different threads, but we serialize writes via _mon_lock.
        check_same_thread=False,
        timeout=config.get("busy_timeout_ms", 5000) / 1000,
    )

    # --- SQLite pragmas for performance ---
    global _wal_path, _wal_max_bytes, _wal_retry_at
    _wal_path = None
    if config.get("wal_mode", True):
        conn.execute("PRAGMA journal_mode=WAL")
        try:
            _wal_max_bytes = int(float(config.get("wal_max_mb", DEFAULT_WAL_MAX_MB)) * 2**20)
        except (TypeError, ValueError):
            _wal_max_bytes = DEFAULT_WAL_MAX_MB * 2**20
        if _wal_max_bytes > 0 and str(db_path) != ":memory:":
            _wal_path = f"{db_path}-wal"
            _wal_retry_at = 0
            conn.execute(f"PRAGMA journal_size_limit = {_wal_max_bytes // 2}")
    conn.execute("PRAGMA busy_timeout = %d" % config.get("busy_timeout_ms", 5000))
    conn.execute("PRAGMA synchronous = NORMAL")   # Safe with WAL, faster than FULL
    conn.execute("PRAGMA cache_size = -64000")     # 64 MB page cache
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA temp_store = MEMORY")

    # Row factory: allows column access by name
    conn.row_factory = sqlite3.Row

    _mon_conn = conn
    logger.info(f"Opened SQLite monitoring database: {db_path}")
    return _mon_conn


@contextmanager
def get_mon_connection() -> Generator:
    """
    Get a write connection to the monitoring SQLite database.

    Uses a threading lock to serialize writes (SQLite is single-writer).
    Auto-commits on success, rolls back on exception.

    Usage:
        with get_mon_connection() as conn:
            conn.execute("INSERT INTO ...", values)
            # auto-committed on exit
    """
    with _mon_lock:
        conn = _get_mon_connection_raw()
        try:
            yield conn
            conn.commit()
        except Exception as e:
            conn.rollback()
            logger.error(f"Monitoring DB error: {e}")
            raise
        _rewind_wal_if_large(conn)


def _rewind_wal_if_large(conn: sqlite3.Connection) -> None:
    """RESTART checkpoint once the WAL file passes wal_max_mb (see the
    comment at _WAL_RESTART_WAIT_MS). Called with _mon_lock held, after a
    commit."""
    global _wal_retry_at
    if _wal_path is None:
        return
    try:
        size = os.path.getsize(_wal_path)
        if size <= max(_wal_max_bytes, _wal_retry_at):
            return
        busy_ms = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        conn.execute(f"PRAGMA busy_timeout = {min(busy_ms, _WAL_RESTART_WAIT_MS)}")
        deadline = time.monotonic() + _WAL_RESTART_BUDGET_SEC
        try:
            while True:
                busy, frames, copied = conn.execute("PRAGMA wal_checkpoint(RESTART)").fetchone()
                if not busy:
                    _wal_retry_at = 0
                    return
                if time.monotonic() >= deadline:
                    break
        finally:
            conn.execute(f"PRAGMA busy_timeout = {busy_ms}")
    except Exception as e:
        logger.debug(f"WAL checkpoint skipped: {e}")
        return
    _wal_retry_at = size + _wal_max_bytes
    logger.info(
        f"WAL is {size / 2**20:.0f} MB and readers kept using it for "
        f"{_WAL_RESTART_BUDGET_SEC:g}s ({copied}/{frames} pages copied back); "
        f"trying again at {_wal_retry_at / 2**20:.0f} MB"
    )


@contextmanager
def get_mon_reader() -> Generator:
    """
    Get a read-only connection to the monitoring SQLite database.

    In WAL mode, readers don't block writers and vice versa.
    Creates a separate connection for reads to avoid contention
    with the writer connection.
    """
    config = get_mon_db_config()
    db_path = Path(config["path"])

    conn = sqlite3.connect(
        str(db_path),
        check_same_thread=False,
        timeout=config.get("busy_timeout_ms", 5000) / 1000,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")

    try:
        yield conn
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Health checks
# ---------------------------------------------------------------------------

def reset_connections():
    """Reset all connection state. Used by tests."""
    global _mon_conn, _wal_path
    if _mon_conn is not None:
        try:
            _mon_conn.close()
        except Exception:
            pass
        _mon_conn = None
    _wal_path = None
    _connection_manager.close_all()


def check_prod_connection(server_id: str | None = None) -> bool:
    """Verify we can connect to a production database."""
    if server_id is None:
        from config.server_registry import get_server_registry
        server_id = get_server_registry().get_default_server_id()
    return _connection_manager.health_check(server_id)


def check_mon_connection() -> bool:
    """Verify we can open the monitoring SQLite database."""
    try:
        with get_mon_connection() as conn:
            conn.execute("SELECT 1")
            return True
    except Exception as e:
        logger.error(f"Monitoring DB health check failed: {e}")
        return False
