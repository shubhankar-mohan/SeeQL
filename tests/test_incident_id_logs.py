"""Incident log lines name a bounded number of ids.

The first cycle after an upgrade can resolve thousands of incident windows
the old build left open; the log line listed every id (tens of KB in one
line).
"""

import logging

import scheduler.runner as runner


def _run(monkeypatch, caplog, new_ids, resolved_ids):
    monkeypatch.setattr("alerting.anomaly.detect_anomalies", lambda **k: [])
    monkeypatch.setattr("alerting.anomaly_store.persist", lambda results: None)
    monkeypatch.setattr("alerting.incidents.update_windows", lambda sid: list(new_ids))
    monkeypatch.setattr("alerting.incidents.resolve_returned_to_baseline",
                        lambda sid: list(resolved_ids))
    monkeypatch.setattr(runner, "_trigger_incident_analyses", lambda sid, ids: None)
    with caplog.at_level(logging.INFO, logger=runner.logger.name):
        runner._run_anomaly_pipeline("srv")
    return [r.getMessage() for r in caplog.records if r.name == runner.logger.name]


def test_thousands_of_ids_are_summarised(monkeypatch, caplog):
    lines = _run(monkeypatch, caplog, range(1, 3001), range(5001, 8250))
    detected = next(m for m in lines if m.startswith("Detected 3000 new incident(s)"))
    resolved = next(m for m in lines if m.startswith("Resolved 3249 incident(s)"))
    for line, first, last in ((detected, 1, 3000), (resolved, 5001, 8249)):
        assert len(line) < 300, line
        listed = line.split(": ", 1)[1]
        assert listed.startswith(f"[{first}, ") and "more]" in listed
        assert str(last) not in listed


def test_a_few_ids_are_listed_in_full(monkeypatch, caplog):
    lines = _run(monkeypatch, caplog, [7, 8], [3])
    assert "Detected 2 new incident(s) on srv: [7, 8]" in lines
    assert "Resolved 1 incident(s) on srv: [3]" in lines
