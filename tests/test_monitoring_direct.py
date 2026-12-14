"""Direct reachability next to liveness (owner's word 2026-11-13).

A node reached through a jump looked green while its own address was cut off
from the monitor's network — "alive" and "reachable directly" were one bit.
Now `direct_check` adds a `direct` row: the monitor itself opens host:ssh_port
and waits for the SSH banner, no jump, no proxy. `fallback_jump` makes the
liveness check try the node directly first and only then through that jump,
so a node reachable only around the block is `ssh` ok + `direct` warning.
"""
import socket
import threading

import pytest

import monitoring as m


def _banner_server(payload):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)

    def serve():
        conn, _ = srv.accept()
        if payload:
            conn.sendall(payload)
        try:
            conn.settimeout(0.5)
            conn.recv(64)
        except OSError:
            pass
        conn.close()
        srv.close()

    threading.Thread(target=serve, daemon=True).start()
    return srv.getsockname()[1]


def test_probe_direct_reads_the_ssh_banner():
    port = _banner_server(b"SSH-2.0-OpenSSH_10.0\r\n")
    m.probe_direct({"host": "127.0.0.1", "ssh_port": port}, timeout=2)


def test_probe_direct_sends_client_banner_and_fails_on_banner_exchange_blackhole():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    received = []

    def blackhole_after_client_banner():
        conn, _ = srv.accept()
        conn.sendall(b"SSH-2.0-OpenSSH_9.2p1\r\n")
        received.append(conn.recv(64))
        # Simulate MGTS DPI filter: keep socket open without sending KEXINIT or FIN
        import time
        time.sleep(0.5)
        conn.close()
        srv.close()

    threading.Thread(target=blackhole_after_client_banner, daemon=True).start()
    with pytest.raises((TimeoutError, socket.timeout, OSError)):
        m.probe_direct({"host": "127.0.0.1", "ssh_port": port}, timeout=0.2)
    assert received and received[0].startswith(b"SSH-2.0-")


def test_probe_direct_rejects_a_port_that_is_not_ssh():
    port = _banner_server(b"HTTP/1.1 400 Bad Request\r\n")
    with pytest.raises(OSError, match="no SSH banner"):
        m.probe_direct({"host": "127.0.0.1", "ssh_port": port}, timeout=2)


def test_probe_direct_refused():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    with pytest.raises(OSError):
        m.probe_direct({"host": "127.0.0.1", "ssh_port": port}, timeout=2)


class _Client:
    def exec_command(self, *a, **k):
        raise AssertionError("no service checks in these configs")

    def close(self):
        pass


def _run(monkeypatch, cfg, direct_ok):
    seen = []

    def probe(server_cfg, timeout):
        if not direct_ok:
            raise TimeoutError("timed out")

    def connect(name, server_cfg, config):
        seen.append(server_cfg.get("jump"))
        return _Client()

    monkeypatch.setattr(m, "probe_direct", probe)
    monkeypatch.setattr(m, "_get_ssh_client", connect)
    monkeypatch.setattr(m.time, "sleep", lambda *_: None)
    results = m.check_server("EMMET", cfg, {"ssh_timeout": 1, "servers": {"GESS": {}}})
    return {r[0]: r[1] for r in results}, seen


# disk_check off: these cases are about routing, and _Client has no shell.
NODE = {"host": "192.0.2.1", "user": "dms", "direct_check": True, "fallback_jump": "GESS",
        "disk_check": False}


def test_direct_ok_connects_without_the_jump(monkeypatch):
    status, seen = _run(monkeypatch, dict(NODE), direct_ok=True)
    assert status == {"direct": "ok", "ssh": "ok"}
    assert seen == [None]


def test_only_around_the_block_is_alive_with_a_direct_warning(monkeypatch):
    status, seen = _run(monkeypatch, dict(NODE), direct_ok=False)
    assert status == {"direct": "warning", "ssh": "ok"}
    assert seen == ["GESS"]


def test_direct_check_alone_keeps_the_route_as_configured(monkeypatch):
    cfg = {"host": "192.0.2.1", "user": "dms", "direct_check": True, "jump": "POLKA",
           "disk_check": False}
    status, seen = _run(monkeypatch, cfg, direct_ok=False)
    assert status == {"direct": "warning", "ssh": "ok"}
    assert seen == ["POLKA"]


def test_no_direct_row_unless_asked(monkeypatch):
    status, seen = _run(monkeypatch, {"host": "192.0.2.1", "user": "dms", "disk_check": False},
                        direct_ok=False)
    assert status == {"ssh": "ok"}
    assert seen == [None]


def test_dead_node_keeps_the_direct_row(monkeypatch):
    def probe(server_cfg, timeout):
        raise TimeoutError("timed out")

    def connect(name, server_cfg, config):
        raise TimeoutError("timed out")

    monkeypatch.setattr(m, "probe_direct", probe)
    monkeypatch.setattr(m, "_get_ssh_client", connect)
    monkeypatch.setattr(m.time, "sleep", lambda *_: None)
    results = m.check_server("EMMET", dict(NODE), {"ssh_timeout": 1, "servers": {}})
    status = {r[0]: r[1] for r in results}
    assert status["ssh"] == "fail" and status["direct"] == "warning"


