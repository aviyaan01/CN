"""Whitelisted server-side network diagnostic tools for NetChat (Phase 10A).

Provides strict host validation, platform-specific whitelisted commands via
subprocess.Popen(..., shell=False) with a 30s hard timeout, per-token
concurrency/cooldown guards, and psutil interface/port inspection.
"""

import ipaddress
import platform
import re
import subprocess
import threading
import time
from typing import Any, Callable

import psutil

from app.config import TCP_PORT, WEB_PORT

_HOST_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
_TIMEOUT_SECONDS = 30.0
_COOLDOWN_SECONDS = 2.0

_token_lock = threading.Lock()
_running_tokens: set[str] = set()
_last_finished: dict[str, float] = {}


class ToolError(Exception):
    """Base error for network tool validation or execution limits."""


def validate_host(host: str) -> str:
    """Validate an IP address or hostname; reject flags and empty values."""
    clean = (host or "").strip()
    if not clean:
        raise ToolError("Host cannot be empty.")
    if clean.startswith("-"):
        raise ToolError("Invalid host: leading '-' is not allowed.")

    try:
        ipaddress.ip_address(clean)
        return clean
    except ValueError:
        pass

    if _HOST_RE.fullmatch(clean):
        return clean

    raise ToolError("Invalid hostname or IP address.")


def build_command(tool: str, host: str | None = None) -> tuple[list[str], list[str] | None]:
    """Return (primary_argv, fallback_argv) for a whitelisted diagnostic tool."""
    system = platform.system()
    t = (tool or "").strip().lower()

    if t == "ipconfig":
        if system == "Windows":
            return ["ipconfig", "/all"], None
        if system == "Darwin":
            return ["ifconfig"], None
        return ["ip", "addr"], ["ifconfig"]

    if t == "arp":
        if system == "Linux":
            return ["arp", "-a"], ["ip", "neigh"]
        return ["arp", "-a"], None

    if t == "routes":
        if system == "Windows":
            return ["route", "print"], None
        if system == "Darwin":
            return ["netstat", "-rn"], None
        return ["ip", "route"], ["netstat", "-rn"]

    if t == "ports":
        if system == "Windows":
            return ["netstat", "-an"], None
        if system == "Linux":
            return ["ss", "-tuln"], ["netstat", "-an"]
        return ["netstat", "-an"], None

    if t == "ping":
        target = validate_host(host or "")
        if system == "Windows":
            return ["ping", "-n", "4", target], None
        return ["ping", "-c", "4", target], None

    if t == "trace":
        target = validate_host(host or "")
        if system == "Windows":
            return ["tracert", "-d", "-h", "15", target], None
        return ["traceroute", "-n", "-m", "15", target], None

    raise ToolError(f"Unknown or non-whitelisted tool: {tool!r}")


def _acquire_token_slot(token: str) -> None:
    """Enforce one running command per admin token and a 2-second cooldown."""
    now = time.monotonic()
    with _token_lock:
        if token in _running_tokens:
            raise ToolError("Another command is already running. Wait for it to finish.")
        last = _last_finished.get(token)
        if last is not None and (now - last) < _COOLDOWN_SECONDS:
            wait = round(_COOLDOWN_SECONDS - (now - last), 1)
            raise ToolError(f"Cooldown active. Wait {wait}s before running another tool.")
        _running_tokens.add(token)


def _release_token_slot(token: str) -> None:
    """Release the per-token lock and record completion time for cooldown."""
    with _token_lock:
        _running_tokens.discard(token)
        _last_finished[token] = time.monotonic()


def run_streaming(
    tool: str,
    host: str | None,
    token: str,
    on_line: Callable[[str], None],
    on_done: Callable[[int], None],
) -> None:
    """Run a whitelisted tool with shell=False and stream stdout lines."""
    argv, fallback = build_command(tool, host)
    _acquire_token_slot(token)

    def _worker() -> None:
        proc: subprocess.Popen[str] | None = None
        timer: threading.Timer | None = None
        exit_code = 1
        try:
            cmds_to_try = [argv] + ([fallback] if fallback else [])
            for idx, cmd in enumerate(cmds_to_try):
                try:
                    proc = subprocess.Popen(
                        cmd,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        shell=False,
                    )
                    break
                except FileNotFoundError:
                    if idx == len(cmds_to_try) - 1:
                        on_line(f"Tool '{cmd[0]}' is not installed on this server.")
                        exit_code = 127
                        return

            assert proc is not None and proc.stdout is not None

            def _kill_on_timeout() -> None:
                try:
                    proc.kill()
                    on_line("[Timed out after 30s — process terminated]")
                except OSError:
                    pass

            timer = threading.Timer(_TIMEOUT_SECONDS, _kill_on_timeout)
            timer.daemon = True
            timer.start()

            for line in proc.stdout:
                on_line(line.rstrip("\r\n"))

            exit_code = proc.wait()
        except Exception as exc:
            on_line(f"Error running tool: {exc}")
            exit_code = 1
        finally:
            if timer is not None:
                timer.cancel()
            _release_token_slot(token)
            on_done(exit_code)

    threading.Thread(target=_worker, daemon=True, name=f"nettool-{tool}").start()


