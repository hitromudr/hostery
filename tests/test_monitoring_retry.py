"""A check with `retry_delay` is asked twice before its verdict stands.

MAC's tun6-hitro-bridge dropped once a day: one cycle saw 0, the next one was
green again, and the bridge never needed a hand. A single miss must not paint
the row red — but a real outage must still show up, and the retry must never
hide an error that repeats.
"""

import monitoring as m


def _server(**check):
    return {"host": "x", "user": "y", "services": [], "custom_checks": [dict(name="bridge", expect="== 1", **check)]}


def _fake_ssh(monkeypatch, answers):
    """`answers` is a list of outputs/exceptions returned one per call."""
    monkeypatch.setattr(m, "_get_ssh_client", lambda *a, **k: object())
    monkeypatch.setattr(m, "_close_ssh_client", lambda client: None)
    calls = []

    def exec_(client, cmd, timeout=8):
        if cmd != "bridge":
            return "5\t/"  # built-in disk check, not under test
        calls.append(cmd)
        answer = answers[len(calls) - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(m, "_ssh_exec", exec_)
    return calls


def _sleeps(monkeypatch):
    waited = []
    monkeypatch.setattr(m.time, "sleep", lambda seconds: waited.append(seconds))
    return waited


def test_a_single_miss_is_asked_again_after_the_delay(monkeypatch):
    calls = _fake_ssh(monkeypatch, ["0", "1"])
    waited = _sleeps(monkeypatch)

    results = {r[0]: r for r in m.check_server("S", _server(command="bridge", retry_delay=45, severity="critical"), {"servers": {}})}

    assert len(calls) == 2
    assert waited == [45]
    assert results["bridge"][1] == "ok"


def test_a_repeating_miss_still_fails(monkeypatch):
    calls = _fake_ssh(monkeypatch, ["0", "0"])
    _sleeps(monkeypatch)

    results = {r[0]: r for r in m.check_server("S", _server(command="bridge", retry_delay=45, severity="critical"), {"servers": {}})}

    assert len(calls) == 2
    assert results["bridge"][1] == "fail"


def test_without_retry_delay_the_check_is_asked_once(monkeypatch):
    calls = _fake_ssh(monkeypatch, ["0"])
    waited = _sleeps(monkeypatch)

    results = {r[0]: r for r in m.check_server("S", _server(command="bridge", severity="critical"), {"servers": {}})}

    assert len(calls) == 1
    assert waited == []
    assert results["bridge"][1] == "fail"


def test_a_transient_error_is_retried_too(monkeypatch):
    calls = _fake_ssh(monkeypatch, [OSError("channel closed"), "1"])
    _sleeps(monkeypatch)

    results = {r[0]: r for r in m.check_server("S", _server(command="bridge", retry_delay=45, severity="critical"), {"servers": {}})}

    assert len(calls) == 2
    assert results["bridge"][1] == "ok"


def test_an_error_that_repeats_reaches_the_row(monkeypatch):
    calls = _fake_ssh(monkeypatch, [OSError("channel closed"), OSError("channel closed")])
    _sleeps(monkeypatch)

    results = {r[0]: r for r in m.check_server("S", _server(command="bridge", retry_delay=45, severity="critical"), {"servers": {}})}

    assert len(calls) == 2
    assert results["bridge"][1] == "fail"
    assert "channel closed" in results["bridge"][2]
