import errno
import hashlib
import json
import logging
import os
import socket
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

import paramiko
import requests
from flask import Blueprint, jsonify, request

try:
    import socks  # PySocks; only needed for servers reached through `socks`
except ImportError:  # pragma: no cover - pysocks is in requirements.txt
    socks = None

logger = logging.getLogger(__name__)


def resolve_service(entry):
    """Normalize a service config entry to (name, check_dict).

    A bare string is shorthand for a systemd unit of the same name.
    A dict must carry 'name' and 'type' plus type-specific fields.
    """
    if isinstance(entry, str):
        return entry, {"type": "systemctl", "unit": entry}
    name = entry["name"]
    check = {k: v for k, v in entry.items() if k != "name"}
    check.setdefault("type", "systemctl")
    if check["type"] == "systemctl":
        check.setdefault("unit", name)
    return name, check


def service_names(services):
    return [resolve_service(s)[0] for s in services]


DISK_CHECK_NAME = "disk"
# Above 85% of the fullest writable filesystem is a warning (yellow, no
# incident, like `direct`); above 95% is a failure (red, incident, alert).
# The owner's rule (2026-11-26, warning raised from 80% on 2026-12-03) for
# every node in the fleet. A node may override the pair in its config
# (`disk_warn_pct`, `disk_crit_pct`): a6 and s8 live at 76-77% and cross 85%
# on ordinary builds — warning at 90% since 2026-12-28 (owner's word).
DISK_WARN_PCT = 85
DISK_CRIT_PCT = 95

# Fullest writable filesystem, in percent, with its mount point. `-l` drops
# network mounts, `-x` drops the pseudo filesystems that are always 0–1% or
# meaningless, and the /proc/mounts pass drops read-only filesystems and
# /dev/loop* images: an ISO or image mounted read-only cannot fill up, yet it
# reads 100% and would red the node (the Pi keeps game ISOs under /mnt).
DISK_COMMAND = (
    "df -P -l -x tmpfs -x devtmpfs -x squashfs -x overlay -x efivarfs "
    "-x ramfs 2>/dev/null | "
    "awk 'FILENAME == ARGV[1] { n = split($4, o, \",\"); "
    "for (j = 1; j <= n; j++) if (o[j] == \"ro\") ro[$2] = 1; next } "
    "FNR > 1 && $1 !~ /^\\/dev\\/loop/ { "
    "mp = $6; for (i = 7; i <= NF; i++) mp = mp \" \" $i; "
    "if (mp in ro) next; "
    "if ($5 + 0 > m) { m = $5 + 0; p = mp } } "
    "END { printf \"%d\\t%s\\n\", m + 0, p }' /proc/mounts -"
)


def disk_check_enabled(server_cfg):
    """Whether this node gets the built-in `disk` row. On by default.

    A node that already carries its own check under the same name keeps it:
    two rows named `disk` would collide on the (timestamp, server, service)
    key and one would silently overwrite the other.
    """
    if not (server_cfg or {}).get("disk_check", True):
        return False
    # A `muted` entry without `disk_check: false` would otherwise leave the row
    # running while the Muted panel claims it is off.
    if DISK_CHECK_NAME in (server_cfg or {}).get("muted", []):
        return False
    taken = set(service_names(server_cfg.get("services", [])))
    taken |= {c["name"] for c in server_cfg.get("custom_checks", []) if "name" in c}
    return DISK_CHECK_NAME not in taken


def direct_check_names(server_cfg):
    """Return direct check service names for a server config.

    A dual-stack node (with `ipv6` set) gets two rows — `direct-v4` and
    `direct-v6` — so direct reachability over IPv4 and IPv6 is visible
    separately. Single-stack nodes keep `direct`.
    """
    if not ((server_cfg or {}).get("direct_check") or (server_cfg or {}).get("fallback_jump")):
        return []
    if ((server_cfg or {}).get("ipv6") or "").strip():
        return ["direct-v4", "direct-v6"]
    return ["direct"]


def configured_services(server_cfg):
    """Return all check names currently configured for a server."""
    custom_names = [c["name"] for c in server_cfg.get("custom_checks", []) if "name" in c]
    direct_names = direct_check_names(server_cfg)
    disk_names = [DISK_CHECK_NAME] if disk_check_enabled(server_cfg) else []
    return (["ssh"] + direct_names + disk_names
            + service_names(server_cfg.get("services", [])) + custom_names)


def parse_disk_usage(output):
    """Parse `DISK_COMMAND` output into (percent, mount point)."""
    parts = (output or "").split()
    if not parts or not parts[0].lstrip("-").isdigit():
        raise ValueError(f"no disk data: {output!r}")
    return int(parts[0]), (parts[1] if len(parts) > 1 else "")


def disk_thresholds(server_cfg):
    """Warning/failure percentages for this node's built-in `disk` row.

    Fleet defaults are 85/95; a node may name its own pair in the config
    (`disk_warn_pct`, `disk_crit_pct`, validated by config_api). A value that
    is not a whole percent, or a warning not below the failure line, falls
    back to the fleet pair: a bad entry must not take the row off.
    """
    cfg = server_cfg or {}

    def pct(key, default):
        v = cfg.get(key)
        if isinstance(v, int) and not isinstance(v, bool) and 0 < v < 100:
            return v
        return default

    warn = pct("disk_warn_pct", DISK_WARN_PCT)
    crit = pct("disk_crit_pct", DISK_CRIT_PCT)
    return (warn, crit) if warn < crit else (DISK_WARN_PCT, DISK_CRIT_PCT)


def disk_status(pct, mount, warn_pct=DISK_WARN_PCT, crit_pct=DISK_CRIT_PCT):
    """Map used percent of the fullest filesystem to (status, error)."""
    where = f" on {mount}" if mount else ""
    if pct > crit_pct:
        return "fail", f"Disk {pct}% used{where}, over {crit_pct}%"
    if pct > warn_pct:
        return "warning", f"Disk {pct}% used{where}, over {warn_pct}%"
    return "ok", None


def _eval_expect(expr, val, raw):
    expr = (expr or "").strip()
    for op in ("<=", ">=", "==", "!=", "<", ">"):
        if expr.startswith(op):
            try:
                threshold = int(expr[len(op):].strip())
            except (ValueError, TypeError):
                return bool(raw)
            return {
                "<=": val <= threshold, ">=": val >= threshold,
                "==": val == threshold, "!=": val != threshold,
                "<": val < threshold, ">": val > threshold,
            }[op]
    return bool(raw)


def build_check_command(check):
    """Return the remote shell command for a non-systemctl check type, or None."""
    t = check["type"]
    if t == "port":
        port = check["port"]
        return f"ss -tlnp 2>/dev/null | grep -q ':{port} ' && echo listening || echo closed"
    if t == "docker":
        c = check["container"]
        return f"sudo docker ps --filter name={c} --format '{{{{.Status}}}}' 2>/dev/null | head -1"
    if t in ("interface", "wireguard"):
        iface = check.get("iface", "wg0" if t == "wireguard" else "")
        return f"ip link show {iface} 2>/dev/null | head -1"
    if t == "http":
        url = check["url"]
        return f"curl -so /dev/null -w '%{{http_code}}' --max-time 5 {url} 2>/dev/null || echo 000"
    return None


monitoring_bp = Blueprint("monitoring", __name__)

# Config dir defaults to ./config but can be redirected (e.g. for demo/test
# runs) via HOSTERY_CONFIG_DIR so real config.json / monitoring.db are untouched.
CONFIG_DIR = Path(os.environ.get("HOSTERY_CONFIG_DIR", Path(__file__).parent / "config"))
DB_PATH = CONFIG_DIR / "monitoring.db"
CONFIG_PATH = CONFIG_DIR / "config.json"

_lock = threading.Lock()
_scheduler_started = False
_last_check_time = None
_next_check_time = None

# In-process cache of the /api/monitoring/status `servers` block. The 24h
# aggregates fold every check row of every server in Python (~1.7 s CPU on
# s8); while a check cycle's paramiko threads compete for the GIL the same
# call stretched to 17+ s (qa measurements 2026-12-21), tripping probe
# timeouts. The block only changes when a cycle commits or config changes.
# After a cycle the scheduler refreshes it in its own thread
# (refresh_status_cache) instead of dropping it: a probe then never computes
# the block on the request path — 31.12.2026 the first status request after a
# cycle took 53-111 s under host load and hit the 25 s probe timeout.
# Invalidating (invalidate_status_cache) stays for purges, mutes and manual
# history deletes.
_STATUS_CACHE_LOCK = threading.RLock()
_status_cache = {"key": None, "servers": None}
_status_generation = 0


# --- Database ---