def test_switched_off_node_reports_direct_off(monkeypatch):
    cfg = dict(NODE, switched_off_ok=True)

    def probe(server_cfg, timeout):
        raise TimeoutError("timed out")

    def connect(name, server_cfg, config):
        raise TimeoutError("timed out")

    monkeypatch.setattr(m, "probe_direct", probe)
    monkeypatch.setattr(m, "_get_ssh_client", connect)
    monkeypatch.setattr(m.time, "sleep", lambda *_: None)
    results = m.check_server("LAPTOP", cfg, {"ssh_timeout": 1, "servers": {}})
    status = {r[0]: r[1] for r in results}
    assert status == {"ssh": "off", "direct": "off"}


def test_config_rejects_bad_direct_keys():
    import config_api
    base = {"servers": {"A": {"host": "h", "user": "u", "direct_check": "yes", "fallback_jump": "NOPE"},
                        "B": {"host": "h", "user": "u", "fallback_jump": "B"}}}
    assert config_api.validate_config(base) == [
        "A: direct_check must be true or false",
        "A: fallback_jump 'NOPE' is not another server",
        "B: fallback_jump 'B' is not another server",
    ]
    ok = {"servers": {"A": {"host": "h", "user": "u", "direct_check": True, "fallback_jump": "B"},
                      "B": {"host": "h", "user": "u"}}}
    assert config_api.validate_config(ok) == []


def _status_after_cycle(tmp_path, monkeypatch, server_cfg, results):
    from flask import Flask
    monkeypatch.setattr(m, "DB_PATH", tmp_path / "mon.db")
    monkeypatch.setattr(m, "load_config", lambda: {
        "check_interval": 300, "servers": {"S": dict(server_cfg, alerts=False)}})
    monkeypatch.setattr(m, "check_server", lambda name, cfg, conf: results)
    m.init_db()
    m.run_check_cycle()
    with Flask(__name__).test_request_context("/"):
        return m.monitoring_status().get_json()["servers"]["S"]


def test_status_api_reports_the_direct_row(tmp_path, monkeypatch):
    # 2026-11-13: rows were stored but the API listed only ssh + services +
    # custom checks, so `direct` never reached the dashboard.
    srv = _status_after_cycle(tmp_path, monkeypatch, NODE,
                              [("direct", "warning", "not reachable directly: timed out", 5000),
                               ("ssh", "ok", None, 12)])
    assert srv["services"]["direct"]["status"] == "warning"
    assert srv["services"]["direct"]["error"] == "not reachable directly: timed out"
    assert srv["services"]["ssh"]["status"] == "ok"


def test_status_api_has_no_direct_row_unless_asked(tmp_path, monkeypatch):
    srv = _status_after_cycle(tmp_path, monkeypatch, {"host": "x", "user": "y", "disk_check": False},
                              [("ssh", "ok", None, 12)])
    assert set(srv["services"]) == {"ssh"}


def test_get_ssh_client_follows_jump_host_fallback_chain_without_cycles(monkeypatch):
    m.clear_jump_neg_cache()
    connected_hosts = []

    class _FakeTransport:
        def open_channel(self, kind, dest, local, timeout=None):
            return ("chan", dest)

        def set_keepalive(self, interval):
            pass

    class _FakeSSHClient:
        def set_missing_host_key_policy(self, policy):
            pass

        def connect(self, hostname=None, username=None, key_filename=None, timeout=None, port=22, sock=None):
            connected_hosts.append((hostname, sock))
            if hostname == "193.148.59.31":
                raise TimeoutError("STOCK timed out")

        def get_transport(self):
            return _FakeTransport()

        def close(self):
            pass

    monkeypatch.setattr(m.paramiko, "SSHClient", _FakeSSHClient)
    config = {
        "ssh_timeout": 1,
        "servers": {
            "POLKA": {"host": "213.5.128.224", "user": "hitromudr", "jump": "STOCK"},
            "STOCK": {"host": "193.148.59.31", "user": "dms", "fallback_jump": "GESS"},
            "GESS": {"host": "5.231.56.198", "user": "dms", "fallback_jump": "STOCK"},
        },
    }
    client = m._get_ssh_client("POLKA", config["servers"]["POLKA"], config)
    assert client is not None
    assert connected_hosts == [
        ("193.148.59.31", None),
        ("5.231.56.198", None),
        ("213.5.128.224", ("chan", ("213.5.128.224", 22))),
    ]


