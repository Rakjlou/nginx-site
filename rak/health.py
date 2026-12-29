"""Decide whether the release that was just started works."""

import http.client
import socket
import subprocess
import time

from . import system
from .resources import Units
from .system import Error

# A process that crashes at startup usually does so within this time.
SETTLING = 3


def started_processes(config, release):
    return [name for name in Units(config, release).started() if name.endswith(".service")]


def check_processes(names):
    for name in names:
        _, output = system.query("systemctl", "show", "-p", "ActiveState,NRestarts", "--", name)
        state = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
        if state.get("ActiveState") != "active" or state.get("NRestarts") != "0":
            raise Error(f"{name} stopped after its start")


def answer(config, manifest):
    """Return None when the app answers, or the reason why it does not."""
    try:
        if not manifest.health:
            socket.create_connection(("127.0.0.1", config.port), timeout=5).close()
            return None
        connection = http.client.HTTPConnection("127.0.0.1", config.port, timeout=5)
        try:
            connection.request("GET", manifest.health, headers={
                "Host": config.domain, "X-Forwarded-Proto": "https" if config.tls else "http"})
            status = connection.getresponse().status
        finally:
            connection.close()
        return None if 200 <= status < 400 else f"{manifest.health} answered {status}"
    except (OSError, http.client.HTTPException) as error:
        return f"no answer on port {config.port} ({error or type(error).__name__})"


def check(config, release):
    """Wait until the app answers and its processes stay up. Raise Error otherwise."""
    manifest = release.manifest(config)
    processes = started_processes(config, release)
    start = time.monotonic()
    while manifest.http:
        problem = answer(config, manifest)
        check_processes(processes)
        if problem is None:
            break
        if time.monotonic() - start > manifest.timeout:
            raise Error(f"{problem} after {manifest.timeout} seconds")
        time.sleep(0.3)
    while processes and time.monotonic() - start < SETTLING:
        time.sleep(0.3)
        check_processes(processes)


def logs(config, release):
    """Last lines written by the processes, to explain a failure."""
    text = ""
    for name in started_processes(config, release):
        code, output = system.query("journalctl", "--no-pager", "-q", "-o", "cat", "-n", "15", "-u", name,
                                    errors=subprocess.DEVNULL)
        if code == 0 and output:
            text += f"\nLast lines of {name}:\n{output}"
    return text
