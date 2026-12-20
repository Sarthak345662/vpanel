"""Pinggy tunnels for VPS SSH access (Termius / PuTTY / any ssh client).

A VPS on a node without a reachable public IP (NAT, CGNAT, provider firewall)
cannot be reached with ``ssh root@NODE_IP -p PORT``.  Pinggy gives that port a
public ``host:port`` pair instead, so the user connects exactly like with a
normal VPS:

    ssh root@xxxxx.a.free.pinggy.link -p 41234

How it works
------------
``ensure_tunnel(key, local_port)`` starts one supervised ``ssh -R0:...`` client
per key (the key is the VPS container name).  The supervisor loop re-connects
when pinggy drops the session (free tunnels are recycled periodically) and the
latest public address is always read back from the client's log, so callers
never keep a stale address.

Optional: set ``PINGGY_TOKEN`` (environment, /etc/omega-panel/omega.env or the
file ``/etc/omega-panel/pinggy-token``) to use a paid/persistent pinggy
account - the address then never changes.
"""
from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path

PINGGY_HOST = os.environ.get("PINGGY_HOST", "a.pinggy.io")
PINGGY_SSH_PORT = os.environ.get("PINGGY_SSH_PORT", "443")
STATE_DIR = Path(os.environ.get("OMEGA_PINGGY_DIR", "/var/lib/omega-panel/pinggy"))
TOKEN_FILE = Path(os.environ.get("OMEGA_PINGGY_TOKEN_FILE", "/etc/omega-panel/pinggy-token"))

_ADDR_RE = re.compile(r"(tcp|udp)://([A-Za-z0-9.\-]+):(\d{2,5})")
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
PINGGY_SUFFIXES = (".pinggy.link", ".pinggy.io", ".pinggy.online", ".pinggy.net")


class PinggyError(RuntimeError):
    pass


def is_pinggy_host(value: str) -> bool:
    host = str(value or "").strip().lower()
    return bool(host) and host.endswith(PINGGY_SUFFIXES)


def _safe_key(key: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(key or "")).strip("-.")
    if not cleaned:
        raise PinggyError("Tunnel name is empty")
    return cleaned[:80]


def _paths(key: str, proto: str = "tcp", local_port: int | None = None) -> dict:
    name = "%s.%s" % (_safe_key(key), proto)
    if local_port:
        name = "%s.%s.%d" % (_safe_key(key), proto, int(local_port))
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        base = STATE_DIR
    except OSError:
        base = Path("/tmp/omega-pinggy")
        base.mkdir(parents=True, exist_ok=True)
    return {"pid": base / (name + ".pid"), "log": base / (name + ".log"),
            "sh": base / (name + ".sh")}


def _token() -> str:
    env = os.environ.get("PINGGY_TOKEN", "").strip()
    if env:
        return env
    try:
        return TOKEN_FILE.read_text().strip()
    except OSError:
        return ""


def available() -> bool:
    return shutil.which("ssh") is not None


def _pid_alive(pid_file: Path) -> int:
    try:
        pid = int(pid_file.read_text().strip())
        os.kill(pid, 0)
        return pid
    except (OSError, ValueError):
        return 0


def current_address(key: str, proto: str = "tcp", local_port: int | None = None) -> tuple[str, int]:
    """Latest ``(host, port)`` the tunnel announced, or ``("", 0)``."""
    log = _paths(key, proto, local_port)["log"]
    try:
        text = _ANSI_RE.sub("", log.read_text(errors="ignore")[-20000:])
    except OSError:
        return "", 0
    found = None
    for match in _ADDR_RE.finditer(text):
        if match.group(1) == proto:
            found = match
    if not found:
        return "", 0
    return found.group(2), int(found.group(3))


def is_running(key: str, proto: str = "tcp", local_port: int | None = None) -> bool:
    return bool(_pid_alive(_paths(key, proto, local_port)["pid"]))


def stop_tunnel(key: str, proto: str = "tcp", local_port: int | None = None) -> None:
    paths = _paths(key, proto, local_port)
    pid = _pid_alive(paths["pid"])
    if pid:
        try:
            os.killpg(pid, signal.SIGTERM)
        except OSError:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
    for item in ("pid", "sh"):
        try:
            paths[item].unlink()
        except OSError:
            pass


def ensure_tunnel(key: str, local_port: int, proto: str = "tcp",
                  local_host: str = "127.0.0.1", wait: int = 40,
                  restart: bool = False) -> dict:
    """Start (or reuse) a tunnel for ``local_host:local_port``.

    Returns ``{"host", "port", "proto", "command"}``.  Raises PinggyError with a
    readable reason when the ssh client is missing or pinggy does not answer.
    """
    proto = "udp" if str(proto).lower() == "udp" else "tcp"
    local_port = int(local_port)
    if not 1 <= local_port <= 65535:
        raise PinggyError("Invalid local port")
    if not available():
        raise PinggyError("ssh client is missing on this host: apt-get install -y openssh-client")
    paths = _paths(key, proto, local_port if proto == "udp" or local_port else None)
    if restart:
        stop_tunnel(key, proto, local_port)
    elif _pid_alive(paths["pid"]):
        host, port = current_address(key, proto, local_port)
        if host and port:
            return _result(host, port, proto)
    user = ("%s+%s" % (_token(), proto)) if _token() else proto
    script = (
        "#!/bin/sh\n"
        "# Auto-generated by Vizion Panel: keeps one pinggy tunnel alive.\n"
        "while true; do\n"
        "  ssh -p %(sshport)s -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null "
        "-o ServerAliveInterval=20 -o ServerAliveCountMax=3 -o ExitOnForwardFailure=yes "
        "-o ConnectTimeout=20 -o BatchMode=yes -R0:%(lhost)s:%(lport)d "
        "%(user)s@%(host)s </dev/null >>%(log)s 2>&1\n"
        "  sleep 5\n"
        "done\n"
    ) % {"sshport": PINGGY_SSH_PORT, "lhost": local_host, "lport": local_port,
         "user": user, "host": PINGGY_HOST, "log": str(paths["log"])}
    paths["sh"].write_text(script)
    os.chmod(paths["sh"], 0o700)
    try:
        paths["log"].write_text("")
    except OSError:
        pass
    proc = subprocess.Popen(["/bin/sh", str(paths["sh"])], stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            start_new_session=True)
    paths["pid"].write_text(str(proc.pid))
    deadline = time.time() + max(5, int(wait))
    while time.time() < deadline:
        host, port = current_address(key, proto, local_port)
        if host and port:
            return _result(host, port, proto)
        if proc.poll() is not None:
            break
        time.sleep(1)
    detail = ""
    try:
        detail = " ".join(_ANSI_RE.sub("", paths["log"].read_text(errors="ignore")).split())[-240:]
    except OSError:
        pass
    raise PinggyError("Pinggy did not return an address in time" + (": " + detail if detail else
                      ". Check that this host can reach %s:%s" % (PINGGY_HOST, PINGGY_SSH_PORT)))


def _result(host: str, port: int, proto: str) -> dict:
    return {"host": host, "port": int(port), "proto": proto,
            "command": "ssh root@%s -p %d" % (host, port) if proto == "tcp" else "%s:%d" % (host, port)}