def test_get_ssh_client_falls_back_when_first_jump_open_channel_times_out(monkeypatch):
    m.clear_jump_neg_cache()
    connected_hosts = []
    closed_hosts = []

    class _FakeTransport:
        def __init__(self, host):
            self.host = host

        def open_channel(self, kind, dest, local, timeout=None):
            if self.host == "5.231.56.198":
                raise m.paramiko.SSHException("Timeout opening channel.")
            return ("chan", dest)

        def set_keepalive(self, interval):
            pass

    class _FakeSSHClient:
        def __init__(self):
            self.host = None

        def set_missing_host_key_policy(self, policy):
            pass

        def connect(self, hostname=None, username=None, key_filename=None, timeout=None, port=22, sock=None):
            self.host = hostname
            connected_hosts.append((hostname, sock))

        def get_transport(self):
            return _FakeTransport(self.host)

        def close(self):
            closed_hosts.append(self.host)

    monkeypatch.setattr(m.paramiko, "SSHClient", _FakeSSHClient)
    config = {
        "ssh_timeout": 1,
        "servers": {
            "FINKA": {"host": "5.181.21.235", "user": "dms", "jump": "GESS"},
            "GESS": {"host": "5.231.56.198", "user": "dms", "fallback_jump": "TALLIN"},
            "TALLIN": {"host": "141.98.166.243", "user": "dms", "fallback_jump": "AEZA"},
        },
    }
    client = m._get_ssh_client("FINKA", config["servers"]["FINKA"], config)
    assert client is not None
    assert connected_hosts == [
        ("5.231.56.198", None),
        ("141.98.166.243", None),
        ("5.181.21.235", ("chan", ("5.181.21.235", 22))),
    ]
    assert "5.231.56.198" in closed_hosts


def test_get_ssh_client_negative_caches_failed_jump_hosts_and_continues_via_default_jumps(monkeypatch):
    """Инцидент 21.11.2026 06:17 UTC: TALLIN не ответил, AEZA сбросила сессию с
    SSHException('No existing session') при fallback_jump=null в config.json, и
    все 8 узлов упали на AEZA, не попробовав JERSEY / TBILISI / EMMET и тратя
    по 10 с таймаута на мёртвых прыжках в каждом воркере."""
    m.clear_jump_neg_cache()
    connected_hosts = []
    now = [1000.0]
    monkeypatch.setattr(m.time, "monotonic", lambda: now[0])

    class _FakeTransport:
        def open_channel(self, kind, dest, local, timeout=None):
            return ("chan", dest)

        def set_keepalive(self, interval):
            pass

    class _FakeSSHClient:
        def set_missing_host_key_policy(self, policy):
            pass

        def connect(self, hostname=None, username=None, key_filename=None, timeout=None, port=22, sock=None):
            connected_hosts.append((hostname, sock))
            if hostname == "141.98.166.243":
                raise TimeoutError("TALLIN timed out")
            if hostname == "89.22.236.42":
                raise m.paramiko.SSHException("No existing session")

        def get_transport(self):
            return _FakeTransport()

        def close(self):
            pass

    monkeypatch.setattr(m.paramiko, "SSHClient", _FakeSSHClient)
    assert "JERSEY" not in m.DEFAULT_FALLBACK_JUMPS
    config = {
        "ssh_timeout": 1,
        "jump_neg_ttl": 180,
        "servers": {
            "POLKA": {"host": "213.5.128.224", "user": "hitromudr", "jump": "TALLIN"},
            "STOCK": {"host": "193.148.59.31", "user": "dms", "jump": "TALLIN"},
            "TALLIN": {"host": "141.98.166.243", "user": "dms", "fallback_jump": "AEZA"},
            "AEZA": {"host": "89.22.236.42", "user": "dms", "fallback_jump": None},
            "JERSEY": {"host": "85.209.134.77", "user": "dms", "fallback_jump": None},
            "TBILISI": {"host": "185.163.203.76", "user": "dms", "fallback_jump": None},
        },
    }
    # First server: tries TALLIN (fails), tries AEZA (fails with No existing session),
    # automatically continues to TBILISI from DEFAULT_FALLBACK_JUMPS even though AEZA.fallback_jump is None.
    client1 = m._get_ssh_client("POLKA", config["servers"]["POLKA"], config)
    assert client1 is not None
    assert connected_hosts == [
        ("141.98.166.243", None),
        ("89.22.236.42", None),
        ("185.163.203.76", None),
        ("213.5.128.224", ("chan", ("213.5.128.224", 22))),
    ]

    # Second server within 180s TTL: skips TALLIN and AEZA immediately via negative cache
    # and connects directly through TBILISI.
    connected_hosts.clear()
    now[0] = 1050.0
    client2 = m._get_ssh_client("STOCK", config["servers"]["STOCK"], config)
    assert client2 is not None
    assert connected_hosts == [
        ("185.163.203.76", None),
        ("193.148.59.31", ("chan", ("193.148.59.31", 22))),
    ]


def test_fallback_jump_list_tries_the_next_candidate_when_the_first_cannot_reach_the_target(monkeypatch):
    """fallback_jump принимает список кандидатов: маршрут динамический — первый, кто
    открыл канал, и обслуживает проверку. Если первый прыжок канал не открыл,
    проверка обязана сразу пойти через следующего, а не падать."""
    m.clear_jump_neg_cache()
    jump_connects = []
    target_via = []

    class _FakeTransport:
        def __init__(self, host):
            self.host = host

        def open_channel(self, kind, dest, local, timeout=None):
            return ("chan", dest, self.host)

        def set_keepalive(self, interval):
            pass

    class _FakeSSHClient:
        def __init__(self):
            self.host = None

        def set_missing_host_key_policy(self, policy):
            pass

        def connect(self, hostname=None, username=None, key_filename=None, timeout=None, port=22, sock=None):
            if sock is None:
                self.host = hostname
                jump_connects.append(hostname)
                return
            if sock[2] == "10.9.0.1":
                raise m.paramiko.SSHException("channel refused by first jump")
            target_via.append(sock[2])

        def get_transport(self):
            return _FakeTransport(self.host)

        def close(self):
            pass

    monkeypatch.setattr(m.paramiko, "SSHClient", _FakeSSHClient)
    config = {
        "ssh_timeout": 1,
        "servers": {
            "TARGET": {"host": "10.0.0.5", "user": "dms",
                       "fallback_jump": ["JUMP-A", "JUMP-B"]},
            "JUMP-A": {"host": "10.9.0.1", "user": "dms"},
            "JUMP-B": {"host": "10.9.0.2", "user": "dms"},
        },
    }
    # check_server passes fallback_jump as the jump to walk (monitoring.py:862-863).
    route_cfg = dict(config["servers"]["TARGET"], jump=config["servers"]["TARGET"]["fallback_jump"])
    client = m._get_ssh_client("TARGET", route_cfg, config)
    assert client is not None
    assert jump_connects == ["10.9.0.1", "10.9.0.2"]
    assert target_via == ["10.9.0.2"]