def get_interfaces() -> dict[str, Any]:
    """Return network interfaces with IPv4, netmask, MAC, link state, and speed."""
    addrs = psutil.net_if_addrs()
    stats = psutil.net_if_stats()
    items: list[dict[str, Any]] = []

    af_link = getattr(psutil, "AF_LINK", None)
    for name, addr_list in addrs.items():
        ipv4 = ""
        netmask = ""
        mac = ""
        for a in addr_list:
            if a.family.name == "AF_INET":
                ipv4 = a.address or ""
                netmask = a.netmask or ""
            elif (af_link is not None and a.family == af_link) or a.family.name in {
                "AF_LINK",
                "AF_PACKET",
            }:
                mac = a.address or ""
        st = stats.get(name)
        items.append(
            {
                "name": name,
                "ipv4": ipv4 or "—",
                "netmask": netmask or "—",
                "mac": mac or "—",
                "is_up": bool(st.isup) if st else False,
                "speed_mbps": st.speed if st else 0,
            }
        )

    return {"os": platform.system(), "interfaces": items}


def get_listening_ports() -> dict[str, Any]:
    """Return TCP/UDP listening sockets via psutil, marking NetChat ports."""
    ports: list[dict[str, Any]] = []
    warning = ""
    try:
        conns = psutil.net_connections(kind="inet")
    except psutil.AccessDenied:
        return {
            "os": platform.system(),
            "ports": [],
            "warning": "psutil.AccessDenied: insufficient permissions to list all sockets.",
        }

    for c in conns:
        if c.status != psutil.CONN_LISTEN:
            continue
        laddr = c.laddr
        ip = laddr.ip if laddr else ""
        port = laddr.port if laddr else 0
        service = ""
        if port == WEB_PORT:
            service = "NetChat (Web)"
        elif port == TCP_PORT:
            service = "NetChat (TCP)"

        ports.append(
            {
                "local_addr": ip,
                "port": port,
                "pid": c.pid,
                "service": service,
            }
        )

    ports.sort(key=lambda p: (p["port"], p["local_addr"]))
    return {"os": platform.system(), "ports": ports, "warning": warning}


def _parse_default_gateway() -> str | None:
    """Parse the default gateway IP from the OS routing command."""
    argv, fallback = build_command("routes")
    for cmd in [argv] + ([fallback] if fallback else []):
        try:
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                shell=False,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            continue

        for line in res.stdout.splitlines():
            stripped = line.strip()
            # Windows: 0.0.0.0   0.0.0.0   192.168.1.1 ...
            m_win = re.match(r"^0\.0\.0\.0\s+0\.0\.0\.0\s+(\d+\.\d+\.\d+\.\d+)", stripped)
            if m_win:
                return m_win.group(1)
            # Linux: default via 192.168.1.1 dev eth0
            m_lin = re.search(r"\bdefault\s+via\s+(\d+\.\d+\.\d+\.\d+)", stripped)
            if m_lin:
                return m_lin.group(1)
            # macOS: default  192.168.1.1  UGSc ...
            m_mac = re.match(r"^default\s+(\d+\.\d+\.\d+\.\d+)", stripped)
            if m_mac:
                return m_mac.group(1)
    return None


def get_frame_info() -> dict[str, Any]:
    """Return active server interface, default gateway, and NetChat ports."""
    ifaces = get_interfaces().get("interfaces", [])
    active = None
    for iface in ifaces:
        if iface["is_up"] and iface["ipv4"] not in {"—", "127.0.0.1"}:
            active = iface
            break
    if active is None:
        for iface in ifaces:
            if iface["is_up"] and iface["ipv4"] != "—":
                active = iface
                break
    if active is None and ifaces:
        active = ifaces[0]

    return {
        "interface": active,
        "default_gateway": _parse_default_gateway(),
        "tcp_port": TCP_PORT,
        "web_port": WEB_PORT,
    }


def arp_lookup(ip_str: str) -> dict[str, Any]:
    """Validate an IPv4/IPv6 address and look up its MAC in the OS ARP table."""
    clean_ip = (ip_str or "").strip()
    try:
        ip_obj = ipaddress.ip_address(clean_ip)
    except ValueError as exc:
        raise ToolError("Invalid IP address.") from exc

    target_ip = str(ip_obj)
    argv, fallback = build_command("arp")
    mac_re = re.compile(r"([0-9A-Fa-f]{2}(?:[:-][0-9A-Fa-f]{2}){5})")
    ip_re = re.compile(rf"(?<![0-9A-Fa-f:.]){re.escape(target_ip)}(?![0-9A-Fa-f:.])")

    for cmd in [argv] + ([fallback] if fallback else []):
        try:
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                shell=False,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            continue

        for line in res.stdout.splitlines():
            if ip_re.search(line):
                m = mac_re.search(line)
                if m:
                    return {"ip": target_ip, "mac": m.group(1), "found": True}

    return {"ip": target_ip, "mac": None, "found": False}