def get_db():
    conn = sqlite3.connect(str(DB_PATH), timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db():
    conn = get_db()
    # Migrate: add columns if they don't exist
    try:
        conn.execute("ALTER TABLE incidents ADD COLUMN error_msg TEXT")
    except Exception:
        pass
    try:
        conn.execute("ALTER TABLE incidents ADD COLUMN suppressed_until TEXT")
    except Exception:
        pass
    try:
        conn.execute("ALTER TABLE checks ADD COLUMN value INTEGER")
    except Exception:
        pass
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS checks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            server TEXT NOT NULL,
            service TEXT NOT NULL,
            status TEXT NOT NULL,
            response_time_ms INTEGER,
            error_msg TEXT,
            value INTEGER,
            UNIQUE(timestamp, server, service)
        );
        CREATE INDEX IF NOT EXISTS idx_checks_ts ON checks(timestamp);
        CREATE INDEX IF NOT EXISTS idx_checks_server ON checks(server, timestamp);

        CREATE TABLE IF NOT EXISTS incidents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            server TEXT NOT NULL,
            service TEXT NOT NULL,
            started_at TEXT NOT NULL,
            resolved_at TEXT,
            error_msg TEXT,
            notified INTEGER DEFAULT 0,
            suppressed_until TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_incidents_open
            ON incidents(resolved_at) WHERE resolved_at IS NULL;
    """)
    conn.close()


def prune_old_checks(days, invalidate=True):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    conn = get_db()
    conn.execute("DELETE FROM checks WHERE timestamp < ?", (cutoff,))
    conn.commit()
    conn.close()
    if invalidate:
        invalidate_status_cache()


# --- Config ---


def load_config():
    with open(CONFIG_PATH, "r") as f:
        return json.load(f)


# --- SSH Checks ---

DEFAULT_FALLBACK_JUMPS = (
    "GESS",
    "MAC",
    "EMMET",
    "FINKA",
    "TBILISI",
    "ROY",
    "COV",
    "VILN",
)
HITRO_PUBLIC_HOST = "185.250.47.112"
HITRO_ACCESS_HOST = "185.250.46.9"
HITRO_PUBLIC_HOSTS = (HITRO_PUBLIC_HOST, HITRO_ACCESS_HOST)
HITRO_REAL_TUN_HOST = "192.168.6.37"
MAC_PUBLIC_HOST = "77.232.37.210"
JUMP_NEG_TTL = 180.0
_JUMP_NEG_CACHE = {}
_JUMP_NEG_LOCK = threading.Lock()


class BastionMirrorError(Exception):
    """Connection intended for HITRO landed on the MAC bastion mirror (sshd-bastion)."""


def _is_hitro_target(server_name, server_cfg):
    if (server_cfg or {}).get("allow_bastion_mirror"):
        return False
    if (server_cfg or {}).get("reject_bastion_mirror"):
        return True
    return server_name == "HITRO" or (
        server_name != "MAC" and (server_cfg or {}).get("host") in HITRO_PUBLIC_HOSTS
    )


def _target_dest_for_jump(server_name, server_cfg, cur_jump, jump_cfg):
    """Resolve the direct-tcpip destination (host, port) from a jump host.

    On MAC (77.232.37.210), outbound TCP to HITRO's public IP 185.250.47.112:22
    without IP_TOS=0x04 is DNATed by iptables OUTPUT back to MAC's local
    127.0.0.1:22022 (sshd-bastion mirror). Reaching the real HITRO through MAC
    must therefore use HITRO's tun6 address (192.168.6.37:22).
    """
    port = int(server_cfg.get("ssh_port", 22))
    host = server_cfg["host"]
    if _is_hitro_target(server_name, server_cfg) and (
        cur_jump == "MAC" or (jump_cfg and jump_cfg.get("host") == MAC_PUBLIC_HOST)
    ):
        host = server_cfg.get("real_tun_host", HITRO_REAL_TUN_HOST)
        port = int(server_cfg.get("real_tun_port", 22))
    return (host, port)


def _verify_not_bastion_mirror(server_name, server_cfg, client, timeout=8):
    """Ensure a connection to HITRO did not land on the MAC sshd-bastion mirror.

    On MAC, sshd-bastion serves HITRO's host keys from /etc/ssh/hitro_host_keys.
    If local detour (hitro-ssh-detour) or transit DNAT routes HITRO:22 to MAC,
    running HITRO service checks on MAC produces 15 false service failures.
    """
    if not _is_hitro_target(server_name, server_cfg):
        return
    exec_fn = getattr(client, "exec_command", None)
    if not callable(exec_fn):
        return
    _, stdout, _ = exec_fn(
        "test -d /etc/ssh/hitro_host_keys && echo MIRROR:$(hostname) || echo REAL:$(hostname)",
        timeout=timeout,
    )
    out = stdout.read().decode(errors="replace").strip()
    if out.startswith("MIRROR:"):
        mirror_host = out.split(":", 1)[1].strip() or "MAC"
        raise BastionMirrorError(
            f"connected to bastion mirror {mirror_host} instead of real HITRO"
        )


def clear_jump_neg_cache():
    """Clear negative cache of unreachable jump hosts."""
    with _JUMP_NEG_LOCK:
        _JUMP_NEG_CACHE.clear()


def _get_jump_neg_cache(key, now, ttl):
    if ttl <= 0:
        return None
    with _JUMP_NEG_LOCK:
        entry = _JUMP_NEG_CACHE.get(key)
        if not entry:
            return None
        ts, err = entry
        if now - ts < ttl:
            return err
        _JUMP_NEG_CACHE.pop(key, None)
        return None


def _set_jump_neg_cache(key, now, err):
    with _JUMP_NEG_LOCK:
        _JUMP_NEG_CACHE[key] = (now, err)


def _clear_jump_neg_cache_key(key):
    with _JUMP_NEG_LOCK:
        _JUMP_NEG_CACHE.pop(key, None)


def _expand_jump_names(val):
    if not val:
        return []
    if isinstance(val, (list, tuple)):
        return [x for x in val if x]
    return [val]


def _get_ssh_client(server_name, server_cfg, config):
    """Create paramiko SSHClient for a server, handling jump hosts."""
    timeout = config.get("ssh_timeout", 10)
    key_path = server_cfg.get("key")
    if key_path:
        key_path = os.path.expanduser(key_path)

    # Порт берётся из конфигурации, а не подразумевается 22. Он и раньше был
    # в схеме (`ssh_port`), но учитывался только в ветке SOCKS: прямое
    # соединение молча шло на 22, то есть узел, доступный через loopback-форвард
    # на другом порту, проверялся бы не тот. Так выглядит запасной ноутбук с
    # малины — его sshd приходит на 127.0.0.1:2203, а на :22 отвечает сама
    # малина: проверка была бы зелёной, отвечая о другой машине.
    base_connect_kwargs = {
        "hostname": server_cfg["host"],
        "port": int(server_cfg.get("ssh_port", 22)),
        "username": server_cfg["user"],
        "timeout": timeout,
    }
    if key_path:
        base_connect_kwargs["key_filename"] = key_path

    # A node may live at two addresses — wire and Wi-Fi. A dead first address
    # must not mark the node dead while the other one answers: the direct path
    # tries each address in order and keeps the first socket that opens.
    hosts = _target_hosts(server_cfg)

    jump_name = server_cfg.get("jump")
    client = None
    sock = None

    if jump_name:
        # Connect through jump host; if the primary jump host itself is
        # unreachable directly or cannot open a channel to dest and has its own
        # fallback_jump (or other external jump hosts exist in config), follow
        # the full fallback chain without looping and skip recently failed jump
        # hosts via negative cache (JUMP_NEG_TTL).
        local = ("127.0.0.1", 0)
        servers = config.get("servers", {})
        neg_ttl = float(config.get("jump_neg_ttl", JUMP_NEG_TTL))
        now = time.monotonic()

        queue = _expand_jump_names(jump_name)
        queue.extend(_expand_jump_names(server_cfg.get("fallback_jump")))
        if _is_hitro_target(server_name, server_cfg) and "MAC" in servers and "MAC" not in queue:
            queue.append("MAC")
        default_jumps = config.get("default_fallback_jumps", DEFAULT_FALLBACK_JUMPS)

        seen_jumps = {server_name}
        jump_client = None
        last_jump_err = None
        last_chan_err = None
        default_appended = False

        while queue or not default_appended:
            if not queue:
                default_appended = True
                for cand in default_jumps:
                    if cand in servers and cand not in seen_jumps:
                        queue.append(cand)
                if not queue:
                    break

            cur_jump = queue.pop(0)
            if not cur_jump or cur_jump in seen_jumps or cur_jump not in servers:
                continue
            seen_jumps.add(cur_jump)
            jump_cfg = servers[cur_jump]
            for cand in _expand_jump_names(jump_cfg.get("fallback_jump")):
                if cand not in seen_jumps:
                    queue.append(cand)

            cur_dest = _target_dest_for_jump(server_name, server_cfg, cur_jump, jump_cfg)
            host_key = (cur_jump, jump_cfg.get("host"))
            chan_key = (cur_jump, jump_cfg.get("host"), cur_dest)
            cached_host_err = _get_jump_neg_cache(host_key, now, neg_ttl)
            if cached_host_err is not None:
                last_jump_err = (cur_jump, cached_host_err)
                continue
            cached_chan_err = _get_jump_neg_cache(chan_key, now, neg_ttl)
            if cached_chan_err is not None:
                last_chan_err = cached_chan_err
                continue

            jump_key = jump_cfg.get("key")
            if jump_key:
                jump_key = os.path.expanduser(jump_key)

            jc = paramiko.SSHClient()
            jc.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            try:
                jc.connect(
                    hostname=jump_cfg["host"],
                    username=jump_cfg["user"],
                    key_filename=jump_key,
                    timeout=timeout,
                )
            except Exception as e:
                try:
                    jc.close()
                except Exception:
                    pass
                _set_jump_neg_cache(host_key, now, e)
                last_jump_err = (cur_jump, e)
                continue

            _clear_jump_neg_cache_key(host_key)

            chan = None
            cand_client = None
            try:
                transport = jc.get_transport()
                if transport is None:
                    raise paramiko.SSHException("No existing session")
                # Bound the channel open: without a timeout the jump host's kernel
                # keeps retrying the SYN to dest:22 for ~140s on a transient leg loss
                # (e.g. POLKA->EMMET), blocking the worker the whole time before
                # raising ChannelException. Fail fast instead.
                chan = transport.open_channel("direct-tcpip", cur_dest, local, timeout=timeout)
                cand_client = paramiko.SSHClient()
                cand_client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
                cand_client.connect(**base_connect_kwargs, sock=chan)
                _verify_not_bastion_mirror(server_name, server_cfg, cand_client, timeout=timeout)
                _clear_jump_neg_cache_key(chan_key)
                jump_client = jc
                client = cand_client
                client._jump_client = jump_client
                sock = chan
                break
            except Exception as e:
                if chan is not None and hasattr(chan, "close"):
                    try:
                        chan.close()
                    except Exception:
                        pass
                if cand_client is not None:
                    try:
                        cand_client.close()
                    except Exception:
                        pass
                try:
                    jc.close()
                except Exception:
                    pass
                _set_jump_neg_cache(chan_key, now, e)
                last_chan_err = e

        if jump_client is None:
            if last_chan_err is not None:
                raise last_chan_err
            first_jump = _expand_jump_names(jump_name)[0] if _expand_jump_names(jump_name) else str(jump_name)
            failed_name, failed_err = last_jump_err or (first_jump, RuntimeError("unknown jump host"))
            # Tagged so that a dead jump host is never read as "the target
            # node is switched off" (see node_did_not_answer).
            raise JumpHostError(f"jump host {failed_name}: {failed_err}") from failed_err

    if client is None:
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

        # Optional SOCKS5 proxy (e.g. an autossh/ssh -D tunnel). Accepts
        # "host:port" or {"host":..., "port":...}. Mutually exclusive with jump.
        socks_cfg = server_cfg.get("socks")
        if socks_cfg and sock is None:
            import socks as _socks  # PySocks
            if isinstance(socks_cfg, str):
                sh, _, sp = socks_cfg.partition(":")
                socks_host, socks_port = sh or "127.0.0.1", int(sp or 1080)
            else:
                socks_host = socks_cfg.get("host", "127.0.0.1")
                socks_port = int(socks_cfg.get("port", 1080))
            s = _socks.socksocket()
            s.set_proxy(_socks.SOCKS5, socks_host, socks_port)
            s.settimeout(timeout)
            s.connect((server_cfg["host"], int(server_cfg.get("ssh_port", 22))))
            sock = s

        if sock is None and len(hosts) > 1 and not socks_cfg:
            # Wire and Wi-Fi addresses of one node: the first address is not the
            # node, the first address that answers is.
            conn_host, sock = _pick_reachable_host(
                hosts, int(server_cfg.get("ssh_port", 22)), timeout
            )
            base_connect_kwargs["hostname"] = conn_host

        if sock is None and (server_cfg.get("direct_check") or server_cfg.get("fallback_jump")):
            sock = _open_direct_socket(
                server_cfg["host"], int(server_cfg.get("ssh_port", 22)), timeout
            )

        connect_kwargs = dict(base_connect_kwargs)
        if sock:
            connect_kwargs["sock"] = sock

        try:
            client.connect(**connect_kwargs)
            _verify_not_bastion_mirror(server_name, server_cfg, client, timeout=timeout)
        except Exception:
            if sock is not None and hasattr(sock, "close"):
                try:
                    sock.close()
                except Exception:
                    pass
            _close_ssh_client(client)
            raise
    # Enable keepalive to prevent stale connections
    transport = client.get_transport()
    if transport:
        transport.set_keepalive(30)
    return client


def _close_ssh_client(client):
    try:
        client.close()
    except Exception:
        pass
    jump = getattr(client, "_jump_client", None)
    if jump:
        try:
            jump.close()
        except Exception:
            pass


def _transport_died(client):
    """True when an SSHClient exposes a Transport whose session is inactive."""
    get_tr = getattr(client, "get_transport", None)
    if not callable(get_tr):
        return False
    tr = get_tr()
    if tr is None:
        return True
    is_act = getattr(tr, "is_active", None)
    return callable(is_act) and not is_act()


def _is_ssh_session_lost(exc, client=None):
    """True when an exception during _ssh_exec means the SSH session/transport died."""
    if client is not None and _transport_died(client):
        return True
    if isinstance(exc, (TimeoutError, EOFError, ConnectionResetError, BrokenPipeError)):
        return True
    if isinstance(exc, paramiko.SSHException):
        msg = str(exc)
        return (
            "SSH session not active" in msg
            or "Session not active" in msg
            or "No existing session" in msg
            or "Socket is closed" in msg
            or "Unable to open channel" in msg
            or "Timeout opening channel" in msg
        )
    return False


class _MidCycleSessionLost(Exception):
    """Raised when the SSH session drops mid-cycle and reconnect also fails."""


def _ssh_exec(client, cmd, timeout=8):
    """Execute SSH command with retry on channel timeout."""
    try:
        _, stdout, stderr = client.exec_command(cmd, timeout=timeout)
        out = stdout.read().decode().strip()
        if _transport_died(client):
            raise paramiko.SSHException("SSH session not active")
        return out
    except Exception as e:
        if _transport_died(client):
            raise
        if isinstance(e, TimeoutError) or "Timeout opening channel" in str(e) or "Channel" in str(e):
            # Retry once after short delay
            time.sleep(1)
            _, stdout, stderr = client.exec_command(cmd, timeout=timeout)
            out = stdout.read().decode().strip()
            if _transport_died(client):
                raise paramiko.SSHException("SSH session not active")
            return out
        raise


# --- Switched-off nodes ---
#
# A workstation the owner powers down at will is not an outage when it stops
# answering. A server entry with `"switched_off_ok": true` records such a
# failure as status "off": neutral grey in the UI, no incident, no alert. Only
# a failure that means "nothing answered at the node" counts; a node that
# answers but rejects the key, or whose services fail, is reported as usual.


class JumpHostError(Exception):
    """The jump host itself could not be reached — says nothing about the target."""


# errno values meaning "nothing is listening / no route to the node".
_UNREACHABLE_ERRNOS = {
    errno.ECONNREFUSED, errno.ECONNRESET, errno.ETIMEDOUT,
    errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EHOSTDOWN,
}
# SOCKS5 replies where the proxy worked but the destination did not answer:
# network unreachable, host unreachable, connection refused, TTL expired.
_SOCKS5_UNREACHABLE = ("0x03", "0x04", "0x05", "0x06")


def switched_off_ok(server_cfg):
    """Whether an unreachable node is an expected state rather than an outage."""
    return bool((server_cfg or {}).get("switched_off_ok", False))


def node_did_not_answer(exc):
    """True when an SSH connect failure means the node itself did not answer.

    Covers connect timeouts, refused / reset connections, no route, a loopback
    forward that accepts and immediately closes (banner read fails), a jump
    host or SOCKS proxy reporting the destination unreachable. Excludes
    failures of the path (jump host or SOCKS proxy down) and anything after
    the node answered (authentication, host key, missing key file).
    """
    if isinstance(exc, JumpHostError):
        return False
    if socks is not None and isinstance(exc, socks.ProxyError):
        if isinstance(exc, socks.ProxyConnectionError):
            return False  # the proxy itself is down
        if isinstance(exc, socks.SOCKS5Error):
            return str(exc)[:4] in _SOCKS5_UNREACHABLE
        return exc.socket_err is not None and node_did_not_answer(exc.socket_err)
    if isinstance(exc, paramiko.ChannelException):
        # direct-tcpip through a jump host: code 2 = connect failed.
        return exc.code == paramiko.common.OPEN_FAILED_CONNECT_FAILED
    if isinstance(exc, paramiko.SSHException):
        msg = str(exc)
        return (msg.startswith("Error reading SSH protocol banner")
                or msg.startswith("Timeout opening channel")
                or msg.startswith("No existing session"))
    if isinstance(exc, (TimeoutError, EOFError, ConnectionRefusedError, ConnectionResetError)):
        return True
    if isinstance(exc, paramiko.ssh_exception.NoValidConnectionsError):
        return True
    if isinstance(exc, OSError):
        return exc.errno in _UNREACHABLE_ERRNOS
    return False


DIRECT_PROBE_TOS = 0x04
DIRECT_PROBE_CLIENT_BANNER = b"SSH-2.0-OpenSSH_probe\r\n"


def _open_direct_socket(host, port, timeout):
    """Open a TCP socket marked with DIRECT_PROBE_TOS (0x04) so local nat OUTPUT detours
    (e.g. hitro-ssh-detour) let direct SSH connections leave directly instead of
    redirecting them to a detour listener or standby bastion.
    """
    infos = socket.getaddrinfo(host, port, socket.AF_UNSPEC, socket.SOCK_STREAM)
    if not infos:
        raise OSError(f"cannot resolve {host}:{port}")
    af, socktype, proto, _, sa = infos[0]
    s = socket.socket(af, socktype, proto)
    try:
        s.settimeout(timeout)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        if af == socket.AF_INET:
            try:
                s.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, DIRECT_PROBE_TOS)
            except OSError:
                pass
        s.connect(sa)
        return s
    except Exception:
        s.close()
        raise


def probe_direct(server_cfg, timeout):
    """Reach host:ssh_port from the monitor itself — no jump, no proxy.

    Marks the socket with DIRECT_PROBE_TOS (0x04) so local nat OUTPUT detours
    (e.g. hitro-ssh-detour) let the probe leave directly, sends a client
    SSH-2.0 banner immediately upon connect, and reads past the server's banner
    newline so DPI filters that blackhole the flow on the client's SSH-2.0
    identification (such as MGTS -> HITRO:22) time out instead of passing on a
    passive server-banner read.
    """
    port = int(server_cfg.get("ssh_port", 22))
    last = None
    for host in _target_hosts(server_cfg):
        try:
            return _probe_direct_host(host, port, timeout)
        except OSError as exc:
            last = exc
    raise last or OSError("no addresses to probe")


def _target_hosts(server_cfg):
    """The node's addresses, primary first: `host`, then `alt_hosts`.

    One node may answer at two addresses (wire and Wi-Fi). They are the same
    machine for every check; the monitor only needs one of them to answer.
    """
    hosts = [server_cfg["host"]]
    alt = server_cfg.get("alt_hosts")
    if isinstance(alt, str):
        alt = [alt]
    for item in alt or []:
        if item and item not in hosts:
            hosts.append(item)
    return hosts


def _pick_reachable_host(hosts, port, timeout):
    """First address that accepts a TCP connection, with the socket kept open.

    The socket is handed to paramiko, so the pick costs one connection, not
    two. When no address answers, the last error is raised — it names a real
    address, not the abstract node.
    """
    last = None
    for host in hosts:
        try:
            return host, _open_direct_socket(host, port, timeout)
        except OSError as exc:
            last = exc
    raise last or OSError("no addresses to try")


def _probe_direct_host(host, port, timeout):
    with _open_direct_socket(host, port, timeout) as s:
        s.sendall(DIRECT_PROBE_CLIENT_BANNER)
        banner = s.recv(64)
        if not banner.startswith(b"SSH-"):
            raise OSError(f"no SSH banner from {host}:{port}: {banner[:24]!r}")
        while b"\n" not in banner and len(banner) < 256:
            more = s.recv(64)
            if not more:
                break
            banner += more
        after_nl = banner.split(b"\n", 1)[1] if b"\n" in banner else b""
        if not after_nl:
            # Wait for KEXINIT bytes from real sshd (or clean EOF from test stub);
            # a middlebox that drops the flow after client banner will time out here.
            s.recv(64)


def check_server(server_name, server_cfg, config):
    """Run all checks for a single server.

    Returns a list of (service, status, error, response_ms[, value]) — custom
    checks add the integer their command printed, so it can be stored and
    plotted rather than only judged against `expect`.
    """
    results = []

    # Direct reachability next to liveness (2026-11-13). `direct_check` adds a
    # `direct` row (or `direct-v4` + `direct-v6` when `ipv6` is set): the
    # monitor opens host:ssh_port itself, no jump. A node reachable only around
    # the block is then ssh ok + direct warning instead of plain green.
    # `fallback_jump` routes the liveness check: directly when a direct probe
    # answered, through that jump when it did not.
    direct_rows = []
    route_cfg = server_cfg
    ipv6_host = (server_cfg.get("ipv6") or "").strip()
    v4_name = "direct-v4" if ipv6_host else "direct"
    v4_ok = False
    v6_ok = False
    if server_cfg.get("direct_check") or server_cfg.get("fallback_jump"):
        direct_timeout = config.get("direct_timeout", 5)
        d_start = time.time()
        try:
            probe_direct(server_cfg, direct_timeout)
            direct_rows.append((v4_name, "ok", None, int((time.time() - d_start) * 1000)))
            v4_ok = True
        except Exception as e:
            direct_rows.append((
                v4_name, "warning",
                f"not reachable directly ({server_cfg['host']}): {e}",
                int((time.time() - d_start) * 1000),
            ))
        if ipv6_host:
            d6_start = time.time()
            v6_cfg = dict(server_cfg, host=ipv6_host)
            try:
                probe_direct(v6_cfg, direct_timeout)
                direct_rows.append(("direct-v6", "ok", None, int((time.time() - d6_start) * 1000)))
                v6_ok = True
            except Exception as e:
                direct_rows.append((
                    "direct-v6", "warning",
                    f"not reachable directly ({ipv6_host}): {e}",
                    int((time.time() - d6_start) * 1000),
                ))
        if not server_cfg.get("jump"):
            if v4_ok:
                route_cfg = server_cfg
            elif ipv6_host and v6_ok:
                route_cfg = dict(server_cfg, host=ipv6_host)
            elif server_cfg.get("fallback_jump"):
                route_cfg = dict(server_cfg, jump=server_cfg["fallback_jump"])

    def _set_direct_warning(row_name, host_label, err, ms):
        for idx, r in enumerate(direct_rows):
            if r[0] == row_name:
                direct_rows[idx] = (
                    row_name, "warning",
                    f"not reachable directly ({host_label}): {err}",
                    ms,
                )
                return

    start = time.time()

    # Connect with a short retry. A single transient SYN drop on a jump leg
    # (e.g. POLKA->EMMET:22) makes the channel open fail while the data plane
    # stays up; one quick retry collapses that single-sample noise. A genuine
    # multi-minute outage still fails every attempt and is reported as down.
    retries = config.get("ssh_retries", 1)
    retry_delay = config.get("ssh_retry_delay", 3)
    client = None
    last_err = None
    for attempt in range(retries + 1):
        try:
            client = _get_ssh_client(server_name, route_cfg, config)
            break
        except Exception as e:
            last_err = e
            fallback = server_cfg.get("fallback_jump")
            if not route_cfg.get("jump"):
                cur_host = route_cfg.get("host")
                if ipv6_host and cur_host == ipv6_host:
                    _set_direct_warning("direct-v6", ipv6_host, e, int((time.time() - start) * 1000))
                else:
                    _set_direct_warning(v4_name, server_cfg["host"], e, int((time.time() - start) * 1000))
                    if ipv6_host and v6_ok:
                        route_cfg = dict(server_cfg, host=ipv6_host)
                        try:
                            client = _get_ssh_client(server_name, route_cfg, config)
                            break
                        except Exception as v6_err:
                            last_err = v6_err
                            e = v6_err
                            _set_direct_warning("direct-v6", ipv6_host, v6_err, int((time.time() - start) * 1000))
                fb_jumps = []
                if isinstance(e, BastionMirrorError) and "MAC" in config.get("servers", {}):
                    fb_jumps.append("MAC")
                for cand in _expand_jump_names(fallback):
                    if cand not in fb_jumps:
                        fb_jumps.append(cand)
                if fb_jumps:
                    jump_val = fb_jumps[0] if len(fb_jumps) == 1 else fb_jumps
                    route_cfg = dict(server_cfg, jump=jump_val)
                    try:
                        client = _get_ssh_client(server_name, route_cfg, config)
                        break
                    except Exception as fb_err:
                        last_err = fb_err
            if attempt < retries:
                time.sleep(retry_delay)
    if client is None:
        elapsed = int((time.time() - start) * 1000)
        if switched_off_ok(server_cfg) and node_did_not_answer(last_err):
            # Expected state, not an outage: every check of the node is
            # recorded as "off" so open incidents close and nothing alerts.
            logger.info(f"{server_name} is switched off: {last_err}")
            results.append(("ssh", "off", str(last_err), elapsed))
            for d_row in direct_rows:
                results.append((d_row[0], "off", None, 0))
            if disk_check_enabled(server_cfg):
                results.append((DISK_CHECK_NAME, "off", None, 0))
            for entry in server_cfg.get("services", []):
                svc, _ = resolve_service(entry)
                results.append((svc, "off", None, 0))
            for check in server_cfg.get("custom_checks", []):
                results.append((check.get("name", "custom"), "off", None, 0))
            return results
        logger.warning(f"SSH connect failed for {server_name}: {last_err}")
        # SSH itself is down — services are unknown (can't check)
        results.append(("ssh", "fail", str(last_err), elapsed))
        results.extend(direct_rows)
        if disk_check_enabled(server_cfg):
            results.append((DISK_CHECK_NAME, "unknown", None, 0))
        # Resolve each entry to its service NAME — entries may be dicts in the
        # config-driven model, and a dict can't be stored as a service key.
        for entry in server_cfg.get("services", []):
            svc, _ = resolve_service(entry)
            results.append((svc, "unknown", None, 0))
        return results

    elapsed_ssh = int((time.time() - start) * 1000)
    results.append(("ssh", "ok", None, elapsed_ssh))
    results.extend(direct_rows)

    session_lost = False

    def _update_result_row(row_name, new_tuple):
        for idx, r in enumerate(results):
            if r[0] == row_name:
                results[idx] = new_tuple
                return

    def _reconnect_after_session_loss(loss_err):
        nonlocal client, route_cfg, session_lost
        _close_ssh_client(client)
        client = None
        fallback = server_cfg.get("fallback_jump")
        if not route_cfg.get("jump"):
            cur_host = route_cfg.get("host")
            ms_now = int((time.time() - start) * 1000)
            if ipv6_host and cur_host == ipv6_host:
                _set_direct_warning("direct-v6", ipv6_host, loss_err, ms_now)
                _update_result_row("direct-v6", (
                    "direct-v6", "warning",
                    f"not reachable directly ({ipv6_host}): {loss_err}", ms_now,
                ))
            else:
                _set_direct_warning(v4_name, server_cfg["host"], loss_err, ms_now)
                _update_result_row(v4_name, (
                    v4_name, "warning",
                    f"not reachable directly ({server_cfg['host']}): {loss_err}", ms_now,
                ))
                if ipv6_host and v6_ok:
                    route_cfg = dict(server_cfg, host=ipv6_host)
                    try:
                        client = _get_ssh_client(server_name, route_cfg, config)
                        return
                    except Exception as v6_err:
                        loss_err = v6_err
                        _set_direct_warning("direct-v6", ipv6_host, v6_err, ms_now)
                        _update_result_row("direct-v6", (
                            "direct-v6", "warning",
                            f"not reachable directly ({ipv6_host}): {v6_err}", ms_now,
                        ))
            fb_jumps = []
            for cand in _expand_jump_names(fallback):
                if cand not in fb_jumps:
                    fb_jumps.append(cand)
            if fb_jumps:
                jump_val = fb_jumps[0] if len(fb_jumps) == 1 else fb_jumps
                route_cfg = dict(server_cfg, jump=jump_val)
        try:
            client = _get_ssh_client(server_name, route_cfg, config)
        except Exception as rec_err:
            session_lost = True
            _update_result_row("ssh", ("ssh", "fail", str(rec_err), int((time.time() - start) * 1000)))
            raise _MidCycleSessionLost(str(rec_err)) from rec_err

    def _exec_check_cmd(cmd, timeout=8):
        if session_lost:
            raise _MidCycleSessionLost("SSH session lost")
        try:
            return _ssh_exec(client, cmd, timeout=timeout)
        except Exception as e:
            if not _is_ssh_session_lost(e, client):
                raise
            _reconnect_after_session_loss(e)
            return _ssh_exec(client, cmd, timeout=timeout)

    # Disk usage of the fullest writable filesystem (2026-11-26, owner's rule):
    # built in rather than a per-node custom check, so every node in the fleet
    # gets the same 85% / 95% thresholds; a node may override the pair in its
    # config (disk_thresholds). A check that cannot read the numbers
    # is a warning, not a silent green: an unreadable `df` must not look clean.
    if disk_check_enabled(server_cfg):
        disk_start = time.time()
        try:
            output = _exec_check_cmd(DISK_COMMAND, timeout=10)
            pct, mount = parse_disk_usage(output)
            warn_pct, crit_pct = disk_thresholds(server_cfg)
            status, error = disk_status(pct, mount, warn_pct, crit_pct)
            results.append((DISK_CHECK_NAME, status, error,
                            int((time.time() - disk_start) * 1000), pct))
        except _MidCycleSessionLost:
            results.append((DISK_CHECK_NAME, "unknown", None, 0))
        except Exception as e:
            results.append((DISK_CHECK_NAME, "warning", f"disk usage unknown: {e}",
                            int((time.time() - disk_start) * 1000)))

    services = server_cfg.get("services", [])
    for entry in services:
        svc, check = resolve_service(entry)
        svc_start = time.time()
        try:
            ctype = check["type"]
            if ctype == "systemctl":
                output = _exec_check_cmd(f"systemctl is-active {check['unit']} 2>/dev/null")
                svc_elapsed = int((time.time() - svc_start) * 1000)
                if output == "active":
                    status, error = "ok", None
                elif output in ("inactive", "dead"):
                    status, error = "inactive", None
                elif output in ("activating", "deactivating"):
                    status, error = "warning", f"Service is {output}"
                else:
                    status, error = "fail", f"Service: {output or 'unknown'}"
            elif ctype == "port":
                output = _exec_check_cmd(build_check_command(check))
                svc_elapsed = int((time.time() - svc_start) * 1000)
                status, error = ("ok", None) if output == "listening" else ("fail", f"Port {check['port']} not listening")
            elif ctype == "docker":
                output = _exec_check_cmd(build_check_command(check))
                svc_elapsed = int((time.time() - svc_start) * 1000)
                status, error = ("ok", None) if output.startswith("Up") else ("fail", f"Container: {output or 'not found'}")
            elif ctype in ("interface", "wireguard"):
                output = _exec_check_cmd(build_check_command(check))
                svc_elapsed = int((time.time() - svc_start) * 1000)
                iface = check.get("iface", "wg0" if ctype == "wireguard" else "")
                if "UP" in output:
                    status, error = "ok", None
                elif output:
                    status, error = "inactive", None
                else:
                    status, error = "fail", f"{iface} not found"
            elif ctype == "http":
                output = _exec_check_cmd(build_check_command(check))
                svc_elapsed = int((time.time() - svc_start) * 1000)
                expect_code = str(check.get("expect_code", 200))
                status, error = ("ok", None) if output == expect_code else ("fail", f"HTTP {output} (expected {expect_code})")
            else:
                svc_elapsed = int((time.time() - svc_start) * 1000)
                status, error = "fail", f"Unknown check type: {ctype}"
            results.append((svc, status, error, svc_elapsed))
        except _MidCycleSessionLost:
            results.append((svc, "unknown", None, 0))
        except Exception as e:
            svc_elapsed = int((time.time() - svc_start) * 1000)
            results.append((svc, "fail", str(e), svc_elapsed))

    # Custom health checks
    custom_checks = server_cfg.get("custom_checks", [])
    for check in custom_checks:
        name = check.get("name", "custom")
        command = check.get("command", "echo 0")
        expect = check.get("expect", "> 0")
        warn_if = check.get("warn_if")
        description = check.get("description", "")
        # One transient miss must not turn the row red: a check that names
        # `retry_delay` is asked again after that many seconds before the
        # verdict stands (MAC tun6-hitro-bridge dropped once a day and came
        # back on its own — the next cycle was already green).
        retry_delay = float(check.get("retry_delay") or 0)
        attempts = 2 if retry_delay > 0 else 1
        svc_start = time.time()
        try:
            last_exc = None
            passed = False
            output = ""
            val = 0
            output_is_int = False
            for attempt in range(attempts):
                if attempt:
                    time.sleep(retry_delay)
                try:
                    output = _exec_check_cmd(command, timeout=10)
                    last_exc = None
                except _MidCycleSessionLost:
                    raise
                except Exception as e:
                    last_exc = e
                    continue

                try:
                    output_is_int = output.lstrip("-").isdigit()
                    val = int(output) if output_is_int else 0
                except (ValueError, TypeError, AttributeError):
                    val = 0
                    output_is_int = False

                passed = _eval_expect(expect, val, output) if output_is_int else bool(output)
                if passed:
                    break
            if last_exc is not None:
                raise last_exc
            svc_elapsed = int((time.time() - svc_start) * 1000)

            if passed:
                status, error = "ok", None
            else:
                severity = check.get("severity", "warning")
                # warn_if downgrades a fail to a warning when the value is
                # within tolerable bounds (e.g. small packet loss).
                if warn_if and output_is_int and _eval_expect(warn_if, val, output):
                    status = "warning"
                else:
                    status = "fail" if severity == "critical" else "warning"
                error = f"{description}: got '{output}' (expected {expect})"

            results.append((name, status, error, svc_elapsed, val if output_is_int else None))
        except _MidCycleSessionLost:
            results.append((name, "unknown", None, 0))
        except Exception as e:
            svc_elapsed = int((time.time() - svc_start) * 1000)
            severity = check.get("severity", "warning")
            fail_status = "fail" if severity == "critical" else "warning"
            results.append((name, fail_status, f"{description}: {e}", svc_elapsed))

    _close_ssh_client(client)
    return results


# --- Incident Management ---


def update_incidents(conn, server, service, status, timestamp, error=None):
    """Track incidents: open on fail, close on recovery. Inactive is not an incident.

    "off" (node switched off, see switched_off_ok) never opens an incident and
    closes an open one, returning "switched_off" rather than "resolved" so the
    caller sends no "recovered" alert: the node did not recover, it went away
    as expected.
    """
    # Check for open incident
    row = conn.execute(
        "SELECT id, suppressed_until FROM incidents WHERE server=? AND service=? AND resolved_at IS NULL",
        (server, service),
    ).fetchone()

    # Only "fail" opens incidents; "inactive", "warning", "unknown" do not
    if status in ("unknown",):
        return None  # Can't determine status, skip
    if status == "fail" and not row:
        # Check if there's a suppression (resolved incident with suppressed_until in future)
        suppressed = conn.execute(
            "SELECT suppressed_until FROM incidents WHERE server=? AND service=? "
            "AND suppressed_until IS NOT NULL AND suppressed_until > ? "
            "ORDER BY id DESC LIMIT 1",
            (server, service, timestamp),
        ).fetchone()
        if suppressed:
            return None  # Suppressed, don't reopen

        conn.execute(
            "INSERT INTO incidents (server, service, started_at, error_msg) VALUES (?, ?, ?, ?)",
            (server, service, timestamp, error),
        )
        return "opened"
    elif status == "fail" and row:
        # Update error message on existing incident
        conn.execute(
            "UPDATE incidents SET error_msg=? WHERE id=?",
            (error, row["id"]),
        )
        return None
    elif status == "off" and row:
        conn.execute(
            "UPDATE incidents SET resolved_at=? WHERE id=?",
            (timestamp, row["id"]),
        )
        return "switched_off"
    elif status in ("ok", "inactive", "warning") and row:
        # Resolve incident (service recovered or went inactive)
        conn.execute(
            "UPDATE incidents SET resolved_at=? WHERE id=?",
            (timestamp, row["id"]),
        )
        return "resolved"
    return None


def close_orphaned_incidents(conn, config, timestamp):
    """Close open incidents for servers or checks no longer in config.

    When a check is retired or moved to another node (e.g. wg0-peers moved
    from HITRO to MAC), check_server stops emitting rows for the old
    (server, service) pair. Without closing its open incident, the server
    tile turns green while Active Incidents keeps showing the removed check
    forever. Closing here sends no 'recovered' alert: the check was
    unconfigured, not recovered.
    """
    active_pairs = {
        (srv, svc)
        for srv, scfg in (config.get("servers") or {}).items()
        for svc in configured_services(scfg)
    }
    open_rows = conn.execute(
        "SELECT id, server, service FROM incidents WHERE resolved_at IS NULL"
    ).fetchall()
    closed = 0
    for row in open_rows:
        if (row["server"], row["service"]) not in active_pairs:
            conn.execute(
                "UPDATE incidents SET resolved_at=? WHERE id=?",
                (timestamp, row["id"]),
            )
            closed += 1
    return closed


# --- Telegram ---


def alerts_enabled(config, server_name):
    """Звонить ли о смене состояния этого узла.

    Рабочая станция выключается по воле владельца, и для неё «ssh не отвечает» —
    штатное состояние, а не событие. Инцидент при этом писать надо: Net View
    показывает историю, и по ней видно, когда машина была на связи. Звонок —
    нет: он превращает каждое выключение в тревогу, и через неделю на тревоги
    перестают смотреть вообще.

    Существующий `muted` эту задачу не решает: он гасит службу, а недоступность
    машины проявляется во всех её проверках сразу, начиная с `ssh`.
    """
    server = (config.get("servers") or {}).get(server_name) or {}
    return bool(server.get("alerts", True))


def send_telegram(config, message):
    """Send a Telegram notification."""
    token = config.get("telegram", {}).get("bot_token", "")
    chat_id = config.get("telegram", {}).get("chat_id", "")
    if not token or not chat_id:
        return

    try:
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        requests.post(url, json={
            "chat_id": chat_id,
            "text": message,
            "parse_mode": "HTML",
        }, timeout=5)
    except Exception as e:
        logger.error(f"Telegram send failed: {e}")


def format_downtime(started_at, resolved_at):
    """Format duration between two ISO timestamps."""
    start = datetime.fromisoformat(started_at)
    end = datetime.fromisoformat(resolved_at)
    delta = end - start
    total_seconds = int(delta.total_seconds())
    if total_seconds < 60:
        return f"{total_seconds}s"
    minutes = total_seconds // 60
    if minutes < 60:
        return f"{minutes}m"
    hours = minutes // 60
    remaining = minutes % 60
    return f"{hours}h {remaining}m"


# --- Check Cycle ---


def run_check_cycle():
    """Execute one full check cycle across all servers."""
    global _last_check_time, _next_check_time

    config = load_config()
    timestamp = datetime.now(timezone.utc).isoformat()
    _last_check_time = timestamp

    # Check all servers in parallel
    all_results = {}
    servers = config.get("servers", {})
    if servers:
        with ThreadPoolExecutor(max_workers=len(servers)) as pool:
            futures = {
                pool.submit(check_server, name, cfg, config): name
                for name, cfg in servers.items()
            }
            for future in as_completed(futures):
                name = futures[future]
                try:
                    all_results[name] = future.result()
                except Exception as e:
                    logger.error(f"Check thread error for {name}: {e}")
                    all_results[name] = [("ssh", "fail", str(e), 0)]

    conn = get_db()
    migrate_direct_v4_checks(conn, config)

    for server_name, results in all_results.items():
        for service, status, error, response_ms, *extra in results:
            value = extra[0] if extra else None
            # Store check result
            try:
                conn.execute(
                    "INSERT OR REPLACE INTO checks (timestamp, server, service, status, response_time_ms, error_msg, value) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (timestamp, server_name, service, status, response_ms, error, value),
                )
            except Exception as e:
                logger.error(f"DB insert error: {e}")

            # Update incidents and send alerts
            change = update_incidents(conn, server_name, service, status, timestamp, error)
            notify = alerts_enabled(config, server_name)
            if change == "opened" and notify:
                msg = (
                    f"\U0001f534 <b>{server_name}</b>: {service} <b>DOWN</b>\n"
                    f"Error: {error or 'unknown'}\n"
                    f"Time: {timestamp[:19]}"
                )
                send_telegram(config, msg)
            elif change == "resolved" and notify:
                # Get incident for downtime calculation
                incident = conn.execute(
                    "SELECT started_at FROM incidents WHERE server=? AND service=? AND resolved_at=? ORDER BY id DESC LIMIT 1",
                    (server_name, service, timestamp),
                ).fetchone()
                downtime = ""
                if incident:
                    downtime = f"\nDowntime: {format_downtime(incident['started_at'], timestamp)}"
                msg = (
                    f"\U0001f7e2 <b>{server_name}</b>: {service} <b>recovered</b>"
                    f"{downtime}"
                )
                send_telegram(config, msg)

    close_orphaned_incidents(conn, config, timestamp)
    conn.commit()

    # Prune old data. The status cache is not invalidated here: it is
    # refreshed below, in this thread, so a request never computes the 24h
    # block on its own path.
    retention = config.get("retention_days", 90)
    prune_old_checks(retention, invalidate=False)

    conn.close()

    # Set next check time after the current cycle completes so the frontend
    # countdown reflects when the *next* cycle will actually start.
    interval = config.get("check_interval", 300)
    _next_check_time = (
        datetime.now(timezone.utc) + timedelta(seconds=interval)
    ).isoformat()

    logger.info(f"Check cycle completed at {timestamp}")

    # Refresh the status block here, in the scheduler thread, instead of
    # leaving it to the next HTTP request: after a cycle a probe paid the
    # full 24h fold under host load and timed out at 25 s (31.12.2026).
    # While the new block is computed, requests keep receiving the previous
    # one (a few minutes older; last_check/next_check stay live).
    try:
        refresh_status_cache(load_config())
    except Exception as e:
        logger.error(f"Status cache refresh failed: {e}")


# --- Background Scheduler ---


def _scheduler_loop():
    """Runs check cycles in a background thread."""
    while True:
        try:
            run_check_cycle()
        except Exception as e:
            logger.error(f"Check cycle error: {e}")

        config = load_config()
        interval = config.get("check_interval", 300)
        time.sleep(interval)


def start_scheduler():
    """Start the background monitoring thread."""
    global _scheduler_started
    with _lock:
        if _scheduler_started:
            return
        _scheduler_started = True

    t = threading.Thread(target=_scheduler_loop, daemon=True, name="monitor-scheduler")
    t.start()
    logger.info("Monitoring scheduler started")


# --- Timeline computation ---
#
# Single source of truth for "how bad was service X over the last N hours".
# Both the per-server uptime bar and the per-service dot/strip feed off the
# same intervals → same hourly buckets → same severity numbers → same color
# scale on the frontend. No second metric, no second formula.


def _severity_curve(bad_seconds_per_hour):
    """Map bad-seconds-in-an-hour (0..3600) to severity (0..1) with a non-
    linear ramp: brief blips stay near green, sustained downtime escalates."""
    x = min(1.0, bad_seconds_per_hour / 3600.0)
    return (x * 2.0) ** 2 / 2.0 if x <= 0.5 else x


def _build_intervals(svc_rows, now_utc):
    """Convert one service's check rows (ASC) into a list of bad-run intervals.

    Each interval covers a contiguous span where status was in {fail, warning}.
    Open runs (no subsequent good check in the window) end at now_utc and
    carry resolved_at=None so the frontend can show "still ongoing".
    """
    intervals = []
    i = 0
    while i < len(svc_rows):
        if svc_rows[i]["status"] not in ("fail", "warning"):
            i += 1
            continue
        run_start_iso = svc_rows[i]["timestamp"]
        run_err = svc_rows[i]["error_msg"]
        run_has_fail = svc_rows[i]["status"] == "fail"
        j = i
        while j < len(svc_rows) and svc_rows[j]["status"] in ("fail", "warning"):
            if svc_rows[j]["error_msg"]:
                run_err = svc_rows[j]["error_msg"]
            if svc_rows[j]["status"] == "fail":
                run_has_fail = True
            j += 1
        if j < len(svc_rows):
            run_end_iso = svc_rows[j]["timestamp"]
            ongoing = False
        else:
            run_end_iso = None  # still bad as of last known check
            ongoing = True
        intervals.append({
            "started_at": run_start_iso,
            "resolved_at": run_end_iso,
            "ongoing": ongoing,
            "start_dt": datetime.fromisoformat(run_start_iso),
            "end_dt": now_utc if ongoing else datetime.fromisoformat(run_end_iso),
            "err": run_err,
            "severity": "fail" if run_has_fail else "warning",
        })
        i = j + 1
    return intervals


def _bucket_intervals(intervals, hour_start, hour_end):
    """Union-merge intervals against [hour_start, hour_end), return bad_seconds."""
    clipped = []
    for iv in intervals:
        s = max(iv["start_dt"], hour_start)
        e = min(iv["end_dt"], hour_end)
        if e > s:
            clipped.append((s, e))
    clipped.sort()
    bad = 0.0
    merged_end = None
    for s, e in clipped:
        if merged_end is not None and s <= merged_end:
            if e > merged_end:
                bad += (e - merged_end).total_seconds()
                merged_end = e
        else:
            bad += (e - s).total_seconds()
            merged_end = e
    return bad


def _split_check_timestamps(rows):
    """Split check rows into (real, off) timestamp lists for _hourly_timeline."""
    real, off = [], []
    for r in rows:
        (off if r["status"] == "off" else real).append(datetime.fromisoformat(r["timestamp"]))
    return real, off


def _hourly_timeline(intervals_by_service, check_timestamps, now_utc, hours=24,
                     off_timestamps=()):
    """Build N hourly buckets from per-service intervals.

    intervals_by_service: dict {service: [interval, ...]} (output of
      _build_intervals per service). For server-wide timeline pass every
      service; for per-service timeline pass a single-entry dict.
    check_timestamps: list of datetime — used only to decide "empty" buckets
      (no checks happened that hour). Excludes "off" checks.
    off_timestamps: list of datetime of "off" checks (node switched off, see
      switched_off_ok). An hour with only these and no incident run is
      "off" — a neutral state, not an outage. In a mixed hour the real
      checks decide, so "off" never makes an hour look better or worse.
    """
    cur_hour_start = now_utc.replace(minute=0, second=0, microsecond=0)

    def mark(timestamps):
        # Pre-bucket timestamps by calendar hour [hour_start, hour_end) to
        # match the loop below. Using rolling (now_utc - ts) / 3600 would put a
        # check from 10:35 into the 11:00..12:00 bucket at now_utc=11:25 and
        # paint an all-"off" hour green ("ok").
        flags = [False] * hours
        for ts in timestamps:
            ts_hour_start = ts.replace(minute=0, second=0, microsecond=0)
            h = int(round((cur_hour_start - ts_hour_start).total_seconds() / 3600.0))
            if 0 <= h < hours:
                flags[hours - 1 - h] = True
        return flags

    has_check = mark(check_timestamps)
    has_off = mark(off_timestamps)

    timeline = []
    for h in range(hours - 1, -1, -1):
        hour_start = (now_utc - timedelta(hours=h)).replace(
            minute=0, second=0, microsecond=0
        )
        hour_end = hour_start + timedelta(hours=1)
        idx = hours - 1 - h

        # incidents (runs) intersecting this hour, per service
        incident_runs = []
        all_intervals_for_hour = []
        for svc, ivs in intervals_by_service.items():
            for iv in ivs:
                if iv["end_dt"] <= hour_start or iv["start_dt"] >= hour_end:
                    continue
                all_intervals_for_hour.append(iv)
                downtime = (
                    format_downtime(iv["started_at"], iv["resolved_at"])
                    if iv["resolved_at"] else None
                )
                incident_runs.append({
                    "svc": svc,
                    "started_at": iv["started_at"],
                    "resolved_at": iv["resolved_at"],
                    "downtime": downtime,
                    "err": iv["err"],
                    "severity": iv["severity"],
                })
        incident_runs.sort(key=lambda x: x["started_at"])

        if not has_check[idx] and not incident_runs:
            timeline.append({
                "hour": hour_start.isoformat(),
                "status": "off" if has_off[idx] else "empty",
                "severity": 0.0,
                "incidents": 0,
                "bad_seconds": 0,
            })
            continue

        bad_seconds = _bucket_intervals(all_intervals_for_hour, hour_start, hour_end)
        severity = _severity_curve(bad_seconds) if bad_seconds > 0 else 0.0
        # Worst status in the hour (13.11.2026): an hour of warnings only (e.g.
        # `direct` on a node reached through a jump) is not an outage and must
        # not take the red-to-brown failure scale.
        worst = ("fail" if any(iv["severity"] == "fail" for iv in all_intervals_for_hour)
                 else "warning")
        if severity == 0.0:
            bucket_status = "ok"
        elif severity >= 1.0 and worst == "fail":
            bucket_status = "fail"
        else:
            bucket_status = "warning"

        entry = {
            "hour": hour_start.isoformat(),
            "status": bucket_status,
            "severity": severity,
            "incidents": len(incident_runs),
            "bad_seconds": int(bad_seconds),
        }
        if severity > 0:
            entry["worst"] = worst
        if incident_runs:
            entry["failed"] = incident_runs
        timeline.append(entry)

    return timeline


def migrate_direct_v4_checks(conn, config):
    """Rename legacy `direct` check rows to `direct-v4` for dual-stack servers."""
    dual_stack = [
        name for name, srv in ((config or {}).get("servers") or {}).items()
        if isinstance(srv, dict) and (srv.get("ipv6") or "").strip()
    ]
    if not dual_stack:
        return
    placeholders = ",".join("?" for _ in dual_stack)
    has_legacy = conn.execute(
        f"SELECT 1 FROM checks WHERE service='direct' AND server IN ({placeholders}) LIMIT 1",
        dual_stack,
    ).fetchone()
    if not has_legacy:
        return
    conn.execute(
        f"UPDATE OR IGNORE checks SET service='direct-v4' "
        f"WHERE service='direct' AND server IN ({placeholders})",
        dual_stack,
    )
    conn.execute(
        f"DELETE FROM checks WHERE service='direct' AND server IN ({placeholders})",
        dual_stack,
    )
    conn.commit()
    invalidate_status_cache()


def invalidate_status_cache():
    """Drop the cached /api/monitoring/status `servers` block.

    For purges, mutes and manual history deletes; the scheduled check cycle
    uses refresh_status_cache instead so the block is never missing for a
    request. Config rewrites invalidate by themselves through the config
    hash in the key.
    """
    global _status_generation
    with _STATUS_CACHE_LOCK:
        _status_generation += 1
        _status_cache["key"] = None
        _status_cache["servers"] = None


def refresh_status_cache(config):
    """Recompute the `servers` block and publish it atomically.

    Runs in the scheduler thread right after a check cycle. The compute
    happens outside the cache lock and without clearing the previous block:
    a request that arrives meanwhile keeps being served the previous block
    instead of blocking on the lock or recomputing under load.
    """
    global _status_generation
    servers = _compute_status_servers(config)
    with _STATUS_CACHE_LOCK:
        _status_generation += 1
        _status_cache["key"] = _status_cache_key(config)
        _status_cache["servers"] = servers


def _status_cache_key(config):
    """Cache key: data generation, database file and config content.

    DB_PATH is part of the key so tests pointing at their own tmp database
    never read another database's cached block.
    """
    config_hash = hashlib.sha256(
        json.dumps(config, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
    return (_status_generation, str(DB_PATH), config_hash)


# --- API Routes ---


@monitoring_bp.route("/api/monitoring/status")
def monitoring_status():
    """Current status of all servers and services.

    One SQL per server for the 24h window (replaces N+1 from earlier). All
    aggregates (current status, severity_24h, server timeline) are computed
    in Python from a single result set and cached until the next write;
    last_check/next_check are always read live.
    """
    config = load_config()
    with _STATUS_CACHE_LOCK:
        if _status_cache["key"] != _status_cache_key(config):
            servers = _compute_status_servers(config)
            # Re-key after the compute: a legacy `direct` migration inside it
            # bumps the generation while this (reentrant) lock is held.
            _status_cache["key"] = _status_cache_key(config)
            _status_cache["servers"] = servers
        else:
            servers = _status_cache["servers"]

    return jsonify({
        "servers": servers,
        "last_check": _last_check_time,
        "next_check": _next_check_time,
    })


def _compute_status_servers(config):
    """Compute the `servers` block of the status payload from the database."""
    conn = get_db()
    migrate_direct_v4_checks(conn, config)
    now_utc = datetime.now(timezone.utc)
    day_cutoff = (now_utc - timedelta(hours=24)).isoformat()
    month_cutoff = (now_utc - timedelta(days=30)).isoformat()

    servers = {}
    for server_name, server_cfg in config.get("servers", {}).items():
        all_services = configured_services(server_cfg)

        # One SQL: every check this server saw in the 24h window, ASC.
        rows_24h = conn.execute(
            "SELECT timestamp, service, status, response_time_ms, error_msg, value "
            "FROM checks WHERE server=? AND timestamp > ? ORDER BY timestamp ASC",
            (server_name, day_cutoff),
        ).fetchall()
        by_service = {}
        for r in rows_24h:
            by_service.setdefault(r["service"], []).append(dict(r))

        services_status = {}
        intervals_by_service = {}
        max_response_ms = 0
        has_fail = False
        has_warning = False
        last_check_iso = None
        for svc in all_services:
            svc_rows = by_service.get(svc, [])
            if svc_rows:
                last = svc_rows[-1]
                services_status[svc] = {
                    "status": last["status"],
                    "response_time_ms": last["response_time_ms"],
                    "error": last["error_msg"],
                    "value": last["value"],
                }
                if last["status"] == "fail":
                    has_fail = True
                elif last["status"] == "warning":
                    has_warning = True
                if last["response_time_ms"] and last["response_time_ms"] > max_response_ms:
                    max_response_ms = last["response_time_ms"]
                if not last_check_iso or last["timestamp"] > last_check_iso:
                    last_check_iso = last["timestamp"]
            else:
                services_status[svc] = {"status": "unknown"}

            # 24h aggregate health: severity averaged across 24 hourly buckets
            # using the same interval-merging machinery as the server-wide
            # uptime bar. Means the dot color and the timeline cells share
            # exactly one metric — no divergence between them.
            intervals = _build_intervals(svc_rows, now_utc)
            intervals_by_service[svc] = intervals
            svc_check_ts, svc_off_ts = _split_check_timestamps(svc_rows)
            svc_timeline = _hourly_timeline(
                {svc: intervals}, svc_check_ts, now_utc, hours=24,
                off_timestamps=svc_off_ts,
            )
            bad_seconds_24h = sum(b["bad_seconds"] for b in svc_timeline)
            severity_24h = sum(b["severity"] for b in svc_timeline) / len(svc_timeline)
            if svc_rows:
                services_status[svc]["bad_seconds_24h"] = int(bad_seconds_24h)
                services_status[svc]["severity_24h"] = round(severity_24h, 4)
                services_status[svc]["checks_24h"] = len(svc_rows)
                if severity_24h > 0:
                    services_status[svc]["worst_24h"] = (
                        "fail" if any(b.get("worst") == "fail" for b in svc_timeline)
                        else "warning"
                    )

        # Server-wide 24h uptime bar: same machinery, but with intervals from
        # every service in the dict — bad seconds from any service count once.
        server_check_ts, server_off_ts = _split_check_timestamps(rows_24h)
        uptime_timeline = _hourly_timeline(
            intervals_by_service, server_check_ts, now_utc, hours=24,
            off_timestamps=server_off_ts,
        )

        # 30d uptime across ALL services — two cheap COUNT() aggregates.
        # Warnings are excluded from both numerator and denominator (only
        # ok/fail count), so transient degradations (packet-loss, tx-drops)
        # don't penalise the score — only hard service failures do. "off"
        # (node switched off) is excluded the same way: it is not downtime.
        total = conn.execute(
            "SELECT COUNT(*) as cnt FROM checks WHERE server=? "
            "AND status IN ('ok','fail') AND timestamp > ?",
            (server_name, month_cutoff),
        ).fetchone()["cnt"]
        ok_count = conn.execute(
            "SELECT COUNT(*) as cnt FROM checks WHERE server=? "
            "AND status='ok' AND timestamp > ?",
            (server_name, month_cutoff),
        ).fetchone()["cnt"]
        uptime = round((ok_count / total * 100), 1) if total > 0 else 100

        # A switched-off node is "off" as a whole: its last service states
        # are moot until it answers again.
        if services_status.get("ssh", {}).get("status") == "off":
            srv_status = "off"
        elif has_fail:
            srv_status = "fail"
        elif has_warning:
            srv_status = "warning"
        else:
            srv_status = "ok"

        srv_entry = {
            "status": srv_status,
            "last_check": last_check_iso,
            "response_time_ms": max_response_ms,
            "services": services_status,
            "uptime_30d": uptime,
            "uptime_checks": total,
            "uptime_ok": ok_count,
            "uptime_timeline": uptime_timeline,
            "host": server_cfg["host"],
            # Whether a state change here is worth ringing about. Consumers
            # outside the app (the devops session-alerts checker) need it: a
            # workstation with alerts:false must not page anyone, and only
            # this flag distinguishes it from a genuine failure.
            "alerts": alerts_enabled(config, server_name),
        }
        ipv6_val = (server_cfg.get("ipv6") or "").strip()
        if ipv6_val:
            srv_entry["ipv6"] = ipv6_val
        servers[server_name] = srv_entry

    conn.close()
    return servers


@monitoring_bp.route("/api/monitoring/incidents")
def monitoring_incidents():
    """Incidents grouped by server: active + resolved history under same server card."""
    limit = request.args.get("limit", 30, type=int)
    conn = get_db()
    try:
        if close_orphaned_incidents(conn, load_config(), datetime.now(timezone.utc).isoformat()):
            conn.commit()
    except Exception:
        pass

    # Get active incidents
    active_rows = conn.execute(
        "SELECT * FROM incidents WHERE resolved_at IS NULL ORDER BY started_at DESC LIMIT ?",
        (limit,),
    ).fetchall()

    # Group by server
    server_incidents = {}
    seen_servers = set()

    for r in active_rows:
        srv = r["server"]
        seen_servers.add(srv)
        if srv not in server_incidents:
            server_incidents[srv] = {"server": srv, "active": [], "resolved": []}

        error = r["error_msg"]
        if not error:
            check_row = conn.execute(
                "SELECT error_msg FROM checks WHERE server=? AND service=? AND status='fail' ORDER BY timestamp DESC LIMIT 1",
                (r["server"], r["service"]),
            ).fetchone()
            error = check_row["error_msg"] if check_row and check_row["error_msg"] else "Service check failed"

        server_incidents[srv]["active"].append({
            "id": r["id"],
            "service": r["service"],
            "started_at": r["started_at"],
            "error": error,
            "duration": format_downtime(r["started_at"], datetime.now(timezone.utc).isoformat()),
        })

    # Get recently resolved — attach to same server group
    resolved_rows = conn.execute(
        "SELECT * FROM incidents WHERE resolved_at IS NOT NULL ORDER BY resolved_at DESC LIMIT ?",
        (limit,),
    ).fetchall()

    for r in resolved_rows:
        srv = r["server"]
        if srv not in server_incidents:
            server_incidents[srv] = {"server": srv, "active": [], "resolved": []}
        server_incidents[srv]["resolved"].append({
            "id": r["id"],
            "service": r["service"],
            "started_at": r["started_at"],
            "resolved_at": r["resolved_at"],
            "downtime": format_downtime(r["started_at"], r["resolved_at"]),
            "error": r["error_msg"],
        })

    # Convert to list, servers with active incidents first
    incidents = sorted(
        server_incidents.values(),
        key=lambda x: (0 if x["active"] else 1, x["server"]),
    )

    conn.close()
    return jsonify({"incidents": incidents})


@monitoring_bp.route("/api/monitoring/uptime")
def monitoring_uptime():
    """Uptime percentages per server over N days."""
    days = request.args.get("days", 30, type=int)
    config = load_config()
    conn = get_db()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()

    result = {}
    for server_name in config.get("servers", {}):
        total = conn.execute(
            # "off" (node switched off) is not downtime: out of the denominator.
            "SELECT COUNT(*) as cnt FROM checks WHERE server=? AND service='ssh' "
            "AND status != 'off' AND timestamp > ?",
            (server_name, cutoff),
        ).fetchone()["cnt"]
        ok_count = conn.execute(
            "SELECT COUNT(*) as cnt FROM checks WHERE server=? AND service='ssh' AND status='ok' AND timestamp > ?",
            (server_name, cutoff),
        ).fetchone()["cnt"]
        result[server_name] = round((ok_count / total * 100), 1) if total > 0 else 0

    conn.close()
    return jsonify({"days": days, "uptime": result})


@monitoring_bp.route("/api/monitoring/check", methods=["POST"])
def monitoring_check_now():
    """Trigger an immediate check cycle."""
    threading.Thread(target=run_check_cycle, daemon=True).start()
    return jsonify({"status": "started", "message": "Check cycle triggered"})


@monitoring_bp.route("/api/monitoring/resolve", methods=["POST"])
def monitoring_resolve():
    """Manually resolve an open incident."""
    data = request.json or {}
    server = data.get("server")
    service = data.get("service")
    if not server or not service:
        return jsonify({"error": "server and service required"}), 400

    timestamp = datetime.now(timezone.utc).isoformat()
    conn = get_db()
    row = conn.execute(
        "SELECT id, started_at FROM incidents WHERE server=? AND service=? AND resolved_at IS NULL",
        (server, service),
    ).fetchone()

    if not row:
        conn.close()
        return jsonify({"status": "noop", "message": "No open incident found"})

    # Suppress for 1 hour so next check cycle won't reopen
    suppress_until = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    conn.execute(
        "UPDATE incidents SET resolved_at=?, suppressed_until=? WHERE id=?",
        (timestamp, suppress_until, row["id"]),
    )
    conn.commit()
    conn.close()

    downtime = format_downtime(row["started_at"], timestamp)
    logger.info(f"Manually resolved {server}/{service} (downtime: {downtime}, suppressed 1h)")
    return jsonify({"status": "resolved", "downtime": downtime})


@monitoring_bp.route("/api/monitoring/dismiss", methods=["POST"])
def monitoring_dismiss():
    """Dismiss (delete) a resolved incident or all resolved incidents."""
    data = request.json or {}
    incident_id = data.get("id")

    conn = get_db()
    if incident_id:
        conn.execute("DELETE FROM incidents WHERE id=? AND resolved_at IS NOT NULL", (incident_id,))
    else:
        # Dismiss all resolved
        conn.execute("DELETE FROM incidents WHERE resolved_at IS NOT NULL")
    conn.commit()
    conn.close()
    return jsonify({"status": "ok"})


@monitoring_bp.route("/api/monitoring/purge", methods=["POST"])
def monitoring_purge():
    """Purge all check history and incidents. Fresh start."""
    conn = get_db()
    conn.execute("DELETE FROM checks")
    conn.execute("DELETE FROM incidents")
    conn.commit()
    conn.close()
    invalidate_status_cache()
    logger.info("Monitoring data purged")
    return jsonify({"status": "purged"})


@monitoring_bp.route("/api/monitoring/mute", methods=["POST"])
def monitoring_mute():
    """Mute a service — move it from services to muted list in config."""
    data = request.json or {}
    server = data.get("server")
    service = data.get("service")
    if not server or not service:
        return jsonify({"error": "server and service required"}), 400

    config = load_config()
    srv = config.get("servers", {}).get(server)
    if not srv:
        return jsonify({"error": f"Server {server} not found"}), 404

    muted_entry = None
    if service == DISK_CHECK_NAME and disk_check_enabled(srv):
        # The disk row is built in, not a service entry: muting it means
        # switching the built-in check off for this node. The name still goes
        # into `muted` so the Muted panel lists it and can restore it.
        srv["disk_check"] = False
        muted_entry = DISK_CHECK_NAME
    else:
        names = service_names(srv.get("services", []))
        if service not in names:
            return jsonify({"status": "noop", "message": f"{service} not in {server} services"})
        muted_entry = next((s for s in srv.get("services", [])
                            if resolve_service(s)[0] == service), service)
        srv["services"] = [s for s in srv.get("services", [])
                           if resolve_service(s)[0] != service]
    srv["muted"] = srv.get("muted", []) + [muted_entry]

    # Resolve incidents and clean up check history for this service
    timestamp = datetime.now(timezone.utc).isoformat()
    conn = get_db()
    conn.execute(
        "UPDATE incidents SET resolved_at=? WHERE server=? AND service=? AND resolved_at IS NULL",
        (timestamp, server, service),
    )
    conn.execute(
        "DELETE FROM checks WHERE server=? AND service=?",
        (server, service),
    )
    conn.execute(
        "DELETE FROM incidents WHERE server=? AND service=?",
        (server, service),
    )
    conn.commit()
    conn.close()
    invalidate_status_cache()

    # Save config
    with open(CONFIG_PATH, "w") as f:
        json.dump(config, f, indent=2)

    logger.info(f"Muted {server}/{service} — history purged")
    return jsonify({"status": "muted", "message": f"{service} removed from {server}"})


@monitoring_bp.route("/api/monitoring/unmute", methods=["POST"])
def monitoring_unmute():
    """Unmute a service — move it back from muted to services."""
    data = request.json or {}
    server = data.get("server")
    service = data.get("service")
    if not server or not service:
        return jsonify({"error": "server and service required"}), 400

    config = load_config()
    srv = config.get("servers", {}).get(server)
    if not srv:
        return jsonify({"error": f"Server {server} not found"}), 404

    muted = srv.get("muted", [])
    if service not in service_names(muted):
        return jsonify({"status": "noop", "message": f"{service} not muted on {server}"})
    entry = next((s for s in muted if resolve_service(s)[0] == service), service)
    srv["muted"] = [s for s in muted if resolve_service(s)[0] != service]
    if service == DISK_CHECK_NAME and not isinstance(entry, dict):
        # The built-in disk row has no service entry to move back — dropping
        # the override is what turns it on again.
        srv.pop("disk_check", None)
    else:
        srv["services"] = srv.get("services", []) + [entry]

    with open(CONFIG_PATH, "w") as f:
        json.dump(config, f, indent=2)

    logger.info(f"Unmuted {server}/{service}")
    return jsonify({"status": "unmuted", "message": f"{service} restored on {server}"})


@monitoring_bp.route("/api/monitoring/muted")
def monitoring_muted_list():
    """List all muted services across servers."""
    config = load_config()
    muted = {}
    for server_name, server_cfg in config.get("servers", {}).items():
        m = server_cfg.get("muted", [])
        if m:
            muted[server_name] = m
    return jsonify({"muted": muted})


@monitoring_bp.route("/api/monitoring/history")
def monitoring_history():
    """Check history for a server, optionally filtered by service.

    When service= is given, also returns a precomputed hourly timeline
    (24 buckets by default) so the frontend never has to bucket locally —
    the bar matches the server-wide bar visually because both come from the
    same _hourly_timeline() machinery.
    """
    server = request.args.get("server")
    service = request.args.get("service")
    hours = request.args.get("hours", 24, type=int)
    if not server:
        return jsonify({"error": "server parameter required"}), 400

    now_utc = datetime.now(timezone.utc)
    cutoff = (now_utc - timedelta(hours=hours)).isoformat()
    conn = get_db()

    timeline = None
    if service:
        # ASC for interval building, then we'll DESC the response copy.
        asc_rows = conn.execute(
            "SELECT timestamp, service, status, response_time_ms, error_msg, value "
            "FROM checks WHERE server=? AND service=? AND timestamp > ? "
            "ORDER BY timestamp ASC",
            (server, service, cutoff),
        ).fetchall()
        svc_rows = [dict(r) for r in asc_rows]
        intervals = _build_intervals(svc_rows, now_utc)
        check_ts, off_ts = _split_check_timestamps(svc_rows)
        timeline = _hourly_timeline(
            {service: intervals}, check_ts, now_utc, hours=hours,
            off_timestamps=off_ts,
        )
        rows_desc = list(reversed(svc_rows))
    else:
        rows = conn.execute(
            "SELECT timestamp, service, status, response_time_ms, error_msg, value FROM checks "
            "WHERE server=? AND timestamp > ? ORDER BY timestamp DESC",
            (server, cutoff),
        ).fetchall()
        rows_desc = [dict(r) for r in rows]
    conn.close()

    resp = {
        "server": server,
        "service": service,
        "hours": hours,
        "checks": rows_desc,
    }
    if timeline is not None:
        resp["timeline"] = timeline
    return jsonify(resp)