def test_default_fallback_jumps_is_the_pool_of_proven_jump_hosts():
    """Список по умолчанию — последний эшелон маршрута, поэтому в нём только узлы,
    проверенные с ai как прыжки. Списанные (TALLIN с 03.12.2026, POLKA и STOCK
    с 14.12.2026) и непригодные (AEZA: TCP открывается, баннер SSH не приходит)
    в пуле отсутствуют — именно это отличает текущий пул от прежнего."""
    assert set(m.DEFAULT_FALLBACK_JUMPS) == {
        "GESS", "MAC", "EMMET", "FINKA", "TBILISI", "ROY", "COV", "VILN",
    }
    assert "AEZA" not in m.DEFAULT_FALLBACK_JUMPS


def test_check_server_falls_back_to_jump_when_direct_probe_ok_but_ssh_connect_fails(monkeypatch):
    """Если probe_direct прошёл (баннер получен), а следом прямое Paramiko-соединение
    было сброшено с 'No existing session', check_server обязан перейти на fallback_jump."""
    seen_jumps = []

    def connect(name, server_cfg, config):
        seen_jumps.append(server_cfg.get("jump"))
        if server_cfg.get("jump") is None:
            raise m.paramiko.SSHException("No existing session")
        return _Client()

    monkeypatch.setattr(m, "probe_direct", lambda server_cfg, timeout: None)
    monkeypatch.setattr(m, "_get_ssh_client", connect)
    monkeypatch.setattr(m.time, "sleep", lambda *_: None)
    results = m.check_server("AEZA", dict(NODE, fallback_jump="TBILISI"), {"ssh_timeout": 1, "servers": {"TBILISI": {}}})
    status = {r[0]: r[1] for r in results}
    assert status == {"direct": "warning", "ssh": "ok"}
    assert seen_jumps == [None, "TBILISI"]


def test_get_ssh_client_marks_direct_socket_with_direct_probe_tos(monkeypatch):
    """Инцидент 21.11.2026 14:53 UTC: при режиме pin-mac на MAC, когда probe_direct
    с IP_TOS=0x04 проходил, прямое соединение _get_ssh_client без IP_TOS=0x04
    перехватывалось правилом hitro-ssh-detour-redirect (! --tos 0x04 -> :2231)
    и попадало на sshd-bastion MAC вместо реального HITRO."""
    port = _banner_server(b"SSH-2.0-OpenSSH_10.0\r\n")
    captured_sock = []

    class _FakeTransport:
        def set_keepalive(self, interval):
            pass

    class _FakeSSHClient:
        def set_missing_host_key_policy(self, policy):
            pass

        def connect(self, **kwargs):
            captured_sock.append(kwargs.get("sock"))

        def get_transport(self):
            return _FakeTransport()

        def close(self):
            pass

    monkeypatch.setattr(m.paramiko, "SSHClient", _FakeSSHClient)
    cfg = {"host": "127.0.0.1", "ssh_port": port, "user": "root", "direct_check": True, "fallback_jump": "TALLIN"}
    m._get_ssh_client("HITRO", cfg, {"ssh_timeout": 2})
    assert len(captured_sock) == 1 and captured_sock[0] is not None
    try:
        tos = captured_sock[0].getsockopt(socket.IPPROTO_IP, socket.IP_TOS)
        assert (tos & m.DIRECT_PROBE_TOS) == m.DIRECT_PROBE_TOS
    finally:
        captured_sock[0].close()


