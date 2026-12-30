"""Compare the desired state with the machine, and correct the difference."""

import contextlib
import fcntl
import re
import socket

from . import health, system
from .model import SITES_DIR, Release, load_configs
from .resources import RUN_DIR, resources
from .system import Error, Temporary

PORTS = range(3000, 4001)


class Busy(Temporary):
    pass


@contextlib.contextmanager
def lock():
    """Only one command changes the machine at a time."""
    RUN_DIR.mkdir(mode=0o755, parents=True, exist_ok=True)
    with open(RUN_DIR / "engine.lock", "w") as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Busy("another rak command is running") from None
        yield


def busy():
    try:
        with lock():
            return False
    except Busy:
        return True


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
    release = Release.load(config)
    changes = []
    for resource in resources(config, release):
        change = resource.drift()
        if change and change not in changes:
            changes.append(change)
    if release.trial and config.state == "running":
        changes.append(f"check the release {release.current}")
    return changes


def converge(config, release, report):
    """Correct each difference in order. Return how many there were."""
    count = 0
    for resource in resources(config, release):
        change = resource.drift()
        if change:
            report(change)
            resource.fix()
            count += 1
            left = resource.drift()
            if left:
                raise Error(f"still to do after the correction: {left}")
    return count


def apply(config, report=print):
    """Make the machine match the desired state. Safe to repeat and to resume."""
    check_conflicts(config)
    release = Release.load(config)
    if release.trial and config.state == "running":
        try:
            converge(config, release, report)
            report(f"check the release {release.current}")
            health.check(config, release)
        except Error as error:
            return roll_back(config, release, error, report)
        release.trial, release.older = False, ""
        release.save(config)
        converge(config, release, report)  # deletes the release that is no longer kept
        return 1
    count = converge(config, release, report)
    if config.state == "removed":
        system.delete(config.path)
    return count


def roll_back(config, failed, error, report):
    """Put the previous release back, and always end with an error."""
    if failed.previous:
        report(f"the release {failed.label(failed.current)} does not work, back to {failed.label(failed.previous)}")
    else:
        report(f"the release {failed.current} does not work and there is no previous one")
    logs = health.logs(config, failed)
    # Nothing to fall back on if this one fails too, so it is not on trial.
    release = Release(current=failed.previous, previous=failed.older, versions=failed.versions)
    release.save(config)
    message = f"the release {failed.label(failed.current)} was refused: {error}{logs}"
    try:
        converge(config, release, report)
        if release.current:
            health.check(config, release)
    except Error as second:
        raise Error(f"{message}\nThe previous release does not work either: {second}") from None
    raise Error(message)


def switch(config, name, report=print, version=""):
    """Run another complete release, on trial until it has proved that it works."""
    release = Release.load(config)
    if name != release.current:
        # A release that never proved itself is no fallback: keep the ones before it.
        proved = [other for other in release.kept if other != name and not (release.trial and other == release.current)]
        previous, older = (*proved, "", "")[:2]
        Release(current=name, previous=previous, trial=True, older=older,
                versions=release.versions | ({name: version} if version else {})).save(config)
    return apply(config, report)
