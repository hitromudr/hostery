"""The status payload recomputes only when its data changes.

The 24h aggregates fold every check row of every server in Python (~2.8 s
CPU on ai); while a check cycle's paramiko threads compete for the GIL the
same call stretched to 17+ s (qa measurements 2026-12-21), tripping probe
timeouts. The `servers` block is cached per data generation / DB / config;
`last_check` and `next_check` stay live on every request.
"""

from flask import Flask
import threading
import time

import monitoring as m


def _setup(tmp_path, monkeypatch, servers=None):
    monkeypatch.setattr(m, "DB_PATH", tmp_path / "mon.db")
    cfg = {
        "check_interval": 300,
        "servers": servers or {
            "NODE": {"host": "h1", "user": "u", "alerts": False, "services": ["ssh"]},
        },
    }
    monkeypatch.setattr(m, "load_config", lambda: cfg)
    m.init_db()
    m.invalidate_status_cache()
    return cfg


def _status():
    with Flask(__name__).test_request_context("/"):
        return m.monitoring_status().get_json()


def test_second_request_reuses_the_computed_block(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    calls = []
    real = m._compute_status_servers

    def counting(config):
        calls.append(config)
        return real(config)

    monkeypatch.setattr(m, "_compute_status_servers", counting)
    _status()
    _status()
    _status()
    assert len(calls) == 1, "same data, same config — block must not be recomputed"


def test_check_cycle_invalidates_the_cache(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    assert _status()["servers"]["NODE"]["services"]["ssh"]["status"] == "unknown"

    monkeypatch.setattr(
        m, "check_server", lambda name, cfg, conf: [("ssh", "ok", None, 5)]
    )
    m.run_check_cycle()

    assert _status()["servers"]["NODE"]["services"]["ssh"]["status"] == "ok"


def test_config_change_invalidates_the_cache(tmp_path, monkeypatch):
    cfg = _setup(tmp_path, monkeypatch)
    assert _status()["servers"]["NODE"]["alerts"] is False

    cfg["servers"]["NODE"]["alerts"] = True

    assert _status()["servers"]["NODE"]["alerts"] is True


def test_clock_fields_are_live_while_servers_are_cached(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(m, "_last_check_time", "2026-12-21T18:00:00+00:00")
    monkeypatch.setattr(m, "_next_check_time", "2026-12-21T18:05:00+00:00")
    payload = _status()
    assert payload["last_check"] == "2026-12-21T18:00:00+00:00"
    assert payload["next_check"] == "2026-12-21T18:05:00+00:00"

    def boom(config):
        raise AssertionError("servers block recomputed although data did not change")

    monkeypatch.setattr(m, "_compute_status_servers", boom)
    monkeypatch.setattr(m, "_last_check_time", "2026-12-21T18:05:30+00:00")
    payload = _status()
    assert payload["last_check"] == "2026-12-21T18:05:30+00:00"
    assert payload["next_check"] == "2026-12-21T18:05:00+00:00"


def test_other_database_is_not_served_from_cache(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(
        m, "check_server", lambda name, cfg, conf: [("ssh", "ok", None, 5)]
    )
    m.run_check_cycle()
    assert _status()["servers"]["NODE"]["services"]["ssh"]["status"] == "ok"

    monkeypatch.setattr(m, "DB_PATH", tmp_path / "other.db")
    m.init_db()

    assert _status()["servers"]["NODE"]["services"]["ssh"]["status"] == "unknown"


def test_purge_drops_the_cached_block(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(
        m, "check_server", lambda name, cfg, conf: [("ssh", "ok", None, 5)]
    )
    m.run_check_cycle()
    assert _status()["servers"]["NODE"]["services"]["ssh"]["status"] == "ok"

    with Flask(__name__).test_request_context("/"):
        m.monitoring_purge()

    assert _status()["servers"]["NODE"]["services"]["ssh"]["status"] == "unknown"


def test_check_cycle_warms_the_cache_off_the_request_path(tmp_path, monkeypatch):
    """After a cycle the next status request must not compute the 24h block.

    31.12.2026 the first request after a cycle paid the full fold on the
    request path under host load (53-111 s) and hit the 25 s probe timeout.
    The cycle now refreshes the cache in the scheduler thread.
    """
    _setup(tmp_path, monkeypatch)
    calls = []
    real = m._compute_status_servers

    def counting(config):
        calls.append(config)
        return real(config)

    monkeypatch.setattr(m, "_compute_status_servers", counting)
    monkeypatch.setattr(
        m, "check_server", lambda name, cfg, conf: [("ssh", "ok", None, 5)]
    )
    m.run_check_cycle()
    assert len(calls) == 1, "the cycle itself must refresh the cached block"

    assert _status()["servers"]["NODE"]["services"]["ssh"]["status"] == "ok"
    assert len(calls) == 1, "status request recomputed the block the cycle warmed"


def test_refresh_keeps_serving_previous_block_until_published(tmp_path, monkeypatch):
    """While a refresh computes, requests get the previous block at once."""
    _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(
        m, "check_server", lambda name, cfg, conf: [("ssh", "ok", None, 5)]
    )
    m.run_check_cycle()
    assert _status()["servers"]["NODE"]["services"]["ssh"]["status"] == "ok"

    started = threading.Event()
    release = threading.Event()
    real = m._compute_status_servers
    calls = []

    def slow(config):
        calls.append(config)
        started.set()
        release.wait(5)
        return real(config)

    monkeypatch.setattr(m, "_compute_status_servers", slow)
    t = threading.Thread(target=m.refresh_status_cache, args=(m.load_config(),))
    t.start()
    assert started.wait(5), "refresh never started computing"

    t0 = time.monotonic()
    payload = _status()
    elapsed = time.monotonic() - t0
    assert payload["servers"]["NODE"]["services"]["ssh"]["status"] == "ok"
    assert elapsed < 1.0, f"request waited {elapsed:.2f} s for the refresh"
    assert len(calls) == 1, "request recomputed instead of serving the previous block"

    release.set()
    t.join(5)
    assert not t.is_alive()