def test_get_ssh_client_falls_back_when_target_handshake_over_jump_channel_drops_banner(monkeypatch):
    """Инцидент 23.11.2026 17:30 UTC: TALLIN открыл direct-tcpip к HITRO:22,
    но SSH-баннер через TALLIN->HITRO оборвался по EOF ('No existing session').
    _get_ssh_client обязан закрыть канал и jump-клиент TALLIN, записать
    негативный кэш chan_key и перейти к следующему jump-хосту (AEZA)."""
    m.clear_jump_neg_cache()
    connected_hosts = []
    closed_hosts = []
    closed_chans = []
    now = [2000.0]
    monkeypatch.setattr(m.time, "monotonic", lambda: now[0])

    class _FakeChan:
        def __init__(self, jump_host, dest):
            self.jump_host = jump_host
            self.dest = dest

        def close(self):
            closed_chans.append((self.jump_host, self.dest))

    class _FakeTransport:
        def __init__(self, host):
            self.host = host

        def open_channel(self, kind, dest, local, timeout=None):
            return _FakeChan(self.host, dest)

        def set_keepalive(self, interval):
            pass

    class _FakeSSHClient:
        def __init__(self):
            self.host = None

        def set_missing_host_key_policy(self, policy):
            pass

        def connect(self, hostname=None, username=None, key_filename=None, timeout=None, port=22, sock=None):
            self.host = hostname
            jump_host = getattr(sock, "jump_host", None)
            connected_hosts.append((hostname, jump_host))
            if hostname == "185.250.47.112" and jump_host == "141.98.166.243":
                raise m.paramiko.SSHException("No existing session")

        def get_transport(self):
            return _FakeTransport(self.host)

        def close(self):
            closed_hosts.append(self.host)

    monkeypatch.setattr(m.paramiko, "SSHClient", _FakeSSHClient)
    config = {
        "ssh_timeout": 1,
        "jump_neg_ttl": 180,
        "servers": {
            "HITRO": {"host": "185.250.47.112", "user": "root", "jump": "TALLIN"},
            "TALLIN": {"host": "141.98.166.243", "user": "dms", "fallback_jump": "AEZA"},
            "AEZA": {"host": "89.22.236.42", "user": "dms", "fallback_jump": None},
        },
    }
    client = m._get_ssh_client("HITRO", config["servers"]["HITRO"], config)
    assert client is not None
    assert connected_hosts == [
        ("141.98.166.243", None),
        ("185.250.47.112", "141.98.166.243"),
        ("89.22.236.42", None),
        ("185.250.47.112", "89.22.236.42"),
    ]
    assert ("141.98.166.243", ("185.250.47.112", 22)) in closed_chans
    assert "141.98.166.243" in closed_hosts

    # Next call within TTL skips TALLIN->HITRO channel via negative cache and goes via AEZA.
    connected_hosts.clear()
    now[0] = 2020.0
    client2 = m._get_ssh_client("HITRO", config["servers"]["HITRO"], config)
    assert client2 is not None
    assert connected_hosts == [
        ("89.22.236.42", None),
        ("185.250.47.112", "89.22.236.42"),
    ]


def test_check_server_hitro_rejects_mac_bastion_mirror_and_reconnects_via_mac_tun6(monkeypatch):
    """Инцидент 27.11.2026 18:54:01 UTC: probe_direct('HITRO') с IP_TOS=0x04 прошёл,
    но в следующую секунду на провале аплинка соединение _get_ssh_client('HITRO')
    попало через hitro-ssh-detour на sshd-bastion узла MAC (v1091872.macloud.host),
    где нет сервисов HITRO (cas_clients, remail, ssh-tun-roy), вызвав 15 ложных
    алертов HITRO:*. Монитор обязан распознать зеркало бастиона (/etc/ssh/hitro_host_keys),
    закрыть его и переподключиться к настоящему HITRO через MAC по tun6 (192.168.6.37:22)."""
    m.clear_jump_neg_cache()
    opened_channels = []
    service_cmds_on = []

    class _FakeStdout:
        def __init__(self, text):
            self._data = text.encode()

        def read(self):
            return self._data

    class _FakeChan:
        def __init__(self, jump_host, dest):
            self.jump_host = jump_host
            self.dest = dest

        def close(self):
            pass

    class _FakeTransport:
        def __init__(self, host):
            self.host = host

        def open_channel(self, kind, dest, local, timeout=None):
            opened_channels.append((self.host, dest))
            return _FakeChan(self.host, dest)

        def set_keepalive(self, interval):
            pass

    class _FakeSSHClient:
        def __init__(self):
            self.host = None
            self.sock = None

        def set_missing_host_key_policy(self, policy):
            pass

        def connect(self, hostname=None, username=None, key_filename=None, timeout=None, port=22, sock=None):
            self.host = hostname
            self.sock = sock

        def exec_command(self, cmd, timeout=8):
            is_via_mac_tun6 = isinstance(self.sock, _FakeChan) and self.sock.dest == ("192.168.6.37", 22)
            if "hitro_host_keys" in cmd:
                if not is_via_mac_tun6:
                    # Direct connection landed on MAC sshd-bastion mirror!
                    return None, _FakeStdout("MIRROR:v1091872.macloud.host\n"), None
                return None, _FakeStdout("REAL:hitromudr.ru\n"), None
            target_id = "REAL_HITRO" if is_via_mac_tun6 else "MAC_MIRROR"
            service_cmds_on.append((target_id, cmd))
            return None, _FakeStdout("active\n"), None

        def get_transport(self):
            return _FakeTransport(self.host)

        def close(self):
            pass

    class _DummySock:
        def close(self):
            pass

    monkeypatch.setattr(m, "probe_direct", lambda server_cfg, timeout: None)
    monkeypatch.setattr(m, "_open_direct_socket", lambda host, port, timeout: _DummySock())
    monkeypatch.setattr(m.paramiko, "SSHClient", _FakeSSHClient)
    monkeypatch.setattr(m.time, "sleep", lambda *_: None)

    config = {
        "ssh_timeout": 1,
        "ssh_retries": 0,
        "servers": {
            "HITRO": {
                "host": "185.250.47.112",
                "user": "root",
                "direct_check": True,
                "fallback_jump": "TALLIN",
                "services": ["remail", "ssh-tun-roy"],
            },
            "MAC": {"host": "77.232.37.210", "user": "dms"},
            "TALLIN": {"host": "141.98.166.243", "user": "dms"},
        },
    }
    results = m.check_server("HITRO", config["servers"]["HITRO"], config)
    by_name = {r[0]: r for r in results}
    assert by_name["ssh"][1] == "ok"
    assert by_name["direct"][1] == "warning"
    assert "bastion mirror v1091872.macloud.host" in by_name["direct"][2]
    assert by_name["remail"][1] == "ok"
    assert by_name["ssh-tun-roy"][1] == "ok"
    # Channel from MAC must target HITRO's tun6 IP 192.168.6.37:22, not 185.250.47.112:22
    assert opened_channels == [("77.232.37.210", ("192.168.6.37", 22))]
    # No service checks may ever execute on MAC_MIRROR
    assert all(target == "REAL_HITRO" for target, _ in service_cmds_on)
    assert any("remail" in cmd for _, cmd in service_cmds_on)
    assert any("ssh-tun-roy" in cmd for _, cmd in service_cmds_on)


