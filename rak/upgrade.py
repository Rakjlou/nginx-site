"""Replace the tool itself by a published release, or go back to an earlier one.

A release is published by .github/workflows/release.yml, for a version tag of
main and only when all the tests pass. It has two files: "rak", and "rak.json"
with the version and the digest of the first.
"""

import hashlib
import json
import re
import urllib.error
import urllib.request
from pathlib import Path

from . import __version__, engine, system
from .deploy import newer, version
from .system import Error

TARGET = Path("/usr/local/bin/rak")
KEPT_DIR = Path("/var/lib/rak/tool")
RELEASES = "https://github.com/Rakjlou/nginx-site/releases"
LARGEST = 10 << 20  # bytes


def download(url):
    try:
        with urllib.request.urlopen(url, timeout=60) as response:
            # A redirection must not lose the protection of HTTPS.
            if response.url.partition(":")[0] != url.partition(":")[0]:
                raise Error(f"{url} leads to an address without HTTPS")
            return response.read(LARGEST)
    except urllib.error.HTTPError as error:
        reason = "no version is published yet" if error.code == 404 else str(error)
        raise Error(f"cannot download {url}: {reason}") from None
    except OSError as error:
        raise Error(f"cannot download {url}: {error}") from None


def latest():
    """Version and digest of the last published release."""
    url = f"{RELEASES}/latest/download/rak.json"
    try:
        found = json.loads(download(url))
        tag, expected = found["version"], found["sha256"]
        if version(tag) and re.fullmatch(r"[0-9a-f]{64}", expected):
            return tag, expected
    except (ValueError, KeyError, TypeError):
        pass
    raise Error(f"{url} is not valid")


def kept(tag):
    return KEPT_DIR / f"rak-{tag}"


def ask(path, command):
    """Run a copy of the tool. Return (exit code, output)."""
    try:
        return system.query(str(path), command)
    except OSError as error:
        return 126, str(error)


def check(path, tag):
    """The new version must start here, and understand the apps of this server."""
    code, output = ask(path, "--version")
    if code or output != tag:
        raise Error(f"the downloaded file does not work as {tag}, nothing was changed\n{output}")
    code, output = ask(path, "plan")
    # Not its fault if the current version has the same problem: it may even be the correction.
    if code and not ask(TARGET, "plan")[0]:
        raise Error(f"{tag} does not understand the apps of this server, nothing was changed\n{output}")
    return output


def install(tag):
    """Replace the tool in one step, after keeping a copy of the current one."""
    current = TARGET.read_bytes()
    if not kept(__version__).exists() or kept(__version__).read_bytes() != current:
        system.write(kept(__version__), current, 0o755)
    system.write(TARGET, kept(tag).read_bytes(), 0o755)


def require_installed():
    if not TARGET.is_file():
        raise Error(f"rak is not installed as {TARGET}")


def upgrade():
    require_installed()
    tag, expected = latest()
    if version(__version__) and not newer(tag, __version__):
        print(f"rak {__version__} is the last version")
        return
    print(f"download rak {tag}", flush=True)
    content = download(f"{RELEASES}/download/{tag}/rak")
    if hashlib.sha256(content).hexdigest() != expected:
        raise Error("the downloaded file is damaged or was modified, nothing was changed")
    with engine.lock():
        system.set_directory(KEPT_DIR, 0, 0, 0o755)
        system.write(kept(tag), content, 0o755)
    try:
        changes = check(kept(tag), tag)
    except Error:
        system.delete(kept(tag))
        raise
    with engine.lock():
        install(tag)
    print(f"rak {__version__} replaced by {tag}. To go back: rak upgrade --back\n"
          f"What changed: {RELEASES}/tag/{tag}")
    if changes:
        print(f"What rak apply would do with it:\n{changes}")


def back():
    """Return to the highest kept version below the current one."""
    require_installed()
    tags = [path.name.removeprefix("rak-") for path in KEPT_DIR.glob("rak-*")]
    # A build without a version, such as "dev", counts as the lowest.
    older = [tag for tag in tags if (version(tag) or ()) < (version(__version__) or ())]
    if not older:
        raise Error("there is no earlier version on this server")
    tag = max(older, key=lambda tag: version(tag) or ())
    code, output = ask(kept(tag), "--version")
    if code or output != tag:
        raise Error(f"{kept(tag)} does not work, nothing was changed\n{output}")
    with engine.lock():
        install(tag)
    print(f"rak {__version__} replaced by {tag}")
