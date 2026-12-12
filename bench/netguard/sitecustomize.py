"""Network guard loaded into every benchmarked tool's interpreter.

bench/run.py puts this directory first on PYTHONPATH, so Python imports it at
start-up (the `sitecustomize` hook) before any tool code runs. Every outbound
socket connection and name lookup is refused with OSError and appended to the
file named by BENCH_NET_LOG, so a tool that tries to download something fails
the way an offline machine would, and the attempt shows up in the results
instead of silently reaching the internet. Unix-domain sockets stay allowed:
they are local IPC (the MCP stdio client never uses them, but asyncio may).

Python 3.9 compatible: pyldraw 0.8.2 only runs there.
"""

import os
import socket

GUARD_ACTIVE = True
_LOG = os.environ.get("BENCH_NET_LOG")


def _record(what, target):
    line = f"{what} {target!r}\n"
    if _LOG:
        with open(_LOG, "a") as fh:
            fh.write(line)


def _refuse(what, target):
    _record(what, target)
    raise OSError(
        f"bench network guard: {what} {target!r} refused (benchmarks run offline)"
    )


_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex


def _connect(self, address):
    if self.family == getattr(socket, "AF_UNIX", None):
        return _real_connect(self, address)
    _refuse("connect", address)


def _connect_ex(self, address):
    if self.family == getattr(socket, "AF_UNIX", None):
        return _real_connect_ex(self, address)
    _refuse("connect", address)


def _getaddrinfo(host, *args, **kwargs):
    _refuse("getaddrinfo", host)


def _create_connection(address, *args, **kwargs):
    _refuse("create_connection", address)


socket.socket.connect = _connect
socket.socket.connect_ex = _connect_ex
socket.getaddrinfo = _getaddrinfo
socket.create_connection = _create_connection