def test_check_server_hitro_reports_ssh_fail_without_polling_mirror_when_real_hitro_down(monkeypatch):
    """Если отвечает только зеркало бастиона MAC, а настоящий HITRO недоступен
    ни по tun6, ни через TALLIN, check_server обязан вернуть ssh=fail и
    services=unknown, никогда не запуская проверки сервисов HITRO на MAC."""
    m.clear_jump_neg_cache()
    service_cmds = []

    class _FakeStdout:
        def __init__(self, text):
            self._data = text.encode()

        def read(self):
            return self._data

    class _FakeTransport:
        def open_channel(self, kind, dest, local, timeout=None):
            raise m.paramiko.ChannelException(2, "Connect failed")

        def set_keepalive(self, interval):
            pass

    class _FakeSSHClient:
        def set_missing_host_key_policy(self, policy):
            pass

        def connect(self, **kwargs):
            pass

        def exec_command(self, cmd, timeout=8):
            if "hitro_host_keys" in cmd:
                return None, _FakeStdout("MIRROR:v1091872.macloud.host\n"), None
            service_cmds.append(cmd)
            return None, _FakeStdout("inactive\n"), None

        def get_transport(self):
            return _FakeTransport()

        def close(self):
            pass

    class _DummySock:
        def close(self):
            pass

    monkeypatch.setattr(m, "probe_direct", lambda server_cfg, timeout: None)
    monkeypatch.setattr(m, "_open_direct_socket", lambda host, port, timeout: _DummySock())
    monkeypatch.setattr(m.paramiko, "SSHClient", _FakeSSHClient)
    monkeypatch.setattr(m.time, "sleep", lambda *_: None)

    config = {
        "ssh_timeout": 1,
        "ssh_retries": 0,
        "servers": {
            "HITRO": {
                "host": "185.250.47.112",
                "user": "root",
                "direct_check": True,
                "fallback_jump": "TALLIN",
                "services": ["remail"],
            },
            "MAC": {"host": "77.232.37.210", "user": "dms"},
            "TALLIN": {"host": "141.98.166.243", "user": "dms"},
        },
    }
    results = m.check_server("HITRO", config["servers"]["HITRO"], config)
    by_name = {r[0]: r for r in results}
    assert by_name["ssh"][1] == "fail"
    assert by_name["remail"][1] == "unknown"
    assert service_cmds == []


def test_hitro_dedicated_access_ip_is_recognized_as_hitro_target():
    assert m.HITRO_ACCESS_HOST == "185.250.46.9"
    assert m._is_hitro_target("HITRO", {"host": "185.250.46.9"}) is True
    assert m._is_hitro_target("CUSTOM_HITRO", {"host": "185.250.46.9"}) is True
    assert m._target_dest_for_jump(
        "HITRO", {"host": "185.250.46.9"}, "MAC", {"host": "77.232.37.210"}
    ) == ("192.168.6.37", 22)


def test_dual_stack_node_splits_direct_into_v4_and_v6_and_includes_ip_in_error(monkeypatch):
    probed_hosts = []

    def probe(server_cfg, timeout):
        probed_hosts.append(server_cfg["host"])
        if server_cfg["host"] == "89.22.236.42":
            raise TimeoutError("timed out")

    seen_connect = []

    def connect(name, server_cfg, config):
        seen_connect.append((server_cfg["host"], server_cfg.get("jump")))
        return _Client()

    monkeypatch.setattr(m, "probe_direct", probe)
    monkeypatch.setattr(m, "_get_ssh_client", connect)
    monkeypatch.setattr(m.time, "sleep", lambda *_: None)

    aeza_cfg = {
        "host": "89.22.236.42",
        "ipv6": "2a0b:4140:e996::2",
        "user": "dms",
        "direct_check": True,
        "fallback_jump": "STOCK",
        "disk_check": False,
    }
    assert m.direct_check_names(aeza_cfg) == ["direct-v4", "direct-v6"]
    results = m.check_server("AEZA", aeza_cfg, {"ssh_timeout": 1, "servers": {"STOCK": {}}})
    by_name = {r[0]: r for r in results}
    assert probed_hosts == ["89.22.236.42", "2a0b:4140:e996::2"]
    assert by_name["direct-v4"][1] == "warning"
    assert "89.22.236.42" in by_name["direct-v4"][2]
    assert by_name["direct-v6"][1] == "ok"
    assert by_name["ssh"][1] == "ok"
    # v4 failed but v6 direct probe answered: SSH connects over v6 directly without jump
    assert seen_connect == [("2a0b:4140:e996::2", None)]


