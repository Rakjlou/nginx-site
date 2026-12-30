"""Every change made to the machine goes through this module."""

import os
import shutil
import subprocess
import tempfile
from pathlib import Path


class Error(Exception):
    """A problem to report to the user without a traceback."""


class Temporary(Error):
    """A problem that says nothing about the app: worth trying again later."""


def checkpoint(label):
    """Called before each change. Tests replace it to simulate a crash there."""


def query(*command, env=None, errors=subprocess.STDOUT):
    """Run a read-only command. Return (exit code, output), error messages included by default."""
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors,
                                text=True, errors="replace", env=env)
    except FileNotFoundError:
        raise Error(f"{command[0]} is not installed") from None
    return result.returncode, result.stdout.strip()


def run(*command, env=None):
    """Run a command that changes the machine."""
    checkpoint(" ".join(command))
    code, output = query(*command, env=env)
    if code:
        raise Error(f"command failed ({code}): {' '.join(command)}\n{output}")


def attached(*command):
    """Run a command that uses the terminal, or the input and output, of the user. Return its exit code."""
    checkpoint(" ".join(command))
    return subprocess.run(command).returncode


def pipe(producer, consumer, env=None):
    """Run "producer | consumer" and require both to succeed."""
    checkpoint(f"{' '.join(producer)} | {' '.join(consumer)}")
    with tempfile.TemporaryFile() as errors:
        source = subprocess.Popen(producer, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors, env=env)
        target = subprocess.run(consumer, stdin=source.stdout, stdout=errors, stderr=errors)
        source.stdout.close()
        if source.wait() or target.returncode:
            errors.seek(0)
            raise Error(f"command failed: {' '.join(producer)}\n{errors.read().decode(errors='replace').strip()}")


def write(path, content, mode=0o644):
    """Replace a root-owned file atomically: readers see the old or the new one."""
    path = Path(path)
    # A dot file is ignored by the nginx, systemd and rak directory globs.
    temporary = path.with_name(f".{path.name}.tmp")
    checkpoint(f"write {path}")
    temporary.unlink(missing_ok=True)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with open(descriptor, "wb" if isinstance(content, bytes) else "w") as file:
        os.fchmod(file.fileno(), mode)
        file.write(content)
        file.flush()
        os.fsync(file.fileno())
    checkpoint(f"rename {path}")
    os.replace(temporary, path)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def read(path):
    """Return the text of a file, or None when it does not exist."""
    try:
        return Path(path).read_text()
    except FileNotFoundError:
        return None


def delete(path):
    checkpoint(f"delete {path}")
    path = Path(path)
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def move(source, target):
    checkpoint(f"move {source} to {target}")
    os.rename(source, target)


def set_directory(path, uid, gid, mode):
    checkpoint(f"directory {path}")
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    os.chown(path, uid, gid)
    os.chmod(path, mode)
