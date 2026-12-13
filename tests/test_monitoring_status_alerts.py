"""The status payload must carry the server's `alerts` switch.

Outside consumers (the devops session-alerts checker) skip a server whose
`alerts` is false: a workstation that goes down by the owner's will must not
page anyone. They can only do that if the flag reaches them; the config file
of another app is not their source of truth.
"""
from flask import Flask

import monitoring as m


def _status(monkeypatch, tmp_path, servers):
    monkeypatch.setattr(m, "DB_PATH", tmp_path / "mon.db")
    monkeypatch.setattr(m, "load_config", lambda: {
        "check_interval": 300,
        "servers": servers,
    })
    m.init_db()
    with Flask(__name__).app_context():
        return m.monitoring_status().get_json()["servers"]


def test_alerts_flag_reaches_the_payload(monkeypatch, tmp_path):
    servers = _status(monkeypatch, tmp_path, {
        "WORKSTATION": {"host": "h1", "user": "u", "alerts": False},
        "NODE": {"host": "h2", "user": "u"},
    })

    assert servers["WORKSTATION"]["alerts"] is False
    # Absent in the config means on, same rule as Telegram calls.
    assert servers["NODE"]["alerts"] is True
