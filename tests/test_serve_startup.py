"""`seeql serve` (main.cmd_api) must run the same startup tasks as `seeql run`.

cmd_api used to copy run_scheduler()'s startup sequence but leave out
sweep_stale_investigations(), so on an install that runs `seeql serve` an
investigation orphaned by a restart stayed in phase3 for good.
"""

from unittest.mock import MagicMock

import main
from tests.test_phase3 import _seed_investigation, mon_db_ctx  # noqa: F401 (fixture)


def test_serve_with_scheduler_aborts_stale_investigations(mon_db_ctx, monkeypatch):  # noqa: F811
    _, stale = _seed_investigation(started_ago_minutes=30, status="phase3")
    # A Phase 3 row's sampler job died with the old process, whatever its age.
    _, orphan = _seed_investigation(started_ago_minutes=1, status="phase3",
                                    alert_type="deadlock_detected")
    _, fresh = _seed_investigation(started_ago_minutes=1, status="phase1",
                                   alert_type="high_cpu")

    for name in ("_run_fast", "_run_medium", "_run_slow", "_flush_sqlite"):
        monkeypatch.setattr(f"scheduler.runner.{name}", lambda: None)
    monkeypatch.setattr("scheduler.runner.create_scheduler", lambda: MagicMock())
    monkeypatch.setattr("api.app.create_app", lambda: MagicMock())
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: None)
    monkeypatch.setattr(main, "_run_startup_migrations", lambda: None)

    main.cmd_api(with_scheduler=True)

    conn, _ = mon_db_ctx
    status = dict(conn.execute("SELECT id, status FROM investigations").fetchall())
    assert status[stale] == "aborted"
    assert status[orphan] == "aborted"
    assert status[fresh] == "phase1"