def test_dual_stack_node_uses_fallback_jump_when_both_v4_and_v6_fail(monkeypatch):
    def probe(server_cfg, timeout):
        raise TimeoutError("timed out")

    seen_connect = []

    def connect(name, server_cfg, config):
        seen_connect.append((server_cfg["host"], server_cfg.get("jump")))
        return _Client()

    monkeypatch.setattr(m, "probe_direct", probe)
    monkeypatch.setattr(m, "_get_ssh_client", connect)
    monkeypatch.setattr(m.time, "sleep", lambda *_: None)

    aeza_cfg = {
        "host": "89.22.236.42",
        "ipv6": "2a0b:4140:e996::2",
        "user": "dms",
        "direct_check": True,
        "fallback_jump": "STOCK",
        "disk_check": False,
    }
    results = m.check_server("AEZA", aeza_cfg, {"ssh_timeout": 1, "servers": {"STOCK": {}}})
    by_name = {r[0]: r for r in results}
    assert by_name["direct-v4"][1] == "warning"
    assert "89.22.236.42" in by_name["direct-v4"][2]
    assert by_name["direct-v6"][1] == "warning"
    assert "2a0b:4140:e996::2" in by_name["direct-v6"][2]
    assert by_name["ssh"][1] == "ok"
    assert seen_connect == [("89.22.236.42", "STOCK")]


def test_status_api_exposes_ipv6_and_migrates_legacy_direct_rows(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from flask import Flask

    db_path = tmp_path / "mon.db"
    monkeypatch.setattr(m, "DB_PATH", db_path)
    aeza_cfg = {
        "host": "89.22.236.42",
        "ipv6": "2a0b:4140:e996::2",
        "user": "dms",
        "direct_check": True,
        "fallback_jump": "STOCK",
        "disk_check": False,
        "alerts": False,
    }
    monkeypatch.setattr(m, "load_config", lambda: {
        "check_interval": 300,
        "servers": {"AEZA": aeza_cfg},
    })
    m.init_db()
    conn = m.get_db()
    ts_old = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "INSERT INTO checks (timestamp, server, service, status, response_time_ms, error_msg) "
        "VALUES (?, 'AEZA', 'direct', 'warning', 5600, 'not reachable directly: timed out')",
        (ts_old,),
    )
    conn.commit()
    conn.close()

    with Flask(__name__).test_request_context("/"):
        srv = m.monitoring_status().get_json()["servers"]["AEZA"]
    assert srv["host"] == "89.22.236.42"
    assert srv["ipv6"] == "2a0b:4140:e996::2"
    assert srv["services"]["direct-v4"]["status"] == "warning"
    assert srv["services"]["direct-v6"]["status"] == "unknown"

    conn2 = m.get_db()
    m.migrate_direct_v4_checks(conn2, {"servers": {"AEZA": aeza_cfg}})
    assert conn2.in_transaction is False
    conn2.close()


def test_config_validates_ipv6_field():
    import config_api
    bad = {"servers": {"A": {"host": "1.2.3.4", "ipv6": 123, "user": "u"}}}
    assert config_api.validate_config(bad) == ["A: ipv6 must be a string"]
    ok = {"servers": {"A": {"host": "1.2.3.4", "ipv6": "2a0b:4140:e996::2", "user": "u"}}}
    assert config_api.validate_config(ok) == []


