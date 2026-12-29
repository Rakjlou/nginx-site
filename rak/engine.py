"""Compare the desired state with the machine, and correct the difference."""

import contextlib
import fcntl
import re
import socket

from . import system
from .model import SITES_DIR, load_configs, load_manifest
from .resources import RUN_DIR, resources
from .system import Error

PORTS = range(3000, 4001)


@contextlib.contextmanager
def lock():
    """Only one command changes the machine at a time."""
    RUN_DIR.mkdir(mode=0o755, parents=True, exist_ok=True)
    with open(RUN_DIR / "engine.lock", "w") as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Error("another rak command is running") from None
        yield


def foreign_sites():
    """Domains and local ports used by the nginx sites that this tool does not manage."""
    domains, ports = set(), set()
    for path in SITES_DIR.glob("*"):
        # Like nginx, skip dot files: one may be left by an interrupted write.
        if path.name.startswith((".", "rak-")) or not path.is_file():
            continue
        text = re.sub(r"#.*", "", path.read_text(errors="replace"))
        for names in re.findall(r"\bserver_name\s+([^;]+);", text):
            domains.update(names.split())
        ports.update(int(port) for port in re.findall(r"(?:127\.0\.0\.1|localhost|\[::1\]):(\d+)", text))
    return domains, ports


def listening(port):
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return True
    return False


def check_conflicts(config, others=None):
    """Refuse a domain or a port that belongs to someone else."""
    if config.state == "removed":
        return
    domains, ports = foreign_sites()
    for other in load_configs() if others is None else others:
        if other.name != config.name:
            domains.add(other.domain)
            ports.add(other.port)
    if config.domain in domains:
        raise Error(f"the domain {config.domain} is already used by another site")
    if config.port in ports:
        raise Error(f"the port {config.port} is already assigned to another app")


def free_port():
    """A port that no app owns, whether that app is running or not."""
    _, used = foreign_sites()
    used.update(config.port for config in load_configs())
    for port in PORTS:
        if port not in used and not listening(port):
            return port
    raise Error(f"no free port between {PORTS.start} and {PORTS.stop - 1}")


def plan(config):
    """List what apply would change. Changes nothing."""
    check_conflicts(config)
    changes = []
    for resource in resources(config, load_manifest(config)):
        change = resource.drift()
        if change and change not in changes:
            changes.append(change)
    return changes


def apply(config, report=print):
    """Correct each difference in order. Safe to repeat and to resume."""
    check_conflicts(config)
    count = 0
    for resource in resources(config, load_manifest(config)):
        change = resource.drift()
        if change:
            report(change)
            resource.fix()
            count += 1
            left = resource.drift()
            if left:
                raise Error(f"still to do after the correction: {left}")
    if config.state == "removed":
        system.delete(config.path)
    return count
