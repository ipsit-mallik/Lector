"""Make any network use in this Python process fail loudly.

    import offline_guard
    offline_guard.install()

Used by `eval_voice.py --offline` and `tests/test_voice_offline.py` to check
the project rule that nothing in the voice path touches the network at run
time (docs/TECH_STACK.md: offline and free only). An audit hook sees every
socket connection and name lookup the interpreter makes, including ones
inside third-party packages (Vosk's Python wrapper imports `requests`, for
its model downloader), so a stray call is caught where a scan of our own
imports (`tests/test_guard_rails.py`) cannot see it.

Loopback stays allowed: the app's own frontend server is on 127.0.0.1. What
this cannot see is native code opening sockets without going through
Python; for that, the check with the network adapter switched off still
matters (docs/TECH_STACK.md says how).

An audit hook cannot be removed once added, so `install()` is for a process
that exists to be checked: a script run or a test's subprocess.
"""
from __future__ import annotations

import ipaddress
import sys
from urllib.parse import urlsplit

_LOCAL_NAMES = {"localhost", ""}
_EVENTS = {"socket.connect", "socket.sendto", "socket.sendmsg", "socket.getaddrinfo",
           "socket.gethostbyname", "socket.gethostbyaddr", "socket.getnameinfo", "urllib.Request"}

attempts: list[str] = []
_installed = False


class NetworkUsed(RuntimeError):
    """Raised in place of a network call."""


def _host(event: str, args: tuple) -> str | None:
    """The host a call is for, or None for a local socket path (AF_UNIX)."""
    if event in ("socket.connect", "socket.sendto", "socket.sendmsg"):
        address = args[1] if event == "socket.connect" else args[-1]
        if isinstance(address, tuple) and address:
            return str(address[0])
        # A Unix socket path, or (sendmsg) no address: a connected socket,
        # whose `socket.connect` was the event to refuse. Never the network.
        return None
    if event == "socket.getnameinfo":
        address = args[0] if args else None
        return str(address[0]) if isinstance(address, tuple) and address else ""
    if event == "urllib.Request":
        url = str(args[0])
        if url.startswith("file:"):
            return None
        return urlsplit(url).hostname or ""
    host = args[0] if args else None
    return "" if host is None else str(host)  # getaddrinfo(None, ...) is a local bind lookup


def _is_loopback(host: str) -> bool:
    """Loopback by address (127.0.0.0/8, ::1, ::ffff:127.x) or by name;
    a name that merely starts like one ("127.0.0.1.example.com") is not."""
    if host.lower() in _LOCAL_NAMES:
        return True
    try:
        address = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return False
    mapped = getattr(address, "ipv4_mapped", None)
    return address.is_loopback or address.is_unspecified or bool(mapped and mapped.is_loopback)


def _hook(event: str, args: tuple) -> None:
    if event not in _EVENTS:
        return
    host = _host(event, args)
    if host is None or _is_loopback(host):
        return
    attempts.append(f"{event} {host}")
    raise NetworkUsed(f"network use is not allowed here: {event} {host}")


def install() -> None:
    global _installed
    if not _installed:
        sys.addaudithook(_hook)
        _installed = True