def test_check_server_mid_cycle_direct_session_drop_reconnects_via_fallback_jump(monkeypatch):
    """Инцидент 30.11.2026 05:35:08 UTC на ROY: прямое соединение 130.49.143.223:22
    прошло первые проверки, но на tg-proxy-tunnel транспорт оборвался посреди
    stdout.read() (вернув b'' при is_active()=False), после чего старый код
    прогнал оставшиеся 8 проверок по закрытой сессии ('SSH session not active'),
    вызвав 6 down и 3 warn. Монитор обязан распознать смерть транспорта,
    перевести direct в warning, переподключиться через fallback_jump и
    завершить опрос всех проверок на новой сессии."""
    seen_jumps = []

    class _FakeStdout:
        def __init__(self, data):
            self._data = data

        def read(self):
            return self._data

    class _FakeTransport:
        def __init__(self, active=True):
            self.active = active

        def is_active(self):
            return self.active

    class _DirectThenDeadClient:
        def __init__(self):
            self.tr = _FakeTransport(active=True)

        def get_transport(self):
            return self.tr

        def exec_command(self, cmd, timeout=8):
            if not self.tr.active:
                raise m.paramiko.SSHException("SSH session not active")
            if "tg-proxy-tunnel" in cmd:
                # Transport dies during stdout.read(), returning empty bytes
                self.tr.active = False
                return None, _FakeStdout(b""), None
            return None, _FakeStdout(b"active\n"), None

        def close(self):
            self.tr.active = False

    class _JumpClient:
        def get_transport(self):
            return _FakeTransport(active=True)

        def exec_command(self, cmd, timeout=8):
            if "df -P /" in cmd:
                return None, _FakeStdout(b"70\n"), None
            return None, _FakeStdout(b"active\n"), None

        def close(self):
            pass

    def connect(name, server_cfg, config):
        seen_jumps.append(server_cfg.get("jump"))
        if server_cfg.get("jump") is None:
            return _DirectThenDeadClient()
        return _JumpClient()

    monkeypatch.setattr(m, "probe_direct", lambda server_cfg, timeout: None)
    monkeypatch.setattr(m, "_get_ssh_client", connect)
    monkeypatch.setattr(m.time, "sleep", lambda *_: None)

    roy_cfg = {
        "host": "130.49.143.223",
        "user": "dms",
        "direct_check": True,
        "fallback_jump": "TALLIN",
        "disk_check": False,
        "services": ["tg-translator", "tg-proxy-tunnel", "fail2ban"],
        "custom_checks": [
            {"name": "disk-root", "command": "df -P /", "expect": "<= 85", "severity": "critical"},
        ],
    }
    results = m.check_server("ROY", roy_cfg, {"ssh_timeout": 1, "servers": {"TALLIN": {}}})
    by_name = {r[0]: r for r in results}
    assert seen_jumps == [None, "TALLIN"]
    assert by_name["ssh"][1] == "ok"
    assert by_name["direct"][1] == "warning"
    assert "130.49.143.223" in by_name["direct"][2]
    assert by_name["tg-translator"][1] == "ok"
    assert by_name["tg-proxy-tunnel"][1] == "ok"
    assert by_name["fail2ban"][1] == "ok"
    assert by_name["disk-root"][1] == "ok"
    assert by_name["disk-root"][4] == 70


def test_check_server_mid_cycle_session_drop_marks_remaining_checks_unknown_when_reconnect_fails(monkeypatch):
    """Если SSH-сессия оборвалась посреди опроса и переподключиться не удалось
    ни напрямую, ни через fallback_jump, монитор обязан перевести ssh в fail,
    а прерванную и все последующие проверки — в unknown, не зажигая ложные
    fail/warning с текстом 'SSH session not active'."""
    class _FakeStdout:
        def __init__(self, data):
            self._data = data

        def read(self):
            return self._data

    class _FlakyClient:
        def exec_command(self, cmd, timeout=8):
            if "tg-translator" in cmd:
                return None, _FakeStdout(b"active\n"), None
            raise m.paramiko.SSHException("Timeout opening channel.")

        def close(self):
            pass

    calls = []

    def connect(name, server_cfg, config):
        calls.append(server_cfg.get("jump"))
        if len(calls) == 1:
            return _FlakyClient()
        raise m.paramiko.SSHException("No existing session")

    monkeypatch.setattr(m, "probe_direct", lambda server_cfg, timeout: None)
    monkeypatch.setattr(m, "_get_ssh_client", connect)
    monkeypatch.setattr(m.time, "sleep", lambda *_: None)

    roy_cfg = {
        "host": "130.49.143.223",
        "user": "dms",
        "direct_check": True,
        "fallback_jump": "TALLIN",
        "disk_check": False,
        "services": ["tg-translator", "tg-proxy-tunnel", "fail2ban"],
        "custom_checks": [
            {"name": "disk-root", "command": "df -P /", "expect": "<= 85", "severity": "critical"},
            {"name": "procs", "command": "ls /proc", "expect": "<= 1500", "severity": "warning"},
        ],
    }
    results = m.check_server("ROY", roy_cfg, {"ssh_timeout": 1, "servers": {"TALLIN": {}}})
    by_name = {r[0]: r for r in results}
    assert calls == [None, "TALLIN"]
    assert by_name["ssh"][1] == "fail"
    assert by_name["direct"][1] == "warning"
    assert by_name["tg-translator"][1] == "ok"
    assert by_name["tg-proxy-tunnel"][1] == "unknown"
    assert by_name["fail2ban"][1] == "unknown"
    assert by_name["disk-root"][1] == "unknown"
    assert by_name["procs"][1] == "unknown"







def test_target_hosts_puts_the_primary_first_and_drops_duplicates():
    assert m._target_hosts({"host": "a", "alt_hosts": ["b", "a"]}) == ["a", "b"]
    assert m._target_hosts({"host": "a"}) == ["a"]
    assert m._target_hosts({"host": "a", "alt_hosts": "b"}) == ["a", "b"]


def test_probe_direct_moves_to_the_next_address_when_the_first_does_not_answer():
    # One node, two addresses: the wire address is gone, the Wi-Fi one answers.
    port = _banner_server(b"SSH-2.0-OpenSSH_10.0\r\n")
    m.probe_direct({"host": "127.0.0.2", "ssh_port": port, "alt_hosts": ["127.0.0.1"]}, timeout=2)
